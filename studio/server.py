#!/usr/bin/env python3
"""KinoProof Studio: a small stdlib server for live video direction.

Python 3.10+ standard library only. It serves the static studio UI, runs the
KinoProof pipeline in a separate work folder per run, streams events over SSE
(Server-Sent Events), and handles Pollinations sign-in with OAuth 2.1
authorization code + PKCE (S256).

Secrets: the Pollinations user token (sk_...) is exchanged and kept in server
memory only, tied to an HttpOnly session cookie. It is passed to the pipeline
child process through its environment and is never written to disk, events,
logs or a browser response.

SSE is used instead of WebSockets because updates go one way (server -> browser),
the stdlib HTTP server can stream it without extra dependencies, and the browser
reconnects and resumes with Last-Event-ID / ?after= out of the box.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.cookies
import json
import math
import mimetypes
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from .examples import TERMINAL_EVENTS, synthesize_events
    from .publish import publish_run as publish_example
    from .s3_store import GalleryStore, StoreError, content_type_for
except ImportError:  # run as a script: python studio/server.py
    from examples import TERMINAL_EVENTS, synthesize_events
    from publish import publish_run as publish_example
    from s3_store import GalleryStore, StoreError, content_type_for

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
EXAMPLES_DIR = ROOT / "examples"
PIPELINE = ROOT / "skills" / "kinoproof" / "scripts" / "kinoproof.py"

ENTER_BASE = "https://enter.pollinations.ai"
GEN_BASE = "https://gen.pollinations.ai"
AUTHORIZE_URL = ENTER_BASE + "/authorize"
TOKEN_URL = ENTER_BASE + "/api/oauth/token"
USERINFO_URL = ENTER_BASE + "/api/device/userinfo"

DEFAULT_LIMITS = {
    "shots_min": 1, "shots_max": 6, "shots_default": 3,
    "max_repairs_max": 4, "max_repairs_default": 2,
    "cost_min": 0.05, "cost_max": 0.50, "cost_default": 0.25,
}
VOICES = ("nova", "alloy", "echo", "fable", "onyx", "shimmer")
MEDIA_EXTENSIONS = {".mp4", ".jpg", ".jpeg", ".png", ".webp", ".mp3"}
SESSION_COOKIE = "kp_session"
KEY_PATTERN = re.compile(r"sk_[A-Za-z0-9_-]{8,}")
CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com 'unsafe-inline'; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://raw.githubusercontent.com https://media.pollinations.ai; "
    "media-src 'self' https://raw.githubusercontent.com https://media.pollinations.ai; "
    "connect-src 'self' https://raw.githubusercontent.com https://media.pollinations.ai; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def read_events(path: Path) -> list[dict]:
    events = []
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except FileNotFoundError:
        pass
    return events


def scrub_text(text: str, work_dir: Path | None = None) -> str:
    text = KEY_PATTERN.sub("[redacted]", str(text))
    if work_dir is not None:
        for raw in {str(work_dir), Path(work_dir).as_posix()}:
            text = text.replace(raw, ".")
    return text


def clean_title(value) -> str | None:
    if value is None:
        return None
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value)).strip()
    return text[:80] or None


def as_int(value, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, float) and not value.is_integer():
        raise ValueError
    text = str(value).strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ValueError
    return int(text)


def as_float(value, default: float) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError
    number = float(str(value).strip())
    if not math.isfinite(number):
        raise ValueError
    return number


def make_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


@dataclass
class Session:
    sid: str
    api_key: str
    user: dict
    expires_at: float
    scope: str = ""


@dataclass
class Run:
    id: str
    view_token: str
    owner: str | None
    meta: dict
    work: Path
    media_dir: Path
    api_key: str | None = field(default=None, repr=False)
    example: bool = False
    stop_requested: bool = False
    proc: subprocess.Popen | None = field(default=None, repr=False)
    seq: int = 0

    @property
    def events_path(self) -> Path:
        return self.work / "events.jsonl"


class Studio:
    def __init__(self, store: Path | None = None, *, public_url: str | None = None,
                 app_key: str | None = None, dev_login: bool = False, dev_key: str | None = None,
                 import_examples: bool = True, examples_dir: Path | None = None,
                 pipeline: Path | None = None, max_queue: int = 8, workers: int = 1,
                 fake_provider: bool = False, max_runs_per_day: int = 6, daily_cost_budget: float = 1.00,
                 retention_days: int = 14, retention_max_runs: int = 100,
                 rate_limit_per_min: int = 240, submit_per_hour: int = 6, login_per_min: int = 20,
                 repo_root: Path | None = None, gallery_store=None, base_path: str | None = None):
        self.store = Path(store or (ROOT / "studio_runs")).resolve()
        self.store.mkdir(parents=True, exist_ok=True)
        self.examples_dir = Path(examples_dir or EXAMPLES_DIR)
        self.pipeline = Path(pipeline or PIPELINE)
        self.fake_pipeline = ROOT / "studio" / "fake_pipeline.py"
        self.fake_provider = bool(fake_provider)
        self.public_url = public_url.rstrip("/") if public_url else None
        raw_base = base_path
        if raw_base is None and self.public_url:
            raw_base = urllib.parse.urlsplit(self.public_url).path
        raw_base = (raw_base or "").strip()
        self.base_path = ("/" + raw_base.strip("/")) if raw_base.strip("/") else ""
        self.app_key = app_key if app_key and app_key.startswith("pk_") else None
        self.dev_login = bool(dev_login and dev_key)
        self.dev_key = dev_key
        self.max_queue = max_queue
        self.limits = dict(DEFAULT_LIMITS)
        self.max_runs_per_day = max(0, int(max_runs_per_day))
        self.daily_cost_budget = max(0.0, float(daily_cost_budget))
        self.retention_days = max(0, int(retention_days))
        self.retention_max_runs = max(0, int(retention_max_runs))
        self.rate_limit_per_min = max(1, int(rate_limit_per_min))
        self.submit_per_hour = max(1, int(submit_per_hour))
        self.login_per_min = max(1, int(login_per_min))
        self.repo_root = Path(repo_root) if repo_root else ROOT
        self.gallery_store = gallery_store if gallery_store is not None else GalleryStore()
        self.quota_path = self.store / "quota.json"
        self.rate_buckets: dict[str, list[float]] = {}
        self.quota_lock = threading.RLock()
        self.runs: dict[str, Run] = {}
        self.by_token: dict[str, Run] = {}
        self.sessions: dict[str, Session] = {}
        self.login_states: dict[str, dict] = {}
        self.lock = threading.RLock()
        self.queue: queue.Queue[str] = queue.Queue()
        queued = self._load_runs()
        if import_examples:
            self._import_examples()
        self.workers = [threading.Thread(target=self._worker, name=f"kinoproof-worker-{i}", daemon=True)
                        for i in range(max(0, workers))]
        for thread in self.workers:
            thread.start()
        # A queued job survives a restart: put it back on the queue in creation order.
        for run in sorted(queued, key=lambda r: (r.meta.get("created_at") or "", r.id)):
            self.queue.put(run.id)
        self.prune_runs()

    # ---------- persistence ----------
    def _persist(self, run: Run) -> None:
        (run.work / "meta.json").write_text(json.dumps(run.meta, indent=2, ensure_ascii=False), encoding="utf-8")

    def _load_runs(self) -> list[Run]:
        queued: list[Run] = []
        for meta_path in sorted(self.store.glob("run-*/meta.json")):
            meta = read_json(meta_path)
            if not isinstance(meta, dict) or not meta.get("id") or not meta.get("view_token"):
                continue
            work = meta_path.parent
            run = Run(id=meta["id"], view_token=meta["view_token"], owner=meta.get("owner"),
                      meta=meta, work=work, media_dir=work)
            run.seq = len(read_events(run.events_path))
            if meta.get("status") == "running":
                meta["status"] = "failed"
                meta["outcome"] = "failed"
                meta["ended_at"] = now_iso()
                meta["error"] = "The studio restarted before this run finished."
                events = read_events(run.events_path)
                if not events or events[-1].get("type") not in TERMINAL_EVENTS:
                    self._append_event_locked(run, "run.error", {"status": "failed", "error": "stopped",
                                                                "message": meta["error"]})
                self._persist(run)
            elif meta.get("status") == "queued":
                queued.append(run)
            self.runs[run.id] = run
            self.by_token[run.view_token] = run
        return queued

    def _import_examples(self) -> None:
        state_path = self.store / "imported.json"
        state = read_json(state_path, {}) or {}
        changed = False
        for folder in sorted(self.examples_dir.glob("run-*")):
            if not (folder / "plan.json").exists():
                continue
            run_id = f"example-{folder.name}"
            public_meta = read_json(folder / "meta.json", {}) or {}
            real_events = None
            try:
                from .examples import load_studio_events
            except ImportError:
                from examples import load_studio_events
            real_events = load_studio_events(folder)
            if real_events:
                data = {"meta": dict(public_meta) if isinstance(public_meta, dict) else {}, "events": real_events}
            else:
                data = synthesize_events(folder)
            meta = data["meta"]
            if not meta.get("title") and real_events:
                meta.update({"title": folder.name, "prompt": "", "status": "done", "outcome": "pass"})
            # Prefer the published viewer token so /v/<token> is the same on the studio and Vercel.
            preferred = public_meta.get("view_token") if isinstance(public_meta, dict) else None
            view_token = preferred or state.get(run_id)
            if not view_token:
                view_token = secrets.token_urlsafe(18)
            if state.get(run_id) != view_token:
                state[run_id] = view_token
                changed = True
            work = self.store / "imported" / run_id
            work.mkdir(parents=True, exist_ok=True)
            events_path = work / "events.jsonl"
            events_path.write_text("".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n"
                                           for e in data["events"]), encoding="utf-8")
            meta.update({
                "id": run_id, "view_token": view_token, "owner": None, "example": True,
                "media_base": f"/media/{run_id}/", "error": None,
            })
            run = Run(id=run_id, view_token=view_token, owner=None, meta=meta, work=work,
                      media_dir=folder, example=True)
            run.seq = len(data["events"])
            self.runs[run.id] = run
            self.by_token[view_token] = run
            (work / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        if changed or not state_path.exists():
            state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    # ---------- public views ----------
    def list_row(self, run: Run) -> dict:
        m = run.meta
        return {
            "id": run.id, "token": run.view_token, "view_url": f"/v/{run.view_token}",
            "title": m.get("title"), "prompt": m.get("prompt"), "status": m.get("status"),
            "outcome": m.get("outcome"), "duration_s": m.get("duration_s"), "cost_usd": m.get("cost_usd"),
            "created_at": m.get("created_at"), "started_at": m.get("started_at"), "ended_at": m.get("ended_at"),
            "review_pass": m.get("review_pass"), "warnings": m.get("warnings") or [],
            "options": m.get("options") or {}, "media_base": m.get("media_base"),
            "example": bool(m.get("example")), "error": m.get("error"),
            "version": int(m.get("version") or 1), "parent_id": m.get("parent_id"),
            "root_id": m.get("root_id") or run.id,
            "published": bool(m.get("example_id")), "example_id": m.get("example_id"),
            "published_url": m.get("published_url"),
        }

    def view_meta(self, run: Run) -> dict:
        row = self.list_row(run)
        row["media_url"] = run.meta.get("media_url")
        row["media_base"] = run.meta.get("media_base") or f"/media/{run.id}/"
        root = run.meta.get("root_id") or run.id
        if not run.example:
            with self.lock:
                siblings = [r for r in self.runs.values()
                            if not r.example and (r.meta.get("root_id") or r.id) == root]
            siblings.sort(key=lambda r: int(r.meta.get("version") or 1))
            row["versions"] = [{"id": r.id, "token": r.view_token,
                                "version": int(r.meta.get("version") or 1), "status": r.meta.get("status"),
                                "title": r.meta.get("title"), "view_url": f"/v/{r.view_token}"}
                               for r in siblings]
        return row

    def list_runs(self) -> list[dict]:
        with self.lock:
            runs = sorted(self.runs.values(), key=lambda r: (r.meta.get("created_at") or "", r.id), reverse=True)
            return [self.list_row(r) for r in runs]

    # ---------- auth (Pollinations Pay / OAuth 2.1 + PKCE) ----------
    def redirect_uri(self, host: str | None = None, forwarded_proto: str | None = None) -> str:
        if self.public_url:
            return self.public_url + "/api/auth/callback"
        scheme = "https" if (forwarded_proto or "").split(",")[0].strip().lower() == "https" else "http"
        host = host or "127.0.0.1"
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
            host = "127.0.0.1"
        return f"{scheme}://{host}{self.base_path}/api/auth/callback"

    def begin_login(self, redirect_uri: str) -> str:
        verifier, challenge = make_pkce()
        state = secrets.token_urlsafe(24)
        now = time.time()
        with self.lock:
            self.login_states = {k: v for k, v in self.login_states.items() if now - v["created"] < 900}
            self.login_states[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "created": now}
        params = {
            "response_type": "code", "redirect_uri": redirect_uri, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
            "scope": "profile usage", "budget": "5", "expiry": "7",
        }
        if self.app_key:
            params["client_id"] = self.app_key
        return AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)

    def _fetch_userinfo(self, token: str) -> dict:
        try:
            req = urllib.request.Request(USERINFO_URL, headers={
                "Authorization": "Bearer " + token, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return {
                "name": data.get("name") or data.get("preferred_username") or "Pollinations user",
                "username": data.get("preferred_username") or data.get("sub") or "",
                "picture": data.get("picture") or "",
            }
        except Exception:
            return {"name": "Pollinations user", "username": "", "picture": ""}

    def complete_login(self, code: str, state: str) -> tuple[str, int]:
        if not code or not state:
            raise ApiError(400, "invalid_request", "The sign-in callback is missing a code or state.")
        with self.lock:
            entry = self.login_states.pop(state, None)
        if not entry or time.time() - entry["created"] > 600:
            raise ApiError(400, "invalid_state", "The sign-in session expired. Start sign-in again.")
        form = {
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": entry["redirect_uri"], "code_verifier": entry["verifier"],
        }
        if self.app_key:
            form["client_id"] = self.app_key
        req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(form).encode("ascii"), headers={
            "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            error_code = "http_error"
            try:
                detail = json.loads(exc.read().decode("utf-8", errors="replace"))
                if isinstance(detail, dict) and re.fullmatch(r"[a-z_]+", str(detail.get("error", ""))):
                    error_code = detail["error"]
            except Exception:
                pass
            raise ApiError(400, "oauth_failed", f"Pollinations sign-in was not completed ({error_code}).")
        except Exception:
            raise ApiError(502, "oauth_unavailable", "Could not reach Pollinations sign-in. Try again.")
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token.startswith("sk_"):
            raise ApiError(400, "oauth_failed", "Pollinations did not return a user key.")
        try:
            expires_in = int(body.get("expires_in") or 604800)
        except (TypeError, ValueError):
            expires_in = 604800
        user = self._fetch_userinfo(token)
        sid = secrets.token_urlsafe(32)
        session = Session(sid=sid, api_key=token, user=user, expires_at=time.time() + expires_in,
                          scope=str(body.get("scope") or ""))
        with self.lock:
            self.sessions[sid] = session
        return sid, expires_in

    def get_session(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        with self.lock:
            session = self.sessions.get(sid)
            if session and session.expires_at <= time.time():
                self.sessions.pop(sid, None)
                return None
            return session

    def create_dev_session(self) -> str:
        """Local development/test sign-in. Only enabled with STUDIO_DEV_LOGIN=1 on loopback."""
        if not self.dev_login or not self.dev_key:
            raise ApiError(404, "not_found", "Not found.")
        sid = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[sid] = Session(sid=sid, api_key=self.dev_key,
                                         user={"name": "Local test session", "username": "local", "picture": ""},
                                         expires_at=time.time() + 3600, scope="local")
        return sid

    def get_balance(self, token: str) -> dict | None:
        try:
            req = urllib.request.Request(GEN_BASE + "/account/balance", headers={
                "Authorization": "Bearer " + token, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            account = data.get("accountBalance") or {}
            total = account.get("total", data.get("balance"))
            paid = account.get("paid", 0)
            if not isinstance(total, (int, float)):
                return None
            return {"total": round(float(total), 6), "paid": round(float(paid or 0), 6)}
        except Exception:
            return None

    def session_info(self, session: Session) -> dict:
        return {"authenticated": True, "user": session.user,
                "balance": self.get_balance(session.api_key),
                "quota": self.quota_for(session),
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(session.expires_at))}

    # ---------- quota, rate limit, retention ----------
    def _ukey(self, session: Session) -> str:
        return hashlib.sha256(session.api_key.encode("utf-8")).hexdigest()[:16]

    def _read_quota(self) -> dict:
        data = read_json(self.quota_path, {}) or {}
        return data if isinstance(data, dict) else {}

    def _write_quota(self, data: dict) -> None:
        tmp = self.quota_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.quota_path)

    def _today_quota(self, ukey: str) -> dict:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        data = self._read_quota()
        bucket = data.get(today) if isinstance(data.get(today), dict) else {}
        entry = bucket.get(ukey) if isinstance(bucket.get(ukey), dict) else {}
        return {"date": today, "runs": int(entry.get("runs") or 0), "cost_usd": float(entry.get("cost_usd") or 0.0)}

    def quota_for(self, session: Session) -> dict:
        with self.quota_lock:
            used = self._today_quota(self._ukey(session))
        return {"date": used["date"], "used_runs": used["runs"], "max_runs": self.max_runs_per_day,
                "used_cost_usd": round(used["cost_usd"], 4), "max_cost_usd": self.daily_cost_budget}

    def _check_quota(self, session: Session) -> None:
        with self.quota_lock:
            used = self._today_quota(self._ukey(session))
        if self.max_runs_per_day > 0 and used["runs"] >= self.max_runs_per_day:
            raise ApiError(429, "quota_runs",
                           f"Daily limit reached: {self.max_runs_per_day} runs per visitor. Try again tomorrow (UTC).")
        if self.daily_cost_budget > 0 and used["cost_usd"] >= self.daily_cost_budget:
            raise ApiError(429, "quota_cost",
                           "Daily cost budget reached for this account. Try again tomorrow (UTC).")

    def _count_run(self, session: Session) -> None:
        ukey = self._ukey(session)
        with self.quota_lock:
            today = time.strftime("%Y-%m-%d", time.gmtime())
            data = self._read_quota()
            data = {k: v for k, v in data.items() if k == today}
            bucket = data.setdefault(today, {})
            entry = bucket.setdefault(ukey, {"runs": 0, "cost_usd": 0.0})
            entry["runs"] = int(entry.get("runs") or 0) + 1
            self._write_quota(data)

    def _add_cost(self, ukey: str, cost_usd: float) -> None:
        if not ukey:
            return
        with self.quota_lock:
            today = time.strftime("%Y-%m-%d", time.gmtime())
            data = self._read_quota()
            data = {k: v for k, v in data.items() if k == today}
            bucket = data.setdefault(today, {})
            entry = bucket.setdefault(ukey, {"runs": 0, "cost_usd": 0.0})
            entry["cost_usd"] = round(float(entry.get("cost_usd") or 0.0) + max(0.0, float(cost_usd or 0.0)), 6)
            self._write_quota(data)

    def check_rate(self, key: str, limit: int, window_s: float) -> None:
        now = time.time()
        with self.lock:
            arr = [t for t in self.rate_buckets.get(key, []) if now - t < window_s]
            if len(arr) >= limit:
                self.rate_buckets[key] = arr
                raise ApiError(429, "rate_limited", "Too many requests. Wait a moment and try again.")
            arr.append(now)
            self.rate_buckets[key] = arr
            if len(self.rate_buckets) > 5000:
                self.rate_buckets = {k: v for k, v in self.rate_buckets.items() if v and now - v[-1] < 3600}

    def _age_days(self, ts: str | None) -> float:
        if not ts:
            return 0.0
        try:
            parsed = time.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S")
            return (time.time() - time.mktime(parsed)) / 86400.0
        except Exception:
            return 0.0

    def prune_runs(self) -> int:
        """Delete old, unpublished, finished studio runs (media and metadata)."""
        if self.retention_days <= 0 and self.retention_max_runs <= 0:
            return 0
        removed = 0
        with self.lock:
            candidates = [r for r in self.runs.values()
                          if not r.example and r.meta.get("status") in ("done", "failed", "stopped")
                          and not r.meta.get("example_id")]
            candidates.sort(key=lambda r: (r.meta.get("created_at") or "", r.id), reverse=True)
            for idx, run in enumerate(candidates):
                too_old = self.retention_days > 0 and self._age_days(run.meta.get("created_at")) > self.retention_days
                too_many = self.retention_max_runs > 0 and idx >= self.retention_max_runs
                if not (too_old or too_many):
                    continue
                self.runs.pop(run.id, None)
                self.by_token.pop(run.view_token, None)
                shutil.rmtree(run.work, ignore_errors=True)
                removed += 1
        return removed

    # ---------- submit / queue / stop ----------
    def validate_submit(self, payload) -> dict:
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_request", "Send a JSON object.")
        prompt = str(payload.get("prompt") or "").strip()
        if len(prompt) < 8:
            raise ApiError(400, "invalid_prompt", "Describe the film in at least 8 characters.")
        if len(prompt) > 500:
            raise ApiError(400, "invalid_prompt", "Keep the prompt to 500 characters or fewer.")
        try:
            shots = as_int(payload.get("shots"), self.limits["shots_default"])
            max_repairs = as_int(payload.get("max_repairs"), self.limits["max_repairs_default"])
            seed = as_int(payload.get("seed"), 42)
            max_cost = round(as_float(payload.get("max_cost"), self.limits["cost_default"]), 2)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_option", "Shots, repairs, seed and cost limit must be numbers.")
        if not self.limits["shots_min"] <= shots <= self.limits["shots_max"]:
            raise ApiError(400, "invalid_option", f"Shots must be between {self.limits['shots_min']} and {self.limits['shots_max']}.")
        if not 0 <= max_repairs <= self.limits["max_repairs_max"]:
            raise ApiError(400, "invalid_option", f"Max repairs must be between 0 and {self.limits['max_repairs_max']}.")
        if not 0 <= seed <= 2147483647:
            raise ApiError(400, "invalid_option", "Seed must be between 0 and 2147483647.")
        if not self.limits["cost_min"] <= max_cost <= self.limits["cost_max"]:
            raise ApiError(400, "invalid_option",
                           f"Cost limit must be between ${self.limits['cost_min']:.2f} and ${self.limits['cost_max']:.2f}.")
        voice = str(payload.get("voice") or "nova").strip().lower()
        if voice not in VOICES:
            raise ApiError(400, "invalid_option", "Choose a supported voice.")
        return {"prompt": prompt, "shots": shots, "max_repairs": max_repairs, "seed": seed,
                "max_cost": max_cost, "voice": voice, "title": clean_title(payload.get("title"))}

    def submit(self, sid: str, payload) -> Run:
        with self.lock:
            session = self.sessions.get(sid)
        if not session or session.expires_at <= time.time():
            raise ApiError(401, "not_signed_in", "Sign in with Pollinations to direct a run.")
        opts = self.validate_submit(payload)
        self._check_quota(session)
        ukey = self._ukey(session)
        with self.lock:
            for existing in self.runs.values():
                if existing.owner == sid and existing.meta.get("status") in ("queued", "running"):
                    raise ApiError(409, "already_running",
                                   "You already have a run in progress. Wait for it to finish or stop it first.")
            pending = sum(1 for r in self.runs.values() if r.meta.get("status") == "queued")
            if pending >= self.max_queue:
                raise ApiError(429, "queue_full", "The queue is full. Try again when a run finishes.")
            run_id = "run-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
            view_token = secrets.token_urlsafe(24)
            work = self.store / run_id
            work.mkdir(parents=True, exist_ok=True)
            (work / "prompt.txt").write_text(opts["prompt"], encoding="utf-8")
            created = now_iso()
            meta = {
                "id": run_id, "view_token": view_token, "owner": sid, "example": False,
                "created_at": created, "started_at": None, "ended_at": None,
                "prompt": opts["prompt"], "title": opts["title"], "status": "queued", "outcome": None,
                "duration_s": None, "cost_usd": None, "media_url": None, "review_pass": None,
                "warnings": [], "error": None, "media_base": f"/media/{run_id}/",
                "options": {k: opts[k] for k in ("shots", "voice", "seed", "max_repairs", "max_cost", "title")},
                "root_id": run_id, "parent_id": None, "version": 1,
                "quota_user": ukey, "quota_cost_recorded": False, "example_id": None,
            }
            run = Run(id=run_id, view_token=view_token, owner=sid, meta=meta, work=work, media_dir=work,
                      api_key=session.api_key)
            self.runs[run_id] = run
            self.by_token[view_token] = run
            self._persist(run)
            self._count_run(session)
            self.queue.put(run_id)
        return run

    # ---------- edit as a new version ----------
    def _read_plan(self, run: Run) -> dict | None:
        plan = read_json(run.work / "plan.json", None)
        if not isinstance(plan, dict):
            result = read_json(run.work / "result.json", {}) or {}
            plan = result.get("plan") if isinstance(result, dict) else None
        return plan if isinstance(plan, dict) else None

    def validate_edit(self, run: Run, payload) -> tuple[dict, float]:
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_request", "Send a JSON object.")
        plan = self._read_plan(run)
        if not plan or not isinstance(plan.get("shots"), list) or not plan["shots"]:
            raise ApiError(409, "no_plan", "This run has no cut plan to edit.")
        plan = json.loads(json.dumps(plan))
        if payload.get("title") is not None:
            plan["title"] = clean_title(payload.get("title")) or plan.get("title") or "Untitled"
        if payload.get("logline") is not None:
            plan["logline"] = re.sub(r"[\x00-\x1f\x7f]", " ", str(payload.get("logline"))).strip()[:300]
        if payload.get("style") is not None:
            plan["style"] = re.sub(r"[\x00-\x1f\x7f]", " ", str(payload.get("style"))).strip()[:500]
        edits = payload.get("shots")
        if edits is not None:
            if not isinstance(edits, list) or not edits:
                raise ApiError(400, "invalid_edit", "Send the shot changes as a list.")
            by_id = {s.get("id"): s for s in plan["shots"] if isinstance(s, dict)}
            seen = set()
            for item in edits:
                if not isinstance(item, dict):
                    raise ApiError(400, "invalid_edit", "Each shot change must be an object.")
                sid = str(item.get("id") or "")
                if sid not in by_id or sid in seen:
                    raise ApiError(400, "invalid_edit", "Unknown or duplicate shot id.")
                seen.add(sid)
                shot = by_id[sid]
                if "caption" in item:
                    shot["caption"] = re.sub(r"[\x00-\x1f\x7f]", " ", str(item.get("caption") or "")).strip()[:80]
                if "narration" in item:
                    shot["narration"] = re.sub(r"[\x00-\x1f\x7f]", " ", str(item.get("narration") or "")).strip()[:300]
                if "image_prompt" in item:
                    prompt = re.sub(r"[\x00-\x1f\x7f]", " ", str(item.get("image_prompt") or "")).strip()
                    if len(prompt) < 8:
                        raise ApiError(400, "invalid_edit", "Each shot prompt needs at least 8 characters.")
                    if len(prompt) > 1000:
                        raise ApiError(400, "invalid_edit", "Keep each shot prompt to 1000 characters or fewer.")
                    shot["image_prompt"] = prompt
                if "seconds" in item:
                    try:
                        seconds = round(as_float(item.get("seconds"), float(shot.get("seconds") or 4.0)), 2)
                    except (TypeError, ValueError):
                        raise ApiError(400, "invalid_edit", "Shot duration must be a number.")
                    if not 1.0 <= seconds <= 10.0:
                        raise ApiError(400, "invalid_edit", "Shot duration must be between 1 and 10 seconds.")
                    shot["seconds"] = seconds
        default_cost = float(((run.meta.get("options") or {}).get("max_cost")) or self.limits["cost_default"])
        try:
            max_cost = round(as_float(payload.get("max_cost"), default_cost), 2)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_option", "Cost limit must be a number.")
        if not self.limits["cost_min"] <= max_cost <= self.limits["cost_max"]:
            raise ApiError(400, "invalid_option",
                           f"Cost limit must be between ${self.limits['cost_min']:.2f} and ${self.limits['cost_max']:.2f}.")
        return plan, max_cost

    def edit_run(self, run_id: str, sid: str, payload) -> Run:
        with self.lock:
            session = self.sessions.get(sid)
            parent = self.runs.get(run_id)
        if not session or session.expires_at <= time.time():
            raise ApiError(401, "not_signed_in", "Sign in with Pollinations to edit a run.")
        if not parent:
            raise ApiError(404, "not_found", "Run not found.")
        if parent.owner is None or parent.owner != sid:
            raise ApiError(403, "not_your_run", "Only the director of this run can edit it.")
        if parent.meta.get("status") != "done":
            raise ApiError(409, "not_editable", "Only a finished run can be edited and re-rendered.")
        plan, max_cost = self.validate_edit(parent, payload)
        self._check_quota(session)
        ukey = self._ukey(session)
        with self.lock:
            for existing in self.runs.values():
                if existing.owner == sid and existing.meta.get("status") in ("queued", "running"):
                    raise ApiError(409, "already_running",
                                   "You already have a run in progress. Wait for it to finish or stop it first.")
            pending = sum(1 for r in self.runs.values() if r.meta.get("status") == "queued")
            if pending >= self.max_queue:
                raise ApiError(429, "queue_full", "The queue is full. Try again when a run finishes.")
            child_id = "run-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
            view_token = secrets.token_urlsafe(24)
            work = self.store / child_id
            work.mkdir(parents=True, exist_ok=True)
            prompt = parent.meta.get("prompt") or ""
            (work / "prompt.txt").write_text(prompt, encoding="utf-8")
            (work / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
            opts = dict(parent.meta.get("options") or {})
            opts.update({"shots": len(plan["shots"]), "title": plan.get("title"), "max_cost": max_cost,
                         "edited": True})
            opts.setdefault("voice", "nova")
            opts.setdefault("seed", 42)
            opts.setdefault("max_repairs", self.limits["max_repairs_default"])
            meta = {
                "id": child_id, "view_token": view_token, "owner": sid, "example": False,
                "created_at": now_iso(), "started_at": None, "ended_at": None,
                "prompt": prompt, "title": plan.get("title"), "status": "queued", "outcome": None,
                "duration_s": None, "cost_usd": None, "media_url": None, "review_pass": None,
                "warnings": [], "error": None, "media_base": f"/media/{child_id}/",
                "options": opts, "reuse_plan": True,
                "root_id": parent.meta.get("root_id") or parent.id, "parent_id": parent.id,
                "version": int(parent.meta.get("version") or 1) + 1,
                "quota_user": ukey, "quota_cost_recorded": False, "example_id": None,
            }
            child = Run(id=child_id, view_token=view_token, owner=sid, meta=meta, work=work, media_dir=work,
                        api_key=session.api_key)
            self.runs[child_id] = child
            self.by_token[view_token] = child
            self._persist(child)
            self._count_run(session)
            self.queue.put(child_id)
        return child

    def publish_run(self, run_id: str, sid: str) -> dict:
        with self.lock:
            session = self.sessions.get(sid)
            run = self.runs.get(run_id)
        if not session or session.expires_at <= time.time():
            raise ApiError(401, "not_signed_in", "Sign in with Pollinations to publish a run.")
        if not run:
            raise ApiError(404, "not_found", "Run not found.")
        if run.owner is None or run.owner != sid:
            raise ApiError(403, "not_your_run", "Only the director of this run can publish it.")
        if run.meta.get("status") != "done":
            raise ApiError(409, "not_publishable", "Only a finished run can be published.")
        if not run.meta.get("review_pass"):
            raise ApiError(409, "not_approved", "The vision review must pass before a run can be published.")
        if run.meta.get("example_id"):
            return {"ok": True, "already_published": True, "example_id": run.meta["example_id"],
                    "view_url": run.meta.get("published_url") or f"/v/{run.view_token}",
                    "gallery_url": "/runs", "message": "This run is already in the gallery."}
        try:
            result = publish_example(run.work, run.meta, store=self.gallery_store)
        except StoreError:
            # Keep storage details and internal addresses out of the browser response.
            raise ApiError(502, "publish_failed", "Publishing failed: the gallery storage is not reachable right now.")
        except Exception as exc:  # noqa: BLE001
            raise ApiError(502, "publish_failed", scrub_text(f"Publishing failed: {exc}", run.work))
        with self.lock:
            run.meta["example_id"] = result["example_id"]
            run.meta["published_at"] = now_iso()
            run.meta["published_url"] = result.get("view_url")
            self._persist(run)
        result["ok"] = True
        return result

    def find_by_id(self, run_id: str) -> Run:
        with self.lock:
            run = self.runs.get(run_id)
        if not run:
            raise ApiError(404, "not_found", "Run not found.")
        return run

    def find_by_token(self, token: str) -> Run:
        with self.lock:
            run = self.by_token.get(token)
        if not run:
            raise ApiError(404, "not_found", "This viewer link does not exist.")
        return run

    def stop_run(self, run_id: str, sid: str) -> dict:
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                raise ApiError(404, "not_found", "Run not found.")
            if run.owner is None or run.owner != sid:
                raise ApiError(403, "not_your_run", "Only the director of this run can stop it.")
            status = run.meta.get("status")
            if status not in ("queued", "running"):
                raise ApiError(409, "already_finished", "This run has already finished.")
            run.stop_requested = True
            if status == "queued":
                run.meta["status"] = "stopped"
                run.meta["outcome"] = "stopped"
                run.meta["ended_at"] = now_iso()
                self._append_event_locked(run, "run.stopped", {"status": "stopped", "spent_usd": 0.0})
                self._persist(run)
                return {"ok": True, "status": "stopped"}
            proc = run.proc
        self._kill_process(proc)
        return {"ok": True, "status": "stopping"}

    # ---------- events ----------
    def _append_event_locked(self, run: Run, event_type: str, data: dict, ts: str | None = None) -> dict:
        run.seq += 1
        clean = {}
        for key, value in data.items():
            clean[key] = scrub_text(value, run.work) if isinstance(value, str) else value
        event = {"v": 1, "seq": run.seq, "ts": ts or now_iso(), "type": event_type, "data": clean}
        run.events_path.parent.mkdir(parents=True, exist_ok=True)
        with run.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        return event

    # ---------- worker ----------
    def _worker(self) -> None:
        while True:
            run_id = self.queue.get()
            run = None
            try:
                with self.lock:
                    run = self.runs.get(run_id)
                    if not run or run.meta.get("status") != "queued":
                        continue
                    run.meta["status"] = "running"
                    run.meta["started_at"] = now_iso()
                    self._persist(run)
                self._run_pipeline(run)
            except Exception as exc:  # never kill the worker
                try:
                    self._fail_run(run, f"Studio error: {exc}")
                except Exception:
                    pass
            finally:
                self.queue.task_done()

    def _fail_run(self, run: Run | None, message: str) -> None:
        if not run:
            return
        with self.lock:
            if run.meta.get("status") in ("done", "failed", "stopped"):
                return
            run.meta["status"] = "failed"
            run.meta["outcome"] = "failed"
            run.meta["error"] = scrub_text(message, run.work)
            run.meta["ended_at"] = now_iso()
            self._append_event_locked(run, "run.error", {"status": "failed", "error": "runtime",
                                                        "message": run.meta["error"]})
            self._persist(run)

    def _run_pipeline(self, run: Run) -> None:
        ffmpeg = shutil.which("ffmpeg") or os.environ.get("FFMPEG_BIN")
        ffprobe = shutil.which("ffprobe") or os.environ.get("FFPROBE_BIN")
        ffmpeg_ok = bool(ffmpeg and Path(ffmpeg).exists())
        ffprobe_ok = bool(ffprobe and Path(ffprobe).exists())
        if not self.fake_provider and not (ffmpeg_ok and ffprobe_ok):
            self._fail_run(run, "FFmpeg and ffprobe are required. Put them on PATH or set FFMPEG_BIN and FFPROBE_BIN.")
            return
        pipeline = self.fake_pipeline if self.fake_provider else self.pipeline
        opts = run.meta["options"]
        cmd = [sys.executable, str(pipeline), "--prompt-file", str(run.work / "prompt.txt"),
               "--out", str(run.work), "--shots", str(opts.get("shots", 3)), "--voice", opts.get("voice", "nova"),
               "--seed", str(opts.get("seed", 42)), "--max-repairs", str(opts.get("max_repairs", 2)),
               "--max-cost", f"{float(opts.get('max_cost', 0.25)):.2f}"]
        if run.meta.get("reuse_plan"):
            cmd += ["--plan", str(run.work / "plan.json")]
        if opts.get("title"):
            cmd += ["--title", str(opts["title"])]
        env = os.environ.copy()
        env["POLLINATIONS_API_KEY"] = run.api_key or ""
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["FFMPEG_BIN"] = ffmpeg if ffmpeg_ok else ""
        env["FFPROBE_BIN"] = ffprobe if ffprobe_ok else ""
        log_path = run.work / "process.log"
        with log_path.open("ab") as log_file:
            with self.lock:
                if run.stop_requested:
                    run.meta["status"] = "stopped"
                    run.meta["outcome"] = "stopped"
                    run.meta["ended_at"] = now_iso()
                    self._append_event_locked(run, "run.stopped", {"status": "stopped"})
                    self._persist(run)
                    return
                proc = subprocess.Popen(
                    cmd, cwd=str(run.work), env=env, stdout=log_file, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=(os.name != "nt"),
                )
                run.proc = proc
            if run.stop_requested:
                self._kill_process(proc)
            exit_code = proc.wait()
        self._finalize_run(run, exit_code)

    def _kill_process(self, proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               capture_output=True, timeout=10)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    def _finalize_run(self, run: Run, exit_code: int) -> None:
        with self.lock:
            run.proc = None
            events = read_events(run.events_path)
            last_type = events[-1].get("type") if events else None
            if last_type not in TERMINAL_EVENTS:
                if run.stop_requested:
                    self._append_event_locked(run, "run.stopped", {"status": "stopped"})
                else:
                    tail = ""
                    try:
                        lines = (run.work / "process.log").read_text(encoding="utf-8", errors="replace").splitlines()
                        tail = lines[-1][:300] if lines else ""
                    except Exception:
                        pass
                    message = f"Pipeline exited with code {exit_code}." + (f" {tail}" if tail else "")
                    self._append_event_locked(run, "run.error", {"status": "failed", "error": "runtime",
                                                                 "message": scrub_text(message, run.work)})
                events = read_events(run.events_path)
                last_type = events[-1].get("type") if events else "run.error"
            terminal = events[-1] if events else {}
            tdata = terminal.get("data") or {}
            result = read_json(run.work / "result.json", None)
            meta = run.meta
            meta["ended_at"] = now_iso()
            for event in events:
                data = event.get("data") or {}
                if event.get("type") == "plan.ready" and data.get("title"):
                    meta["title"] = data["title"]
                if event.get("type") == "cost.update" and data.get("spent_usd") is not None:
                    meta["cost_usd"] = data["spent_usd"]
            if last_type == "run.done":
                if isinstance(result, dict):
                    meta["title"] = result.get("title") or meta.get("title")
                    meta["media_url"] = result.get("media_url")
                    output = result.get("output") or {}
                    meta["duration_s"] = output.get("duration_s")
                    meta["cost_usd"] = (result.get("cost") or {}).get("total_credits_spent_usd", meta.get("cost_usd"))
                    rounds = result.get("review_rounds") or []
                    verdict = (rounds[-1].get("verdict") or {}) if rounds else {}
                    meta["review_pass"] = bool(verdict.get("pass"))
                    meta["warnings"] = [i.get("problem", "") for i in verdict.get("issues", [])]
                meta["title"] = tdata.get("title") or meta.get("title")
                meta["outcome"] = tdata.get("outcome") or "warn"
                meta["duration_s"] = tdata.get("duration_s", meta.get("duration_s"))
                meta["cost_usd"] = tdata.get("cost_usd", meta.get("cost_usd"))
                meta["media_url"] = tdata.get("media_url", meta.get("media_url"))
                meta["review_pass"] = bool(tdata.get("review_pass", meta.get("review_pass")))
                meta["warnings"] = tdata.get("warnings") or meta.get("warnings") or []
                meta["status"] = "done"
                meta["error"] = None
            elif last_type == "run.stopped" or run.stop_requested:
                meta["status"] = "stopped"
                meta["outcome"] = "stopped"
                meta["error"] = None
            else:
                meta["status"] = "failed"
                meta["outcome"] = "failed"
                meta["error"] = tdata.get("message") or "The run failed."
            if meta.get("quota_user") and not meta.get("quota_cost_recorded"):
                try:
                    self._add_cost(meta["quota_user"], float(meta.get("cost_usd") or 0.0))
                except Exception:
                    pass
                meta["quota_cost_recorded"] = True
            self._persist(run)
            print(f"[studio] {run.id} {meta['status']} outcome={meta.get('outcome')} "
                  f"cost={meta.get('cost_usd')} title={meta.get('title')!r}", flush=True)
        self.prune_runs()


# ---------- HTTP ----------
class StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    studio: Studio


class Handler(BaseHTTPRequestHandler):
    server_version = "KinoProofStudio/1.0"
    server: StudioHTTPServer

    def log_message(self, fmt, *args):  # keep tokens and query strings out of logs
        return

    # ----- helpers -----
    def _security_headers(self, content_type: str) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)

    def _send_bytes(self, status: int, body: bytes, content_type: str, *, cache: str = "no-store",
                    extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._security_headers(content_type)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _redirect(self, location: str, extra: dict | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._security_headers("text/plain")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _sid(self) -> str | None:
        try:
            jar = http.cookies.SimpleCookie()
            jar.load(self.headers.get("Cookie", ""))
            morsel = jar.get(SESSION_COOKIE)
            return morsel.value if morsel else None
        except Exception:
            return None

    def _cookie(self, sid: str, max_age: int, secure: bool) -> str:
        path = self.server.studio.base_path or "/"
        cookie = f"{SESSION_COOKIE}={sid}; Path={path}; HttpOnly; SameSite=Lax; Max-Age={max_age}"
        return cookie + ("; Secure" if secure else "")

    def _is_secure_request(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"
                or (self.server.studio.public_url or "").startswith("https://"))

    def _require_session(self) -> tuple[str, Session]:
        sid = self._sid()
        session = self.server.studio.get_session(sid)
        if not session or not sid:
            raise ApiError(401, "not_signed_in", "Sign in with Pollinations to direct a run.")
        return sid, session

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "invalid_request", "Bad Content-Length.")
        if length < 0 or length > 65536:
            raise ApiError(413, "too_large", "Request body is too large.")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "invalid_request", "Request body must be valid JSON.")

    def _serve_gallery(self, path: str) -> None:
        store = self.server.studio.gallery_store
        if not store.configured():
            raise ApiError(503, "gallery_unavailable", "The gallery storage is not configured.")
        is_head = self.command == "HEAD"
        if path == "/gallery/data/runs/index.json" or re.fullmatch(r"/gallery/data/runs/[A-Za-z0-9_-]+\.json", path):
            key = path.lstrip("/")
            try:
                data = store.get_bytes(key)
            except KeyError:
                raise ApiError(404, "not_found", "Not found.")
            except StoreError:
                raise ApiError(503, "gallery_unavailable", "The gallery storage is not reachable right now.")
            self._send_bytes(200, b"" if is_head else data, "application/json; charset=utf-8", cache="no-store")
            return
        m = re.fullmatch(r"/gallery/media/([A-Za-z0-9_-]+)/(.+)", path)
        if not m:
            raise ApiError(404, "not_found", "Not found.")
        example_id, rel = m.group(1), m.group(2)
        if "\\" in rel or any(part in ("..", ".", "") for part in rel.split("/")):
            raise ApiError(404, "not_found", "File not found.")
        if Path(rel).suffix.lower() not in MEDIA_EXTENSIONS:
            raise ApiError(404, "not_found", "File not found.")
        key = f"gallery/media/{example_id}/{rel}"
        try:
            info = store.stat(key)
        except KeyError:
            raise ApiError(404, "not_found", "File not found.")
        except StoreError:
            raise ApiError(503, "gallery_unavailable", "The gallery storage is not reachable right now.")
        size = int(info.get("size") or 0)
        ctype = info.get("content_type") or content_type_for(key)
        start, end = 0, size - 1
        status = 200
        content_range = None
        range_header = self.headers.get("Range")
        if range_header:
            mm = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            valid = bool(mm and (mm.group(1) or mm.group(2)))
            if valid:
                if mm.group(1):
                    start = int(mm.group(1))
                    end = int(mm.group(2)) if mm.group(2) else size - 1
                else:
                    length = int(mm.group(2))
                    start = max(0, size - length)
                    end = size - 1
                end = min(end, size - 1)
                valid = size > 0 and 0 <= start <= end < size
            if not valid:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self._security_headers("text/plain")
                self.end_headers()
                return
            status = 206
            content_range = f"bytes {start}-{end}/{size}"
        length = (end - start + 1) if size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if content_range:
            self.send_header("Content-Range", content_range)
        # Never let the Vercel edge cache a partial (Range) response under the full URL.
        self.send_header("Cache-Control", "private, no-store")
        self._security_headers(ctype)
        self.end_headers()
        if is_head or length <= 0:
            return
        try:
            body = store.open_range(key, start, end)
        except (KeyError, StoreError):
            return
        remaining = length
        try:
            while remaining > 0:
                chunk = body.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                remaining -= len(chunk)
        finally:
            try:
                body.close()
            except Exception:
                pass

    def _serve_file(self, path: Path, *, cache: str = "no-cache", content_type: str | None = None) -> None:
        if not path.is_file():
            raise ApiError(404, "not_found", "File not found.")
        ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() == ".mp4":
            ctype = "video/mp4"
        elif path.suffix.lower() in (".jpg", ".jpeg"):
            ctype = "image/jpeg"
        elif path.suffix.lower() == ".svg":
            ctype = "image/svg+xml"
        elif path.suffix.lower() == ".js":
            ctype = "text/javascript; charset=utf-8"
        elif path.suffix.lower() == ".css":
            ctype = "text/css; charset=utf-8"
        elif path.suffix.lower() == ".json":
            ctype = "application/json; charset=utf-8"
        size = path.stat().st_size
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if range_header and path.suffix.lower() in (".mp4", ".mp3"):
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    length = int(m.group(2))
                    start = max(0, size - length)
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", cache)
        self._security_headers(ctype)
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                remaining -= len(chunk)

    # ----- dispatch -----
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)
        base = self.server.studio.base_path
        if base and (path == base or path.startswith(base + "/")):
            path = path[len(base):] or "/"
        try:
            self._route(method, path, query)
        except ApiError as exc:
            try:
                self._send_error_json(exc.status, exc.code, exc.message)
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:  # noqa: BLE001
            try:
                self._send_error_json(500, "server_error", "The studio hit an unexpected error.")
            except Exception:
                pass
            print(f"[studio] request error on {path}: {type(exc).__name__}", flush=True)

    def _client_ip(self) -> str:
        forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded and re.fullmatch(r"[0-9a-fA-F:.]+", forwarded):
            return forwarded
        return self.client_address[0] if self.client_address else "unknown"

    def _route(self, method: str, path: str, query: dict) -> None:
        studio = self.server.studio
        if path.startswith("/api/") and path != "/api/health":
            studio.check_rate("api:" + self._client_ip(), studio.rate_limit_per_min * 4, 60)
        if method == "GET" and path == "/api/health":
            self._send_json(200, {"ok": True, "mode": "runner", "auth": "pollinations-oauth",
                                  "service": "kinoproof-studio", "provider": "stub" if studio.fake_provider else "live",
                                  "gallery": "s3" if studio.gallery_store.configured() else "off",
                                  "base_path": studio.base_path, "time": now_iso()})
            return
        if method == "GET" and path.startswith("/gallery/"):
            self._serve_gallery(path)
            return
        if method == "GET" and path == "/api/config":
            self._send_json(200, {
                "mode": "runner", "auth": {"provider": "pollinations", "flow": "oauth2-pkce",
                                           "app_key": bool(studio.app_key)},
                "limits": studio.limits, "voices": list(VOICES),
                "queue": {"max": studio.max_queue, "running": 1},
                "quota": {"runs_per_day": studio.max_runs_per_day, "cost_usd_per_day": studio.daily_cost_budget},
                "provider": "stub" if studio.fake_provider else "live",
                "base_path": studio.base_path,
                "dev_login": studio.dev_login,
            })
            return
        if method == "GET" and path == "/api/auth/login":
            studio.check_rate("login:" + self._client_ip(), studio.login_per_min, 60)
            redirect_uri = studio.redirect_uri(self.headers.get("Host"), self.headers.get("X-Forwarded-Proto"))
            self._redirect(studio.begin_login(redirect_uri))
            return
        if method == "GET" and path == "/api/auth/callback":
            prefix = studio.base_path
            if query.get("error"):
                self._redirect(prefix + "/?auth=denied")
                return
            try:
                sid, expires_in = studio.complete_login(
                    (query.get("code") or [""])[0], (query.get("state") or [""])[0])
            except ApiError:
                self._redirect(prefix + "/?auth=failed")
                return
            secure = self._is_secure_request()
            self._redirect(prefix + "/?auth=ok", {"Set-Cookie": self._cookie(sid, expires_in, secure)})
            return
        if method == "GET" and path == "/api/auth/session":
            session = studio.get_session(self._sid())
            if not session:
                self._send_json(200, {"authenticated": False, "user": None, "balance": None})
                return
            self._send_json(200, studio.session_info(session))
            return
        if method == "POST" and path == "/api/auth/logout":
            sid = self._sid()
            if sid:
                with studio.lock:
                    studio.sessions.pop(sid, None)
            self.send_response(200)
            body = b'{"ok":true}'
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._security_headers("application/json")
            self.send_header("Set-Cookie", self._cookie("", 0, self._is_secure_request()))
            self.end_headers()
            self.wfile.write(body)
            return
        if method == "POST" and path == "/api/auth/dev":
            client = self.client_address[0] if self.client_address else ""
            if not studio.dev_login or client not in ("127.0.0.1", "::1"):
                raise ApiError(404, "not_found", "Not found.")
            sid = studio.create_dev_session()
            session = studio.get_session(sid)
            self.send_response(200)
            body = json.dumps({"ok": True, "user": session.user if session else None}).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._security_headers("application/json")
            self.send_header("Set-Cookie", self._cookie(sid, 3600, self._is_secure_request()))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/runs" and method == "GET":
            self._send_json(200, {"runs": studio.list_runs()})
            return
        if path == "/api/runs" and method == "POST":
            studio.check_rate("submit:" + self._client_ip(), studio.submit_per_hour, 3600)
            sid, _session = self._require_session()
            payload = self._read_json_body()
            run = studio.submit(sid, payload)
            self._send_json(201, {"run": studio.list_row(run), "run_id": run.id,
                                  "view_url": f"/v/{run.view_token}"})
            return
        m = re.fullmatch(r"/api/runs/([A-Za-z0-9_-]+)(?:/(stream|events|stop|edit|publish|plan))?", path)
        if m:
            run_id, action = m.group(1), m.group(2)
            if method == "GET" and action is None:
                run = studio.find_by_id(run_id)
                self._send_json(200, studio.view_meta(run))
                return
            sid, _session = self._require_session()
            run = studio.find_by_id(run_id)
            if run.owner is None or run.owner != sid:
                raise ApiError(403, "not_your_run", "Only the director of this run can access it here.")
            if method == "POST" and action == "edit":
                studio.check_rate("submit:" + self._client_ip(), studio.submit_per_hour, 3600)
                payload = self._read_json_body()
                child = studio.edit_run(run_id, sid, payload)
                self._send_json(201, {"run": studio.list_row(child), "run_id": child.id,
                                      "view_url": f"/v/{child.view_token}", "parent_id": run.id})
                return
            if method == "GET" and action == "plan":
                plan = studio._read_plan(run)
                if not plan:
                    raise ApiError(404, "no_plan", "This run has no cut plan.")
                self._send_json(200, {"plan": plan})
                return
            if method == "POST" and action == "publish":
                result = studio.publish_run(run_id, sid)
                self._send_json(200, result)
                return
            if method == "GET" and action == "stream":
                self._sse(run, self._after_param(query))
                return
            if method == "GET" and action == "events":
                self._send_json(200, {"events": read_events(run.events_path)})
                return
            if method == "POST" and action == "stop":
                self._send_json(200, studio.stop_run(run_id, sid))
                return
            raise ApiError(404, "not_found", "Not found.")
        m = re.fullmatch(r"/api/view/([A-Za-z0-9_-]+)(?:/(stream|events))?", path)
        if m and method == "GET":
            run = studio.find_by_token(m.group(1))
            if m.group(2) is None:
                self._send_json(200, studio.view_meta(run))
                return
            if m.group(2) == "stream":
                self._sse(run, self._after_param(query))
                return
            self._send_json(200, {"events": read_events(run.events_path)})
            return
        m = re.fullmatch(r"/media/([A-Za-z0-9_-]+)/(.+)", path)
        if m and method in ("GET", "HEAD"):
            run = studio.find_by_id(m.group(1))
            rel = m.group(2)
            if "\\" in rel or any(part in ("..", ".") for part in rel.split("/")):
                raise ApiError(404, "not_found", "File not found.")
            base = run.media_dir.resolve()
            target = (base / rel).resolve()
            try:
                target.relative_to(base)
            except ValueError:
                raise ApiError(404, "not_found", "File not found.")
            if target.suffix.lower() not in MEDIA_EXTENSIONS:
                raise ApiError(404, "not_found", "File not found.")
            self._serve_file(target, cache="no-cache")
            return
        if method in ("GET", "HEAD") and path.startswith("/assets/"):
            name = path[len("/assets/"):]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                raise ApiError(404, "not_found", "File not found.")
            self._serve_file(WEB_DIR / "assets" / name, cache="public, max-age=60")
            return
        if method in ("GET", "HEAD") and path == "/favicon.svg":
            self._serve_file(WEB_DIR / "favicon.svg", cache="public, max-age=300", content_type="image/svg+xml")
            return
        if method in ("GET", "HEAD") and (path in ("/", "/runs", "/studio") or re.fullmatch(r"/v/[A-Za-z0-9_-]+", path)):
            self._serve_index()
            return
        raise ApiError(404, "not_found", "Not found.")

    def _serve_index(self) -> None:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        base = self.server.studio.base_path
        if base:
            html = html.replace("<head>", f'<head>\n  <meta name="kp-base" content="{base}">', 1)
            html = html.replace('href="/assets/', f'href="{base}/assets/')
            html = html.replace('src="/assets/', f'src="{base}/assets/')
            html = html.replace('href="/favicon.svg"', f'href="{base}/favicon.svg"')
        self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8", cache="no-cache")

    def _after_param(self, query: dict) -> int:
        try:
            after = query.get("after", [None])[0]
            last_id = self.headers.get("Last-Event-ID")
            value = after if after is not None else last_id
            return max(0, int(value)) if value else 0
        except (TypeError, ValueError):
            return 0

    def _sse(self, run: Run, after: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._security_headers("text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 1500\n\n")
            self.wfile.flush()
            offset = 0
            last_seq = after
            last_data_at = time.time()
            last_beat = time.time()
            events_path = run.events_path
            while True:
                wrote = False
                terminal = False
                if events_path.exists():
                    with events_path.open("r", encoding="utf-8", errors="replace") as f:
                        f.seek(offset)
                        chunk = f.read()
                        offset = f.tell()
                    for line in chunk.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        seq = int(event.get("seq") or 0)
                        if seq <= last_seq:
                            continue
                        payload = scrub_text(json.dumps(event, ensure_ascii=False, separators=(",", ":")), run.work)
                        # One default SSE event type: EventSource.onmessage receives every event.
                        message = f"id: {seq}\ndata: {payload}\n\n"
                        self.wfile.write(message.encode("utf-8"))
                        last_seq = seq
                        wrote = True
                        last_data_at = time.time()
                        if event.get("type") in TERMINAL_EVENTS:
                            terminal = True
                if wrote:
                    self.wfile.flush()
                if terminal:
                    break
                status = run.meta.get("status")
                if status in ("done", "failed", "stopped") and time.time() - last_data_at > 0.6:
                    break
                now = time.time()
                if now - last_beat >= 10:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_beat = now
                time.sleep(0.2)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


def main() -> None:
    ap = argparse.ArgumentParser(description="KinoProof Studio server (stdlib only)")
    ap.add_argument("--host", default=os.environ.get("STUDIO_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("STUDIO_PORT", "8787")))
    ap.add_argument("--store", default=os.environ.get("STUDIO_STORE", str(ROOT / "studio_runs")))
    ap.add_argument("--public-url", default=os.environ.get("STUDIO_PUBLIC_URL") or None,
                    help="public base URL of the studio, e.g. https://studio.example.com")
    ap.add_argument("--dev-login", action="store_true", default=os.environ.get("STUDIO_DEV_LOGIN") == "1",
                    help="loopback-only test sign-in using POLLINATIONS_API_KEY; never use in production")
    ap.add_argument("--no-examples", action="store_true", help="do not import the examples/ gallery")
    ap.add_argument("--fake-provider", action="store_true", default=os.environ.get("STUDIO_FAKE_PROVIDER") == "1",
                    help="use the stub pipeline (no paid API calls) for the whole chain")
    ap.add_argument("--max-runs-per-day", type=int, default=int(os.environ.get("STUDIO_MAX_RUNS_PER_DAY", "6")))
    ap.add_argument("--daily-cost-usd", type=float, default=float(os.environ.get("STUDIO_DAILY_COST_USD", "1.00")))
    ap.add_argument("--retention-days", type=int, default=int(os.environ.get("STUDIO_RETENTION_DAYS", "14")))
    ap.add_argument("--retention-max-runs", type=int, default=int(os.environ.get("STUDIO_RETENTION_MAX_RUNS", "100")))
    ap.add_argument("--max-queue", type=int, default=int(os.environ.get("STUDIO_MAX_QUEUE", "8")))
    ap.add_argument("--repo-root", default=os.environ.get("STUDIO_REPO_ROOT") or str(ROOT))
    args = ap.parse_args()

    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if args.dev_login and (not loopback or (args.public_url or "").startswith("https://")):
        raise SystemExit("--dev-login is only allowed on a loopback host without a public HTTPS URL.")
    dev_key = os.environ.get("POLLINATIONS_API_KEY", "").strip() if args.dev_login else None
    studio = Studio(store=Path(args.store), public_url=args.public_url,
                    app_key=os.environ.get("POLLINATIONS_APP_KEY"), dev_login=args.dev_login,
                    dev_key=dev_key, import_examples=not args.no_examples,
                    fake_provider=args.fake_provider, max_runs_per_day=args.max_runs_per_day,
                    daily_cost_budget=args.daily_cost_usd, retention_days=args.retention_days,
                    retention_max_runs=args.retention_max_runs, max_queue=args.max_queue,
                    repo_root=Path(args.repo_root),
                    base_path=os.environ.get("STUDIO_BASE_PATH") or None)
    server = StudioHTTPServer((args.host, args.port), Handler)
    server.studio = studio
    port = server.server_address[1]
    host_for_url = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    base = studio.public_url or f"http://{host_for_url}:{port}"
    redirect = studio.redirect_uri(f"{host_for_url}:{port}")
    ffmpeg = shutil.which("ffmpeg") or os.environ.get("FFMPEG_BIN")
    print(f"KinoProof Studio listening on {base}", flush=True)
    print(f"  store: {studio.store}", flush=True)
    print(f"  sign-in: Pollinations OAuth 2.1 + PKCE (app key: {'set' if studio.app_key else 'not set'})", flush=True)
    print(f"  redirect URI: {redirect}", flush=True)
    print(f"  FFmpeg: {'found' if ffmpeg else 'NOT FOUND (set FFMPEG_BIN and FFPROBE_BIN)'}", flush=True)
    print(f"  gallery: {'S3' if studio.gallery_store.configured() else 'not configured'}", flush=True)
    print(f"  runs loaded: {len(studio.runs)}", flush=True)
    if args.dev_login:
        print("  dev login: ON (loopback test session only)", flush=True)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
