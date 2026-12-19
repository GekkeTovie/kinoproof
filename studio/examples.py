"""Replay events for the example runs and build the static gallery for Vercel.

The two folders in examples/ were produced before events.jsonl existed. This
module turns their plan.json, result.json, director.log and media into the same
event stream the live pipeline writes, so the studio can show and replay them.
Public-safe only: no keys, no absolute paths.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

TERMINAL_EVENTS = {"run.done", "run.error", "run.stopped"}
KEY_PATTERN = re.compile(r"sk_[A-Za-z0-9_-]{8,}")
ABS_PATH_PATTERN = re.compile(r"(?:[A-Za-z]:\\[^\s]+|/(?:home|Users|root|tmp)/[^\s]+)")


def scrub_public(value):
    """Remove keys and machine paths from a public value."""
    if isinstance(value, str):
        value = KEY_PATTERN.sub("[redacted]", value)
        return ABS_PATH_PATTERN.sub("[path]", value)
    if isinstance(value, list):
        return [scrub_public(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub_public(v) for k, v in value.items()}
    return value


def load_studio_events(folder: Path) -> list[dict] | None:
    """Read a real events.jsonl from an example run; None when it is absent."""
    path = Path(folder) / "events.jsonl"
    if not path.exists():
        return None
    events = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not events:
        return None
    events.sort(key=lambda e: int(e.get("seq") or 0))
    out = []
    for seq, event in enumerate(events, 1):
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        out.append({"v": 1, "seq": seq, "ts": event.get("ts"), "type": event.get("type"),
                    "data": scrub_public(data)})
    return out


def _iso(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if len(value) == 20 and value.endswith("Z"):
        return value
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _plus(ts: str, seconds: float) -> str:
    base = dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return (base + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_log(folder: Path) -> list[dict]:
    path = folder / "director.log"
    if not path.exists():
        return []
    rows = []
    pattern = re.compile(r"^(\S+) \[([A-Za-z]+)\] (.*)$")
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = pattern.match(line.strip())
        if not m:
            continue
        ts = _iso(m.group(1))
        if not ts:
            continue
        rows.append({"ts": ts, "stage": m.group(2), "message": m.group(3)})
    return rows


def _repair_prompts(log_rows: list[dict]) -> dict[int, list[dict]]:
    """Recover old/new prompts per repair round from the decision log."""
    found: dict[int, list[dict]] = {}
    pending: dict[tuple[int, str], dict] = {}
    for row in log_rows:
        if row["stage"] != "repair":
            continue
        m = re.match(r"round (\d+): regenerate (s\d+) because (.*)$", row["message"])
        if m:
            entry = {"round": int(m.group(1)), "shot": m.group(2), "problem": m.group(3).strip("'\""),
                     "old_prompt": "", "new_prompt": "", "ts": row["ts"]}
            pending[(entry["round"], entry["shot"])] = entry
            found.setdefault(entry["round"], []).append(entry)
            continue
        m = re.match(r"round (\d+): old prompt='(.*)'$", row["message"])
        if m:
            for key, value in pending.items():
                if key[0] == int(m.group(1)) and not value["old_prompt"]:
                    value["old_prompt"] = m.group(2)
                    break
            continue
        m = re.match(r"round (\d+): new prompt='(.*)'$", row["message"])
        if m:
            for key, value in pending.items():
                if key[0] == int(m.group(1)) and value["old_prompt"] and not value["new_prompt"]:
                    value["new_prompt"] = m.group(2)
                    break
    return found


def synthesize_events(folder: Path) -> dict:
    """Return {meta, events} for one example run folder."""
    folder = Path(folder)
    plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
    result_path = folder / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else {}
    log_rows = _parse_log(folder)
    output = result.get("output") or {}
    rounds = result.get("review_rounds") or []
    last_verdict = rounds[-1]["verdict"] if rounds else {"pass": False, "issues": [], "summary": ""}
    start_ts = (log_rows[0]["ts"] if log_rows else _iso(result.get("generated_at"))) or "2026-01-01T00:00:00Z"

    events: list[dict] = []

    def add(ts: str, event_type: str, **data) -> None:
        events.append({"ts": ts, "type": event_type, "data": data})

    add(start_ts, "run.start", prompt=result.get("prompt", ""), options={
        "shots": len(plan.get("shots", [])), "voice": result.get("voice", "nova"), "seed": 42,
        "max_repairs": max(0, len(rounds) - 1), "max_cost": None, "title": plan.get("title"),
    })
    add(start_ts, "phase.start", phase="plan")
    add(_plus(start_ts, 0.2), "plan.ready", title=plan.get("title", "Untitled"),
        logline=plan.get("logline", ""), style=plan.get("style", ""),
        shots=[{"id": s["id"], "narration": s.get("narration", ""), "caption": s.get("caption", ""),
                "seconds": float(s.get("seconds", 5))} for s in plan.get("shots", [])])
    for i, shot in enumerate(plan.get("shots", [])):
        add(_plus(start_ts, 0.3 + i * 0.05), "shot.status", shot=shot["id"], index=i, status="planned",
            narration=shot.get("narration", ""), caption=shot.get("caption", ""),
            planned_seconds=float(shot.get("seconds", 5)))
    add(_plus(start_ts, 0.5), "phase.end", phase="plan", seconds=0.5)

    # Generate: use real log timestamps where the "wrote" line exists.
    generate_start = _plus(start_ts, 0.5)
    add(generate_start, "phase.start", phase="generate")
    media_ts: dict[tuple[str, str], str] = {}
    generate_end = generate_start
    t = generate_start
    for shot in plan.get("shots", []):
        sid = shot["id"]
        wrote_image = next((r["ts"] for r in log_rows if r["stage"] == "generate" and f"{sid}: wrote" in r["message"]), None)
        voice = next((r["ts"] for r in log_rows if r["stage"] == "generate" and f"{sid}: narration" in r["message"]), None)
        image_ts = wrote_image or _plus(t, 2.0)
        audio_ts = _plus(voice, 1.0) if voice else _plus(image_ts, 1.0)
        media_ts[(sid, "image")] = image_ts
        media_ts[(sid, "audio")] = audio_ts
        t = max(t, audio_ts)
    generate_end = max(t, generate_start)
    for shot in plan.get("shots", []):
        sid = shot["id"]
        image_ts = media_ts[(sid, "image")]
        audio_ts = media_ts[(sid, "audio")]
        add(generate_start, "shot.status", shot=sid, status="image-generating", attempt=1)
        add(image_ts, "shot.media", shot=sid, kind="image", file=f"shots/{sid}.jpg")
        add(image_ts, "shot.status", shot=sid, status="image-ready")
        add(audio_ts, "shot.status", shot=sid, status="audio-generating")
        add(audio_ts, "shot.media", shot=sid, kind="audio", file=f"shots/{sid}.mp3")
        add(audio_ts, "shot.status", shot=sid, status="audio-ready")
    add(generate_end, "phase.end", phase="generate", seconds=0)
    cost_before = ((result.get("cost") or {}).get("balance_before") or {}).get("accountBalance", {}).get("total")
    add(generate_end, "cost.update", spent_usd=0.0 if cost_before is not None else None,
        balance_total=cost_before, limit_usd=None)

    # Edit, look and repair per round.
    repairs = _repair_prompts(log_rows)
    cursor = _plus(generate_end, 0.2)
    for index, entry in enumerate(rounds):
        round_no = int(entry.get("round", index + 1))
        verdict = entry.get("verdict") or {}
        add(cursor, "phase.start", phase="edit")
        for shot in plan.get("shots", []):
            add(cursor, "shot.status", shot=shot["id"], status="composing")
        render_log = next((r["ts"] for r in log_rows if r["ts"] >= cursor and r["stage"] == "compose"), None)
        render_ts = _plus(render_log, 1.5) if render_log else _plus(cursor, 1.0)
        for shot in plan.get("shots", []):
            add(render_ts, "shot.status", shot=shot["id"], status="composed",
                render_seconds=float(shot.get("render_seconds", shot.get("seconds", 5))))
        add(render_ts, "render.file", file="final.mp4", pass_no=round_no)
        add(render_ts, "phase.end", phase="edit", seconds=1.5)

        look_start = _plus(render_ts, 0.1)
        add(look_start, "phase.start", phase="look")
        add(_plus(look_start, 0.1), "review.start", round=round_no)
        at = 0.0
        for shot in plan.get("shots", []):
            dur = float(shot.get("render_seconds", shot.get("seconds", 5)))
            add(_plus(look_start, 0.1), "review.frame", round=round_no, shot=shot["id"],
                file=f"frames/review_{shot['id']}.jpg", at_s=round(at + dur / 2.0, 2))
            at += dur
        add(_plus(look_start, 0.2), "review.contact", round=round_no, file="frames/contact-sheet.jpg")
        verdict_ts = _plus(look_start, 3.0)
        add(verdict_ts, "review.round", **{"round": round_no, "pass": bool(verdict.get("pass")),
                                           "issues": verdict.get("issues", []), "summary": verdict.get("summary", "")})
        add(verdict_ts, "phase.end", phase="look", seconds=3.1)
        cursor = verdict_ts

        if not verdict.get("pass") and index < len(rounds) - 1:
            repair_start = _plus(cursor, 0.1)
            add(repair_start, "phase.start", phase="repair")
            flagged = sorted({i.get("shot") for i in verdict.get("issues", []) if i.get("shot")})
            add(repair_start, "repair.start", round=round_no, flagged=flagged)
            changed = []
            prompts = repairs.get(round_no, [])
            for prompt_change in prompts:
                add(_plus(repair_start, 0.05), "repair.prompt", round=round_no, shot=prompt_change["shot"],
                    kind="image", old_prompt=prompt_change["old_prompt"], new_prompt=prompt_change["new_prompt"],
                    problem=prompt_change["problem"])
                changed.append(f"{prompt_change['shot']}:image")
                add(_plus(repair_start, 0.2), "shot.status", shot=prompt_change["shot"], status="repairing")
            regen_ts = next((r["ts"] for r in log_rows if r["ts"] >= repair_start and r["stage"] == "generate"), None) or _plus(repair_start, 2.0)
            for prompt_change in prompts:
                add(_plus(regen_ts, 2.0), "shot.media", shot=prompt_change["shot"], kind="image",
                    file=f"shots/{prompt_change['shot']}.jpg", repaired=True)
                add(_plus(regen_ts, 2.1), "shot.status", shot=prompt_change["shot"], status="repaired")
            if not prompts:
                for issue in verdict.get("issues", []):
                    sid = issue.get("shot")
                    if sid:
                        add(repair_start, "repair.prompt", round=round_no, shot=sid, kind="image",
                            old_prompt="", new_prompt=issue.get("fix_prompt", ""), problem=issue.get("problem", ""))
                        changed.append(f"{sid}:image")
            add(_plus(regen_ts, 2.2), "repair.done", round=round_no, changed=changed)
            add(_plus(regen_ts, 2.3), "phase.end", phase="repair", seconds=2.3)
            cursor = _plus(regen_ts, 2.4)

    # Deliver.
    deliver_start = _plus(cursor, 0.2)
    add(deliver_start, "phase.start", phase="deliver")
    add(deliver_start, "deliver.file", file="final.mp4", duration_s=output.get("duration_s"),
        size_bytes=output.get("size_bytes"), video=output.get("video"), audio=output.get("audio"),
        technical_pass=output.get("technical_pass"))
    if result.get("media_url"):
        add(_plus(deliver_start, 0.2), "deliver.media", media_url=result.get("media_url"))
    cost_usd = ((result.get("cost") or {}).get("total_credits_spent_usd"))
    cost_after = ((result.get("cost") or {}).get("balance_after") or {}).get("accountBalance", {}).get("total")
    add(_plus(deliver_start, 0.3), "cost.update", spent_usd=cost_usd, balance_total=cost_after, limit_usd=None)
    add(_plus(deliver_start, 0.4), "phase.end", phase="deliver", seconds=0.4)
    review_pass = bool(last_verdict.get("pass"))
    warnings = [i.get("problem", "") for i in last_verdict.get("issues", [])]
    add(_plus(deliver_start, 0.5), "run.done", status="done", outcome="pass" if review_pass else "warn",
        title=plan.get("title", "Untitled"), duration_s=output.get("duration_s"), cost_usd=cost_usd,
        media_url=result.get("media_url"), review_pass=review_pass, rounds=len(rounds),
        warnings=warnings, video=output.get("video"), audio=output.get("audio"))

    for row in log_rows:
        events.append({"ts": row["ts"], "type": "log.line",
                       "data": {"stage": row["stage"], "message": row["message"]}})

    # Stable chronological order; structured events before log lines at the same second.
    # The terminal event stays last so viewers stop streaming at the right place.
    events.sort(key=lambda e: (1 if e["type"] in TERMINAL_EVENTS else 0, e["ts"],
                               0 if e["type"] != "log.line" else 1))
    out = []
    for seq, e in enumerate(events, 1):
        out.append({"v": 1, "seq": seq, "ts": e["ts"], "type": e["type"], "data": e["data"]})

    meta = {
        "id": folder.name, "example": True, "title": plan.get("title", "Untitled"),
        "prompt": result.get("prompt", ""), "status": "done",
        "outcome": "pass" if review_pass else "warn",
        "duration_s": output.get("duration_s"), "cost_usd": cost_usd,
        "created_at": _iso(result.get("generated_at")) or start_ts, "ended_at": _plus(deliver_start, 0.6),
        "media_url": result.get("media_url"), "review_pass": review_pass, "warnings": warnings,
        "options": {"shots": len(plan.get("shots", [])), "voice": result.get("voice", "nova")},
    }
    return {"meta": meta, "events": out}


def build_static_runs(repo_root: Path, out_dir: Path, media_base_template: str) -> list[dict]:
    """Write web/data/runs/index.json and <token>.json for each example run."""
    import secrets

    repo_root = Path(repo_root)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    existing_tokens: dict[str, str] = {}
    index_path = out_dir / "index.json"
    if index_path.exists():
        try:
            for row in json.loads(index_path.read_text(encoding="utf-8")).get("runs", []):
                if row.get("id") and row.get("token"):
                    existing_tokens[row["id"]] = row["token"]
        except Exception:
            pass
    rows = []
    for folder in sorted((repo_root / "examples").glob("run-*")):
        if not (folder / "plan.json").exists():
            continue
        public_meta = {}
        try:
            loaded = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                public_meta = loaded
        except Exception:
            pass
        real_events = load_studio_events(folder)
        if real_events:
            data = {"meta": {}, "events": real_events}
        else:
            data = synthesize_events(folder)
        meta = dict(data["meta"])
        for key in ("title", "prompt", "status", "outcome", "duration_s", "cost_usd", "created_at",
                    "ended_at", "media_url", "review_pass", "warnings", "options", "version",
                    "parent_id", "root_id", "published_at"):
            if key in public_meta and public_meta[key] is not None:
                meta[key] = public_meta[key]
        meta["id"] = folder.name
        meta["example"] = True
        token = existing_tokens.get(meta["id"]) or public_meta.get("view_token") or secrets.token_urlsafe(18)
        meta["token"] = token
        meta["media_base"] = media_base_template.format(id=meta["id"])
        meta = scrub_public(meta)
        payload = scrub_public({"meta": meta, "events": data["events"]})
        (out_dir / f"{token}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        rows.append({
            "id": meta["id"], "token": token, "title": meta.get("title"), "prompt": meta.get("prompt"),
            "status": meta.get("status", "done"), "outcome": meta.get("outcome"),
            "duration_s": meta.get("duration_s"), "cost_usd": meta.get("cost_usd"),
            "created_at": meta.get("created_at"), "review_pass": meta.get("review_pass"),
            "warnings": meta.get("warnings") or [], "media_base": meta["media_base"],
            "version": meta.get("version") or 1,
            "thumb": meta["media_base"] + "shots/s1.jpg", "view_url": f"/v/{token}",
        })
    rows.sort(key=lambda r: (r.get("created_at") or "", r.get("id") or ""), reverse=True)
    index_path.write_text(json.dumps({"runs": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    return rows
