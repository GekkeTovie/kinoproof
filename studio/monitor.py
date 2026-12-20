#!/usr/bin/env python3
"""Health and OAuth-callback monitor for KinoProof Studio.

Checks the studio health endpoint and sends an invalid OAuth callback request:
the callback must redirect cleanly to the auth-failed page and must never
issue a session cookie. Exits non-zero when a check fails, so a systemd timer
run shows up as failed in the journal and in the monitor log.
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get(url: str, timeout: float = 15.0):
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "kinoproof-monitor/1"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read(4096)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read(4096)


def check_base(base_url: str, timeout: float = 15.0) -> dict:
    base = base_url.rstrip("/")
    issues: list[str] = []
    health_url = base + "/api/health"
    try:
        status, _headers, body = _get(health_url, timeout)
        data = json.loads(body.decode("utf-8", errors="replace"))
        if status != 200 or data.get("ok") is not True:
            issues.append(f"health {status} {data.get('error') or data}")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"health error: {type(exc).__name__}")
    callback_url = base + "/api/auth/callback?code=x&state=y"
    try:
        status, headers, _body = _get(callback_url, timeout)
        location = headers.get("Location") or headers.get("location") or ""
        set_cookie = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
        if status != 302 or "auth=failed" not in location:
            issues.append(f"callback {status} location={location[:80]}")
        if set_cookie:
            issues.append("callback set a session cookie on an invalid state")
    except Exception as exc:  # noqa: BLE001
        issues.append(f"callback error: {type(exc).__name__}")
    return {"base": base, "ok": not issues, "issues": issues}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", action="append", default=[],
                    help="studio base URL; repeat for local and public checks")
    ap.add_argument("--timeout", type=float, default=15.0)
    args = ap.parse_args()
    bases = args.base_url or ["http://127.0.0.1:8910"]
    results = [check_base(base, args.timeout) for base in bases]
    ok = all(r["ok"] for r in results)
    print(json.dumps({"ok": ok, "checks": results}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
