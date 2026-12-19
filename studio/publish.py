"""Publish a finished studio run to examples/ and the static Vercel gallery.

One call copies the public parts of a run (plan, events, shots, frames, final
video, logs) into examples/run-NN-slug, rebuilds web/data/runs/ with the static
gallery builder, commits the result as GekkeTovie, and pushes to GitHub so the
Vercel Git integration deploys it. No secrets or machine paths are copied.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

KEY_PATTERN = re.compile(r"sk_[A-Za-z0-9_-]{8,}")
ABS_PATH_PATTERN = re.compile(r"(?:[A-Za-z]:\\[^\s\"']+|/(?:home|Users|root|tmp)/[^\s\"']+)")
DEFAULT_MEDIA = "https://raw.githubusercontent.com/GekkeTovie/kinoproof/main/examples/{id}/"
REPO_SLUG = "GekkeTovie/kinoproof"


def scrub_text(text: str, work: Path | None = None) -> str:
    text = str(text)
    if work is not None:
        for raw in {str(work), Path(work).as_posix()}:
            text = text.replace(raw, ".")
    text = KEY_PATTERN.sub("[redacted]", text)
    text = ABS_PATH_PATTERN.sub("[path]", text)
    return text


def slugify(value: str, fallback: str = "cut") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return (slug[:40].strip("-") or fallback)


def _canonical_events(events: list[dict], work: Path) -> list[dict]:
    out = []
    ordered = sorted(events, key=lambda e: int(e.get("seq") or 0))
    for seq, event in enumerate(ordered, 1):
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        clean_data = {k: (scrub_text(v, work) if isinstance(v, str) else v) for k, v in data.items()}
        out.append({"v": 1, "seq": seq, "ts": event.get("ts"), "type": event.get("type"), "data": clean_data})
    return out


def export_run(work: Path, meta: dict, repo_root: Path) -> dict:
    """Copy a finished studio run into examples/ and return its public identity."""
    work = Path(work)
    repo_root = Path(repo_root)
    examples = repo_root / "examples"
    examples.mkdir(parents=True, exist_ok=True)

    # Reuse the folder when this studio run was published before.
    example_id = meta.get("example_id")
    if not example_id:
        for folder in sorted(examples.glob("run-*")):
            public_meta = _read_json(folder / "meta.json") or {}
            if public_meta.get("studio_run_id") == meta.get("id"):
                example_id = folder.name
                break
    if not example_id:
        numbers = []
        for folder in examples.glob("run-*"):
            m = re.match(r"run-(\d+)-", folder.name)
            if m:
                numbers.append(int(m.group(1)))
        number = (max(numbers) + 1) if numbers else 1
        example_id = f"run-{number:02d}-{slugify(meta.get('title') or '', 'cut')}"
    folder = examples / example_id
    folder.mkdir(parents=True, exist_ok=True)

    plan = _read_json(work / "plan.json") or (_read_json(work / "result.json") or {}).get("plan")
    if isinstance(plan, dict):
        (folder / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    for name in ("result.json", "prompt.txt"):
        src = work / name
        if src.exists():
            text = src.read_text(encoding="utf-8", errors="replace")
            if name == "result.json":
                try:
                    text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
                except json.JSONDecodeError:
                    pass
            (folder / name).write_text(scrub_text(text, work), encoding="utf-8")

    events_path = work / "events.jsonl"
    events = []
    if events_path.exists():
        for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    events = _canonical_events(events, work)
    (folder / "events.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in events), encoding="utf-8")

    for name in ("final.mp4", "director.log"):
        src = work / name
        if src.exists():
            if name.endswith(".log"):
                (folder / name).write_text(scrub_text(src.read_text(encoding="utf-8", errors="replace"), work),
                                           encoding="utf-8")
            else:
                shutil.copy2(src, folder / name)
    for sub, patterns in (("shots", ("s*.jpg", "s*.mp3", "s*.png", "s*.webp")), ("frames", ("*.jpg", "*.png"))):
        src_dir = work / sub
        if src_dir.is_dir():
            dst_dir = folder / sub
            dst_dir.mkdir(parents=True, exist_ok=True)
            for pattern in patterns:
                for src in src_dir.glob(pattern):
                    shutil.copy2(src, dst_dir / src.name)
    render_src = work / "render" / "log.txt"
    if render_src.exists():
        (folder / "render").mkdir(exist_ok=True)
        (folder / "render" / "log.txt").write_text(
            scrub_text(render_src.read_text(encoding="utf-8", errors="replace"), work), encoding="utf-8")
    for review in work.glob("review-round-*.json"):
        (folder / review.name).write_text(scrub_text(review.read_text(encoding="utf-8", errors="replace"), work),
                                          encoding="utf-8")

    token = meta.get("view_token") or secrets.token_urlsafe(18)
    public_meta = {
        "id": example_id, "example": True, "title": meta.get("title"), "prompt": meta.get("prompt") or "",
        "status": "done", "outcome": meta.get("outcome") or "warn", "duration_s": meta.get("duration_s"),
        "cost_usd": meta.get("cost_usd"), "created_at": meta.get("created_at") or meta.get("started_at"),
        "ended_at": meta.get("ended_at"), "media_url": meta.get("media_url"),
        "review_pass": bool(meta.get("review_pass")), "warnings": meta.get("warnings") or [],
        "options": meta.get("options") or {}, "view_token": token, "studio_run_id": meta.get("id"),
        "version": meta.get("version") or 1, "parent_id": meta.get("parent_id"),
        "root_id": meta.get("root_id"), "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (folder / "meta.json").write_text(json.dumps(public_meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"example_id": example_id, "folder": folder, "token": token, "events": len(events)}


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _git(repo_root: Path, args: list[str], *, env: dict | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        full_env.update(env)
    return subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True, text=True,
                          timeout=timeout, env=full_env)


def publish_run(work: Path, meta: dict, repo_root: Path, *, push: bool = True,
                github_token: str | None = None, deploy_hook: str | None = None) -> dict:
    """Export, rebuild the gallery, commit and push. Returns a status dict."""
    try:
        from .examples import build_static_runs
    except ImportError:
        from examples import build_static_runs

    repo_root = Path(repo_root)
    exported = export_run(work, meta, repo_root)
    rows = build_static_runs(repo_root, repo_root / "web" / "data" / "runs", DEFAULT_MEDIA)
    result = {
        "example_id": exported["example_id"], "token": exported["token"],
        "view_url": f"/v/{exported['token']}", "gallery_url": "/runs",
        "event_count": exported["events"], "runs_in_gallery": len(rows),
        "committed": False, "pushed": False, "deployed": False, "message": "",
    }
    if not (repo_root / ".git").exists():
        result["message"] = "Published files are ready, but this studio folder is not a git checkout."
        return result
    rel_example = f"examples/{exported['example_id']}"
    _git(repo_root, ["add", "--", rel_example, "web/data/runs"])
    staged = _git(repo_root, ["diff", "--cached", "--quiet"])
    if staged.returncode != 0:
        title = scrub_text(str(meta.get("title") or exported["example_id"]))
        commit = _git(repo_root, [
            "-c", "user.name=GekkeTovie", "-c", "user.email=merlijndvries@gmail.com",
            "commit", "-m", f'Publish "{title}" to the gallery',
        ])
        if commit.returncode != 0:
            result["message"] = f"Files are ready, but the commit failed: {scrub_text((commit.stderr or commit.stdout).strip()[:200], work)}"
            return result
        result["committed"] = True

    if not push:
        result["message"] = "Published files and gallery data are ready. Push is off for this run."
        return result

    if github_token:
        remote = f"https://x-access-token:{github_token}@github.com/{REPO_SLUG}.git"
        pushed = _git(repo_root, ["push", remote, "HEAD:main"], timeout=90)
    else:
        pushed = _git(repo_root, ["push", "origin", "HEAD:main"], timeout=90)
    push_error = ""
    if pushed.returncode == 0:
        result["pushed"] = True
    else:
        push_error = scrub_text((pushed.stderr or pushed.stdout).strip()[:300], work)
        if github_token:
            push_error = push_error.replace(github_token, "[redacted]")
    if deploy_hook:
        try:
            req = urllib.request.Request(deploy_hook, data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                result["deployed"] = 200 <= resp.status < 300
        except Exception as exc:  # noqa: BLE001
            result["deploy_error"] = str(exc)[:160]
    if result["pushed"] or result["deployed"]:
        result["message"] = "Published to the gallery. The deploy starts from the push."
    else:
        result["message"] = ("Published files and gallery data are committed, but the push needs git credentials. "
                             f"{push_error}").strip()
    return result
