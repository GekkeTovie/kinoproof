#!/usr/bin/env python3
"""Stub pipeline for KinoProof Studio tests and demonstrations.

It accepts the same command line as skills/kinoproof/scripts/kinoproof.py and
writes the same files (plan.json, result.json, events.jsonl, shots, frames,
final.mp4) without calling any paid API. Media is made with FFmpeg when it is
available, otherwise tiny placeholder bytes are written. The event stream has
the same shape as the real director so the studio UI, SSE and viewer work the
same way.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

TERMINAL_EVENTS = {"run.done", "run.error", "run.stopped"}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Emitter:
    def __init__(self, out: Path):
        self.out = out
        self.seq = 0
        self.path = out / "events.jsonl"

    def emit(self, event_type: str, **data) -> None:
        self.seq += 1
        event = {"v": 1, "seq": self.seq, "ts": now_iso(), "type": event_type, "data": data}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")


def find_ffmpeg() -> str | None:
    for candidate in (os.environ.get("FFMPEG_BIN"), shutil.which("ffmpeg")):
        if candidate and Path(candidate).exists():
            return candidate
    return None


def make_image(out: Path, ffmpeg: str | None, number: int) -> None:
    path = out / "shots" / f"s{number}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    colors = ["0x1f3a4d", "0x4d3a1f", "0x3d4d1f", "0x4d1f3a"]
    if ffmpeg:
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
               f"color=c={colors[(number - 1) % len(colors)]}:s=640x360", "-frames:v", "1", str(path)]
        if subprocess.run(cmd, capture_output=True).returncode == 0 and path.exists():
            return
    path.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64 + b"\xff\xd9")


def make_audio(out: Path, ffmpeg: str | None, number: int) -> None:
    path = out / "shots" / f"s{number}.mp3"
    if ffmpeg:
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
               "anullsrc=r=44100:cl=mono", "-t", "1", "-q:a", "9", str(path)]
        if subprocess.run(cmd, capture_output=True).returncode == 0 and path.exists():
            return
    path.write_bytes(b"ID3" + b"0" * 64)


def make_video(out: Path, ffmpeg: str | None, seconds: float) -> None:
    path = out / "final.mp4"
    if ffmpeg:
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
               f"color=c=0x17161a:s=1280x720:d={seconds:.2f}:r=30",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)]
        if subprocess.run(cmd, capture_output=True).returncode == 0 and path.exists():
            return
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)


def write_plan(prompt: str, shots: int, title: str | None) -> dict:
    names = ["Opening Frame", "The Turn", "Last Light", "Quiet Detail", "The Crossing", "Afterglow"]
    plan_shots = []
    for i in range(1, shots + 1):
        plan_shots.append({
            "id": f"s{i}",
            "narration": f"Stub narration for shot {i}.",
            "image_prompt": f"Stub scene {i} for: {prompt[:120]}. No text, no letters, no watermark.",
            "caption": names[(i - 1) % len(names)],
            "seconds": 2.0,
        })
    return {
        "title": title or "Stub Cut",
        "logline": prompt[:200],
        "style": "stub color study, flat light",
        "shots": plan_shots,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--prompt", default="")
    ap.add_argument("--prompt-file", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default=None)
    ap.add_argument("--plan", default=None)
    ap.add_argument("--shots", type=int, default=3)
    ap.add_argument("--voice", default="nova")
    ap.add_argument("--image-model", default="stub")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-repairs", type=int, default=2)
    ap.add_argument("--max-cost", type=float, default=0.5)
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--clip-shot", default=None)
    ap.add_argument("--force-clip", action="store_true")
    args = ap.parse_args()

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    prompt = args.prompt
    if args.prompt_file and Path(args.prompt_file).exists():
        prompt = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    prompt = prompt or "A stub film."
    (out / "prompt.txt").write_text(prompt, encoding="utf-8")
    events_path = out / "events.jsonl"
    if events_path.exists():
        events_path.unlink()
    em = Emitter(out)
    sleep = float(os.environ.get("STUDIO_FAKE_SLEEP", "0.18"))
    ffmpeg = find_ffmpeg()
    cost = 0.0
    try:
        em.emit("run.start", prompt=prompt, options={
            "shots": args.shots, "voice": args.voice, "seed": args.seed,
            "max_repairs": args.max_repairs, "max_cost": args.max_cost, "title": args.title,
        })
        # Plan
        em.emit("phase.start", phase="plan")
        t0 = time.time()
        if args.plan and Path(args.plan).exists():
            plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        else:
            cost += 0.005
            plan = write_plan(prompt, args.shots, args.title)
        (out / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
        shots = plan["shots"]
        em.emit("plan.ready", title=plan["title"], logline=plan.get("logline", ""), style=plan.get("style", ""),
                shots=[{"id": s["id"], "narration": s.get("narration", ""), "caption": s.get("caption", ""),
                        "seconds": float(s.get("seconds", 2))} for s in shots])
        for i, shot in enumerate(shots):
            em.emit("shot.status", shot=shot["id"], index=i, status="planned", narration=shot.get("narration", ""),
                    caption=shot.get("caption", ""), planned_seconds=float(shot.get("seconds", 2)))
        time.sleep(sleep)
        em.emit("phase.end", phase="plan", seconds=round(time.time() - t0, 2))
        em.emit("cost.update", spent_usd=round(cost, 6), balance_total=90.0, limit_usd=args.max_cost)

        # Generate
        em.emit("phase.start", phase="generate")
        t0 = time.time()
        for i, shot in enumerate(shots):
            sid = shot["id"]
            em.emit("shot.status", shot=sid, status="image-generating", attempt=1)
            time.sleep(sleep)
            make_image(out, ffmpeg, i + 1)
            cost += 0.02
            em.emit("shot.media", shot=sid, kind="image", file=f"shots/s{i + 1}.jpg",
                    bytes=(out / "shots" / f"s{i + 1}.jpg").stat().st_size)
            em.emit("shot.status", shot=sid, status="image-ready")
            em.emit("shot.status", shot=sid, status="audio-generating")
            time.sleep(sleep / 2)
            make_audio(out, ffmpeg, i + 1)
            cost += 0.001
            em.emit("shot.media", shot=sid, kind="audio", file=f"shots/s{i + 1}.mp3")
            em.emit("shot.status", shot=sid, status="audio-ready")
            em.emit("cost.update", spent_usd=round(cost, 6), balance_total=round(90.0 - cost, 6), limit_usd=args.max_cost)
        em.emit("phase.end", phase="generate", seconds=round(time.time() - t0, 2))

        # Edit
        em.emit("phase.start", phase="edit")
        t0 = time.time()
        for shot in shots:
            em.emit("shot.status", shot=shot["id"], status="composing")
        total_seconds = round(sum(float(s.get("seconds", 2)) for s in shots), 2)
        make_video(out, ffmpeg, min(8.0, total_seconds))
        elapsed = round(time.time() - t0, 2)
        for shot in shots:
            em.emit("shot.status", shot=shot["id"], status="composed", render_seconds=float(shot.get("seconds", 2)))
        em.emit("render.file", file="final.mp4", pass_no=1)
        em.emit("phase.end", phase="edit", seconds=elapsed)

        # Look
        em.emit("phase.start", phase="look")
        t0 = time.time()
        em.emit("review.start", round=1)
        at = 0.0
        frames_dir = out / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        for i, shot in enumerate(shots):
            src = out / "shots" / f"s{i + 1}.jpg"
            dst = frames_dir / f"review_{shot['id']}.jpg"
            shutil.copyfile(src, dst)
            em.emit("review.frame", round=1, shot=shot["id"], file=f"frames/review_{shot['id']}.jpg", at_s=round(at + 1.0, 2))
            at += float(shot.get("seconds", 2))
        shutil.copyfile(frames_dir / f"review_{shots[0]['id']}.jpg", frames_dir / "contact-sheet.jpg")
        em.emit("review.contact", round=1, file="frames/contact-sheet.jpg")
        time.sleep(sleep)
        cost += 0.003
        em.emit("review.round", **{"round": 1, "pass": True, "issues": [], "summary": "Stub review: all frames pass."})
        em.emit("phase.end", phase="look", seconds=round(time.time() - t0, 2))

        # Deliver
        em.emit("phase.start", phase="deliver")
        t0 = time.time()
        check = {
            "duration_s": min(8.0, total_seconds), "size_bytes": (out / "final.mp4").stat().st_size,
            "video": {"codec": "h264", "width": 1280, "height": 720, "fps": "30/1", "pix_fmt": "yuv420p"},
            "audio": {"codec": "aac", "sample_rate": "48000", "channels": 1},
            "technical_pass": True,
        }
        em.emit("deliver.file", file="final.mp4", **check)
        em.emit("cost.update", spent_usd=round(cost, 6), balance_total=round(90.0 - cost, 6), limit_usd=args.max_cost)
        em.emit("phase.end", phase="deliver", seconds=round(time.time() - t0, 2))
        result = {
            "prompt": prompt, "title": plan["title"], "generated_at": now_iso(), "plan": plan,
            "models": {"plan": "stub", "image": "stub", "audio": "stub", "vision": "stub"},
            "voice": args.voice, "output": {"file": "final.mp4", **check}, "media_url": None,
            "review_rounds": [{"round": 1, "verdict": {"pass": True, "summary": "Stub review: all frames pass.", "issues": []}}],
            "cost": {"total_credits_spent_usd": round(cost, 6)},
        }
        (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        em.emit("log.line", stage="done", message=f"Stub run finished; final.mp4 {check['duration_s']}s cost=${cost:.6f}")
        em.emit("run.done", status="done", outcome="pass", title=plan["title"], duration_s=check["duration_s"],
                cost_usd=round(cost, 6), media_url=None, review_pass=True, rounds=1, warnings=[],
                video=check["video"], audio=check["audio"])
        return 0
    except Exception as exc:  # noqa: BLE001
        em.emit("run.error", status="failed", error="runtime", message=f"Stub pipeline error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
