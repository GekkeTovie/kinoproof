"""Publish a finished studio run to the S3 gallery (MinIO on the NUC).

Publishing uploads the public parts of a run (plan, events, shots, frames,
final video, logs) to the gallery bucket, writes the viewer payload and the
gallery index entry. No git commit, push or GitHub token is involved. A Vercel
rewrite serves the published gallery data and media through the studio server,
which reads the same bucket.

Layout in the bucket (logical keys; an optional STUDIO_S3_PREFIX is applied by
GalleryStore):

  gallery/media/<example_id>/...     public files of the run
  gallery/data/runs/index.json       gallery index (all published runs)
  gallery/data/runs/<token>.json     viewer payload (meta + events)
  gallery/runs/<example_id>.json     one row per published run

Publishing the same run again is idempotent: it reuses the example id and
viewer token and rewrites the same objects. Other runs and older versions are
never changed. Secrets and machine paths are scrubbed before upload.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

try:
    from .examples import load_studio_events, synthesize_events
    from .s3_store import GalleryStore, StoreError
except ImportError:  # run as a script: python studio/publish.py
    from examples import load_studio_events, synthesize_events
    from s3_store import GalleryStore, StoreError

KEY_PATTERN = re.compile(r"sk_[A-Za-z0-9_-]{8,}")
ABS_PATH_PATTERN = re.compile(r"(?:[A-Za-z]:\\[^\s\"']+|/(?:home|Users|root|tmp)/[^\s\"']+)")

GALLERY_INDEX_KEY = "gallery/data/runs/index.json"
GALLERY_RUNS_PREFIX = "gallery/runs/"
GALLERY_MEDIA_PREFIX = "gallery/media/"
PUBLIC_MEDIA_BASE = "/gallery-media/{id}/"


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


def run_token_key(token: str) -> str:
    return f"gallery/data/runs/{token}.json"


def run_row_key(example_id: str) -> str:
    return f"{GALLERY_RUNS_PREFIX}{example_id}.json"


def media_key(example_id: str, rel: str) -> str:
    return f"{GALLERY_MEDIA_PREFIX}{example_id}/{rel}"


def _canonical_events(events: list[dict], work: Path) -> list[dict]:
    out = []
    ordered = sorted(events, key=lambda e: int(e.get("seq") or 0))
    for seq, event in enumerate(ordered, 1):
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        clean_data = {k: (scrub_text(v, work) if isinstance(v, str) else v) for k, v in data.items()}
        out.append({"v": 1, "seq": seq, "ts": event.get("ts"), "type": event.get("type"), "data": clean_data})
    return out


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _read_events_file(path: Path) -> list[dict]:
    events = []
    if not Path(path).exists():
        return events
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def stage_run(work: Path, meta: dict, dest: Path, *, example_id: str, token: str) -> dict:
    """Write the public files of a studio run into dest and return its public identity."""
    work = Path(work)
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)

    plan = _read_json(work / "plan.json") or (_read_json(work / "result.json") or {}).get("plan")
    if isinstance(plan, dict):
        (dest / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    for name in ("result.json", "prompt.txt"):
        src = work / name
        if src.exists():
            text = src.read_text(encoding="utf-8", errors="replace")
            if name == "result.json":
                try:
                    text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
                except json.JSONDecodeError:
                    pass
            (dest / name).write_text(scrub_text(text, work), encoding="utf-8")

    events = _canonical_events(_read_events_file(work / "events.jsonl"), work)
    (dest / "events.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in events), encoding="utf-8")

    for name in ("final.mp4", "director.log"):
        src = work / name
        if src.exists():
            if name.endswith(".log"):
                (dest / name).write_text(scrub_text(src.read_text(encoding="utf-8", errors="replace"), work),
                                        encoding="utf-8")
            else:
                shutil.copy2(src, dest / name)
    for sub, patterns in (("shots", ("s*.jpg", "s*.mp3", "s*.png", "s*.webp")), ("frames", ("*.jpg", "*.png"))):
        src_dir = work / sub
        if src_dir.is_dir():
            dst_dir = dest / sub
            dst_dir.mkdir(parents=True, exist_ok=True)
            for pattern in patterns:
                for src in src_dir.glob(pattern):
                    shutil.copy2(src, dst_dir / src.name)
    render_src = work / "render" / "log.txt"
    if render_src.exists():
        (dest / "render").mkdir(exist_ok=True)
        (dest / "render" / "log.txt").write_text(
            scrub_text(render_src.read_text(encoding="utf-8", errors="replace"), work), encoding="utf-8")
    for review in work.glob("review-round-*.json"):
        (dest / review.name).write_text(scrub_text(review.read_text(encoding="utf-8", errors="replace"), work),
                                        encoding="utf-8")

    public_meta = build_public_meta(meta, example_id, token)
    (dest / "meta.json").write_text(json.dumps(public_meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"example_id": example_id, "token": token, "events": events, "event_count": len(events),
            "public_meta": public_meta, "folder": dest}


def build_public_meta(meta: dict, example_id: str, token: str) -> dict:
    return {
        "id": example_id, "example": True, "title": meta.get("title"), "prompt": meta.get("prompt") or "",
        "status": "done", "outcome": meta.get("outcome") or "warn", "duration_s": meta.get("duration_s"),
        "cost_usd": meta.get("cost_usd"), "created_at": meta.get("created_at") or meta.get("started_at"),
        "ended_at": meta.get("ended_at"), "media_url": meta.get("media_url"),
        "review_pass": bool(meta.get("review_pass")), "warnings": meta.get("warnings") or [],
        "options": meta.get("options") or {}, "view_token": token, "studio_run_id": meta.get("id"),
        "version": meta.get("version") or 1, "parent_id": meta.get("parent_id"),
        "root_id": meta.get("root_id"), "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def build_row(public_meta: dict, example_id: str, token: str) -> dict:
    media_base = PUBLIC_MEDIA_BASE.format(id=example_id)
    return {
        "id": example_id, "token": token, "title": public_meta.get("title"),
        "prompt": public_meta.get("prompt") or "", "status": "done",
        "outcome": public_meta.get("outcome"), "duration_s": public_meta.get("duration_s"),
        "cost_usd": public_meta.get("cost_usd"), "created_at": public_meta.get("created_at"),
        "review_pass": public_meta.get("review_pass"), "warnings": public_meta.get("warnings") or [],
        "media_base": media_base, "version": public_meta.get("version") or 1,
        "parent_id": public_meta.get("parent_id"), "root_id": public_meta.get("root_id"),
        "studio_run_id": public_meta.get("studio_run_id"), "published_at": public_meta.get("published_at"),
        "thumb": media_base + "shots/s1.jpg", "view_url": f"/v/{token}",
    }


def _load_rows(store) -> list[dict]:
    rows = []
    for key in store.list_keys(GALLERY_RUNS_PREFIX):
        if not key.endswith(".json"):
            continue
        try:
            row = json.loads(store.get_bytes(key))
        except Exception:
            continue
        if isinstance(row, dict) and row.get("id") and row.get("token"):
            rows.append(row)
    return rows


def rebuild_index(store) -> list[dict]:
    rows = _load_rows(store)
    rows.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""), reverse=True)
    payload = {"runs": rows}
    store.put_bytes(GALLERY_INDEX_KEY, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
                    "application/json; charset=utf-8")
    return rows


def _upload_folder(store, example_id: str, folder: Path) -> int:
    count = 0
    for path in sorted(Path(folder).rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(folder).as_posix()
        store.put_file(media_key(example_id, rel), path)
        count += 1
    return count


def _write_entry(store, public_meta: dict, events: list[dict], example_id: str, token: str) -> dict:
    media_base = PUBLIC_MEDIA_BASE.format(id=example_id)
    payload_meta = dict(public_meta)
    payload_meta.update({"id": example_id, "token": token, "media_base": media_base})
    payload_meta = json.loads(scrub_text(json.dumps(payload_meta, ensure_ascii=False)))
    payload = {"meta": payload_meta, "events": events}
    store.put_bytes(run_token_key(token), json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")
    row = build_row(payload_meta, example_id, token)
    store.put_bytes(run_row_key(example_id), json.dumps(row, ensure_ascii=False, indent=2).encode("utf-8"),
                    "application/json; charset=utf-8")
    return row


def _choose_example_id(rows: list[dict], meta: dict) -> str:
    if meta.get("example_id"):
        return str(meta["example_id"])
    for row in rows:
        if row.get("studio_run_id") and row.get("studio_run_id") == meta.get("id"):
            return str(row["id"])
    numbers = []
    for row in rows:
        m = re.match(r"run-(\d+)-", str(row.get("id") or ""))
        if m:
            numbers.append(int(m.group(1)))
    number = (max(numbers) + 1) if numbers else 1
    return f"run-{number:02d}-{slugify(meta.get('title') or '', 'cut')}"


def publish_run(work: Path, meta: dict, *, store=None, staging_root: Path | None = None) -> dict:
    """Upload a finished studio run to the gallery bucket. Returns a status dict."""
    store = store if store is not None else GalleryStore()
    if not store.configured():
        raise StoreError("Gallery storage is not configured (set STUDIO_S3_ENDPOINT and credentials).")
    rows = _load_rows(store)
    example_id = _choose_example_id(rows, meta)
    token = None
    for row in rows:
        if row.get("id") == example_id and row.get("token"):
            token = str(row["token"])
            break
    token = token or meta.get("view_token") or secrets.token_urlsafe(18)

    temp_dir = None
    if staging_root is None:
        temp_dir = Path(tempfile.mkdtemp(prefix="kp-publish-"))
        dest = temp_dir / example_id
    else:
        staging_root = Path(staging_root)
        dest = staging_root / example_id
        if dest.exists():
            shutil.rmtree(dest)
    try:
        staged = stage_run(work, meta, dest, example_id=example_id, token=token)
        uploaded = _upload_folder(store, example_id, staged["folder"])
        _write_entry(store, staged["public_meta"], staged["events"], example_id, token)
        all_rows = rebuild_index(store)
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)

    return {
        "example_id": example_id, "token": token, "view_url": f"/v/{token}", "gallery_url": "/runs",
        "event_count": staged["event_count"], "files_uploaded": uploaded, "runs_in_gallery": len(all_rows),
        "storage": "s3", "published_at": staged["public_meta"]["published_at"],
        "message": "Published to the gallery on the NUC storage.",
    }


def publish_example_folder(folder: Path, store, *, token: str | None = None, rebuild: bool = True) -> dict:
    """Upload an existing examples/run-* folder (backfill and tests)."""
    if not store.configured():
        raise StoreError("Gallery storage is not configured.")
    folder = Path(folder)
    example_id = folder.name
    public_meta = _read_json(folder / "meta.json") or {}
    real_events = load_studio_events(folder)
    if real_events:
        events = real_events
        base_meta = {}
    else:
        data = synthesize_events(folder)
        events = data.get("events") or []
        base_meta = data.get("meta") or {}
    merged = dict(base_meta)
    for key in ("title", "prompt", "status", "outcome", "duration_s", "cost_usd", "created_at",
                "ended_at", "media_url", "review_pass", "warnings", "options", "version",
                "parent_id", "root_id", "published_at"):
        if key in public_meta and public_meta[key] is not None:
            merged[key] = public_meta[key]
    rows = _load_rows(store)
    existing_row = next((r for r in rows if r.get("id") == example_id), None)
    token = token or (existing_row or {}).get("token") or public_meta.get("view_token") or secrets.token_urlsafe(18)
    merged["id"] = example_id
    merged.setdefault("published_at", public_meta.get("published_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    public_meta_full = build_public_meta(merged, example_id, token)
    public_meta_full.update({k: merged[k] for k in ("title", "prompt", "outcome", "duration_s", "cost_usd",
                                                    "created_at", "ended_at", "media_url", "review_pass",
                                                    "warnings", "options", "version", "parent_id", "root_id",
                                                    "published_at") if merged.get(k) is not None})
    public_meta_full["view_token"] = token
    public_meta_full["studio_run_id"] = public_meta.get("studio_run_id")
    _upload_folder(store, example_id, folder)
    _write_entry(store, public_meta_full, events, example_id, token)
    all_rows = rebuild_index(store) if rebuild else _load_rows(store)
    return {"example_id": example_id, "token": token, "events": len(events),
            "files_uploaded": sum(1 for p in folder.rglob("*") if p.is_file()), "runs_in_gallery": len(all_rows)}


def backfill(repo_root: Path, store) -> list[dict]:
    """Upload every examples/run-* folder into the gallery bucket, keeping viewer tokens."""
    repo_root = Path(repo_root)
    existing_tokens: dict[str, str] = {}
    index_path = repo_root / "web" / "data" / "runs" / "index.json"
    try:
        for row in json.loads(index_path.read_text(encoding="utf-8")).get("runs", []):
            if row.get("id") and row.get("token"):
                existing_tokens[row["id"]] = row["token"]
    except Exception:
        pass
    results = []
    for folder in sorted((repo_root / "examples").glob("run-*")):
        if not (folder / "plan.json").exists():
            continue
        results.append(publish_example_folder(folder, store, token=existing_tokens.get(folder.name), rebuild=False))
    rebuild_index(store)
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description="Publish KinoProof runs to the S3 gallery")
    ap.add_argument("--backfill", action="store_true", help="upload all examples/run-* folders")
    ap.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]))
    args = ap.parse_args()
    if not args.backfill:
        ap.print_help()
        sys.exit(2)
    store = GalleryStore()
    results = backfill(Path(args.repo_root), store)
    for item in results:
        print(f"backfilled {item['example_id']} files={item['files_uploaded']} events={item['events']}")
    print(f"gallery runs: {results[-1]['runs_in_gallery'] if results else 0}")


if __name__ == "__main__":
    main()
