#!/usr/bin/env python3
"""KinoProof: proof-gated video director.

plan -> generate with Pollinations -> edit in code (FFmpeg) -> look with a
vision model -> repair -> deliver a checked MP4 with its real cost.

Dependencies: Python 3.10+ standard library and FFmpeg/ffprobe only.
The Pollinations key is read from POLLINATIONS_API_KEY only. It is never
written to disk, logs or output.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

BASE = "https://gen.pollinations.ai"
MEDIA = "https://media.pollinations.ai"
DEFAULT_PLAN_MODEL = "openai/gpt-6-luna"
DEFAULT_IMAGE_MODEL = "microsoft/mai-image-2.7"
DEFAULT_AUDIO_MODEL = "openai/tts-1"
DEFAULT_VISION_MODEL = "openai/gpt-5.4-mini"
CLIP_MODEL = "alibaba/wan-2.2-fast"

WIDTH, HEIGHT, FPS = 1280, 720, 30
IMG_W, IMG_H = 1344, 768  # mai-image-2.7 needs at least 768 px per side

# Conservative per-call estimates (USD) used to reserve budget before a call.
RESERVE_USD = {"plan": 0.02, "image": 0.04, "audio": 0.01, "vision": 0.015, "clip": 0.06}


class BudgetExceeded(RuntimeError):
    """Raised when the next paid call would pass the run cost limit."""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_font() -> str:
    for cand in (
        "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ):
        if os.path.exists(cand):
            return cand
    raise RuntimeError("No bold TrueType font found; set KINOPROOF_FONT to a .ttf path")


class Director:
    def __init__(self, out: Path, key: str, max_cost: float | None = None):
        self.out = out.resolve()
        self.key = key
        self.max_cost = float(max_cost) if max_cost is not None else None
        self.log_path = self.out / "director.log"
        self.events_path = self.out / "events.jsonl"
        self.seq = 0
        self.current_phase: str | None = None
        self.start_total: float | None = None
        self.last_spent: float = 0.0
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "shots").mkdir(exist_ok=True)
        (self.out / "frames").mkdir(exist_ok=True)
        (self.out / "render").mkdir(exist_ok=True)
        self.ffmpeg = shutil.which("ffmpeg") or os.environ.get("FFMPEG_BIN", "ffmpeg")
        self.ffprobe = shutil.which("ffprobe") or os.environ.get("FFPROBE_BIN", "ffprobe")
        font_src = os.environ.get("KINOPROOF_FONT") or find_font()
        shutil.copyfile(font_src, self.out / "render" / "font.ttf")

    # ---------- logging and events ----------
    def redact(self, text: str) -> str:
        if self.key:
            text = text.replace(self.key, "[redacted]")
        for raw in (str(self.out), self.out.as_posix()):
            text = text.replace(raw, ".")
        return re.sub(r"sk_[A-Za-z0-9_-]{8,}", "[redacted]", text)

    def _clean(self, value):
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self._clean(v) for v in value]
        if isinstance(value, dict):
            return {k: self._clean(v) for k, v in value.items()}
        return value

    def emit(self, event_type: str, **data) -> None:
        """Append one public-safe event to events.jsonl (no key, no absolute paths)."""
        self.seq += 1
        event = {"v": 1, "seq": self.seq, "ts": now(), "type": event_type,
                 "data": self._clean(data)}
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")

    def rel(self, path: Path) -> str:
        """Path relative to the run folder, with forward slashes."""
        try:
            return Path(path).resolve().relative_to(self.out).as_posix()
        except ValueError:
            return Path(path).name

    @contextmanager
    def phase(self, name: str):
        started = time.monotonic()
        previous = self.current_phase
        self.current_phase = name
        self.emit("phase.start", phase=name)
        try:
            yield
        finally:
            self.emit("phase.end", phase=name, seconds=round(time.monotonic() - started, 2))
            self.current_phase = previous

    def log(self, stage: str, msg: str) -> None:
        msg = self.redact(msg)
        line = f"{now()} [{stage}] {msg}"
        print(line, flush=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        self.emit("log.line", stage=stage, message=msg)

    # ---------- http ----------
    def request(self, url: str, data=None, headers=None, timeout=180):
        h = {"Authorization": "Bearer " + self.key}
        if headers:
            h.update(headers)
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def api_json(self, path: str, data=None):
        status, _, body = self.request(BASE + path, data=data)
        if status >= 400:
            raise RuntimeError(f"API {path} -> HTTP {status}: {body[:300]!r}")
        return json.loads(body)

    def balance(self) -> dict:
        try:
            status, _, body = self.request(BASE + "/account/balance")
            if status == 200:
                return json.loads(body)
        except Exception as e:  # pragma: no cover
            self.log("cost", f"balance check failed: {e}")
        return {}

    def _total(self, bal: dict) -> float | None:
        total = (bal.get("accountBalance") or {}).get("total", bal.get("balance"))
        return float(total) if isinstance(total, (int, float)) else None

    def refresh_cost(self, stage: str = "cost") -> float | None:
        """Read the balance, emit cost.update and stop the run when the limit is passed."""
        bal = self.balance()
        total = self._total(bal)
        spent = None
        if total is not None and self.start_total is not None:
            spent = round(self.start_total - total, 6)
            self.last_spent = max(self.last_spent, spent)
        self.emit("cost.update", spent_usd=spent, balance_total=total, limit_usd=self.max_cost)
        if self.max_cost is not None and spent is not None and spent > self.max_cost:
            raise BudgetExceeded(f"cost limit reached: spent ${spent:.4f} of ${self.max_cost:.2f}")
        return spent

    def reserve_budget(self, kind: str) -> None:
        """Stop before a paid call when the estimated charge would pass the limit."""
        if self.max_cost is None:
            return
        reserve = RESERVE_USD.get(kind, 0.02)
        if self.last_spent + reserve > self.max_cost + 1e-9:
            raise BudgetExceeded(
                f"cost limit reached: ${self.last_spent:.4f} spent, next {kind} needs about ${reserve:.2f}, "
                f"limit ${self.max_cost:.2f}"
            )

    # ---------- ffmpeg helpers ----------
    def run_cmd(self, args: list[str], stage: str, cwd: Path | None = None) -> None:
        with (self.out / "render" / "log.txt").open("a", encoding="utf-8") as f:
            f.write(" ".join(args) + "\n")
        proc = subprocess.run(args, capture_output=True, text=True, cwd=str(cwd) if cwd else None,
                              encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            self.log(stage, f"command failed ({proc.returncode}): {' '.join(args)[:200]}")
            raise RuntimeError(proc.stderr[-1500:])

    def probe(self, path: Path) -> dict:
        proc = subprocess.run(
            [self.ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-800:])
        return json.loads(proc.stdout)

    # ---------- 1. plan ----------
    def make_plan(self, prompt: str, n_shots: int, title_hint: str | None) -> dict:
        self.log("plan", f"requesting a {n_shots}-shot cut plan from {DEFAULT_PLAN_MODEL}")
        system = (
            "You are KinoProof, a film director who plans short videos as code. "
            "Return ONLY valid JSON, no markdown fences. Schema: "
            '{"title": string (max 5 words), "logline": string, "style": string '
            '(shared visual style, 12-20 words, photographic, no text or letters in image), '
            '"shots": [{"id": "s1", "narration": string (one spoken sentence, max 22 words), '
            '"image_prompt": string (concrete visual scene, includes shared style, states no text, no letters, no watermark), '
            '"caption": string (max 6 words, title case keywords), "seconds": number (4-8)}]}. '
            f"Use exactly {n_shots} shots. Each narration line is spoken over its own shot."
        )
        user = f"Prompt: {prompt}\n" + (f"Preferred title: {title_hint}\n" if title_hint else "")
        res = self.api_json("/v1/chat/completions", {
            "model": DEFAULT_PLAN_MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.4,
        })
        plan = normalize_plan(parse_json_block(res["choices"][0]["message"]["content"]), prompt, title_hint)
        self.log("plan", f"title={plan['title']!r} shots={[s['id'] for s in plan['shots']]}")
        for s in plan["shots"]:
            self.log("plan", f"{s['id']}: {s['seconds']}s caption={s['caption']!r} narration={s['narration']!r}")
        return plan

    # ---------- 2. generate ----------
    def generate_image(self, shot: dict, model: str, seed: int, attempt: int = 1) -> Path:
        prompt = shot["image_prompt"]
        q = urllib.parse.urlencode({"model": model, "width": IMG_W, "height": IMG_H, "seed": seed})
        url = f"{BASE}/image/{urllib.parse.quote(prompt, safe='')}?{q}"
        self.log("generate", f"{shot['id']}: image ({model}, seed {seed}, attempt {attempt})")
        status, headers, body = self.request(url, timeout=240)
        if status != 200 or not body:
            raise RuntimeError(f"image {shot['id']} -> HTTP {status}: {body[:300]!r}")
        ctype = (headers.get("content-type") or headers.get("Content-Type") or "").lower()
        ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
        path = self.out / "shots" / f"{shot['id']}.{ext}"
        path.write_bytes(body)
        self.log("generate", f"{shot['id']}: wrote {path.name} ({len(body)//1024} KB, {ctype.split(';')[0]})")
        return path

    def generate_voice(self, shot: dict, voice: str) -> Path:
        self.log("generate", f"{shot['id']}: narration ({DEFAULT_AUDIO_MODEL}, voice {voice})")
        status, _, body = self.request(BASE + "/v1/audio/speech", {
            "model": DEFAULT_AUDIO_MODEL, "input": shot["narration"], "voice": voice, "response_format": "mp3",
        })
        if status != 200 or not body:
            raise RuntimeError(f"audio {shot['id']} -> HTTP {status}: {body[:300]!r}")
        path = self.out / "shots" / f"{shot['id']}.mp3"
        path.write_bytes(body)
        dur = float(self.probe(path)["format"]["duration"])
        self.log("generate", f"{shot['id']}: narration {dur:.2f}s ({len(body)//1024} KB)")
        return path

    def generate_clip(self, shot: dict) -> Path:
        """Optional paid path: one generated video clip for a shot (paid credit only)."""
        q = urllib.parse.urlencode({"model": CLIP_MODEL, "duration": 5, "aspect_ratio": "16:9"})
        url = f"{BASE}/video/{urllib.parse.quote(shot['image_prompt'], safe='')}?{q}"
        self.log("generate", f"{shot['id']}: paid video clip ({CLIP_MODEL})")
        status, _, body = self.request(url, timeout=600)
        if status != 200 or not body:
            raise RuntimeError(f"clip {shot['id']} -> HTTP {status}: {body[:300]!r}")
        path = self.out / "shots" / f"{shot['id']}-clip.mp4"
        path.write_bytes(body)
        self.log("generate", f"{shot['id']}: clip wrote {path.name} ({len(body)//1024} KB)")
        return path

    # ---------- 3. edit in code ----------
    def write_textfile(self, name: str, text: str) -> None:
        (self.out / "render" / name).write_text(text, encoding="utf-8")

    def render_shot(self, shot: dict, media_path: Path, voice: Path, title: str | None, index: int) -> Path:
        """Composite one shot: Ken Burns (or paid clip), caption band, title, fades, loudness."""
        voice_dur = float(self.probe(voice)["format"]["duration"])
        is_clip = media_path.suffix.lower() == ".mp4"
        min_dur = max(float(shot["seconds"]), voice_dur + 0.6, 3.0)
        if is_clip:
            min_dur = max(min_dur, 5.0)
        duration = round(min_dur, 2)
        shot["render_seconds"] = duration
        frames = int(round(duration * FPS))

        cap_file = f"cap-{shot['id']}.txt"
        self.write_textfile(cap_file, shot["caption"].upper())
        title_filter = ""
        if title:
            self.write_textfile("title.txt", title.upper())
            title_filter = (
                ",drawtext=fontfile=font.ttf:textfile=title.txt:fontsize=64:fontcolor=white:"
                "borderw=3:bordercolor=black@0.85:x=(w-text_w)/2:y=46"
            )
        cap_filter = (
            f",drawtext=fontfile=font.ttf:textfile={cap_file}:fontsize=38:fontcolor=white:"
            "box=1:boxcolor=black@0.72:boxborderw=18:x=(w-text_w)/2:y=h-96"
        )
        if is_clip:
            source = (
                f"[0:v]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={WIDTH}:{HEIGHT},fps={FPS},setsar=1,trim=duration={duration},setpts=PTS-STARTPTS"
                f"{title_filter}{cap_filter},"
                f"fade=t=in:st=0:d=0.45,fade=t=out:st={max(0.0, duration - 0.45):.2f}:d=0.45,format=yuv420p[v]"
            )
            kind = "generated-clip"
            src_arg = str(media_path)
        else:
            zoom_in = index % 2 == 0
            zoom = "min(zoom+0.00045,1.09)" if zoom_in else "if(lte(zoom,1.0),1.09,max(1.001,zoom-0.00045))"
            source = (
                f"[0:v]scale={IMG_W}:{IMG_H}:force_original_aspect_ratio=increase,crop={IMG_W}:{IMG_H},"
                f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS},"
                f"setsar=1{title_filter}{cap_filter},"
                f"fade=t=in:st=0:d=0.45,fade=t=out:st={max(0.0, duration - 0.45):.2f}:d=0.45,format=yuv420p[v]"
            )
            kind = "ken-burns-in" if zoom_in else "ken-burns-out"
            src_arg = str(media_path)
        fc = (
            source + ";" +
            f"[1:a]aresample=48000,adelay=350|350,apad=whole_dur={duration},atrim=0:{duration},"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[a]"
        )
        out_name = f"{shot['id']}.mp4"
        args = [
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", src_arg, "-i", str(voice),
            "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-r", str(FPS),
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-t", f"{duration}", "-movflags", "+faststart", out_name,
        ]
        self.log("compose", f"{shot['id']}: {kind}, caption band + title overlay (drawtext), fade, loudnorm, {duration}s")
        self.run_cmd(args, "compose", cwd=self.out / "render")
        return self.out / "render" / out_name

    def assemble(self, plan: dict, media: dict[str, Path], voices: dict[str, Path]) -> Path:
        clips = []
        for i, shot in enumerate(plan["shots"]):
            title = plan["title"] if i == 0 else None
            clips.append(self.render_shot(shot, media[shot["id"]], voices[shot["id"]], title, i))
        listing = self.out / "render" / "concat.txt"
        listing.write_text("".join(f"file '{c.name}'\n" for c in clips), encoding="utf-8")
        self.log("compose", f"concat {len(clips)} shots (concat demuxer, stream copy) -> final.mp4")
        self.run_cmd([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", "concat.txt",
            "-c", "copy", "-movflags", "+faststart", str(self.out / "final.mp4"),
        ], "compose", cwd=self.out / "render")
        return self.out / "final.mp4"

    # ---------- 4. look (vision review) ----------
    def extract_review_frames(self, final: Path, plan: dict) -> list[Path]:
        t = 0.0
        paths = []
        for shot in plan["shots"]:
            dur = float(shot.get("render_seconds", shot["seconds"]))
            mid = t + dur / 2.0
            frame_path = self.out / "frames" / f"review_{shot['id']}.jpg"
            self.run_cmd([
                self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{mid:.2f}", "-i", str(final), "-frames:v", "1", "-q:v", "3", str(frame_path),
            ], "review")
            paths.append(frame_path)
            t += dur
        return paths

    def make_contact_sheet(self, frames: list[Path]) -> Path:
        """Tile the review frames into one 16:9 contact sheet with FFmpeg (no Pillow)."""
        cell = "640x360"
        inputs: list[str] = []
        for f in frames:
            inputs += ["-i", str(f)]
        missing = (4 - len(frames) % 4) % 4
        for _ in range(missing):
            inputs += ["-f", "lavfi", "-i", f"color=c=0x101014:s={cell}:d=1"]
        n = len(frames) + missing
        cols = 2 if n > 1 else 1
        rows = (n + cols - 1) // cols
        scaled = "".join(f"[{i}:v]scale={cell},setsar=1[s{i}];" for i in range(n))
        parts = [f"[s{i}]" for i in range(n)]
        if rows == 1:
            layout = "|".join(f"{(i % cols) * 640}_0" for i in range(n))
        else:
            layout = "|".join(f"{(i % cols) * 640}_{(i // cols) * 360}" for i in range(n))
        fc = scaled + "".join(parts) + f"xstack=inputs={n}:layout={layout}:fill=0x101014[out]"
        out = self.out / "frames" / "contact-sheet.jpg"
        self.run_cmd([
            self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *inputs,
            "-filter_complex", fc, "-map", "[out]", "-frames:v", "1", "-q:v", "3", str(out),
        ], "review")
        return out

    def review(self, prompt: str, plan: dict, frames: list[Path], round_no: int) -> dict:
        self.make_contact_sheet(frames)
        shot_desc = [
            f"{s['id']}: narration={s['narration']!r}; image_prompt={s['image_prompt']!r}; caption={s['caption']!r}"
            for s in plan["shots"]
        ]
        system = (
            "You are a strict film reviewer. You look at rendered frames of a video and return ONLY JSON, no markdown fences. "
            'Schema: {"pass": boolean, "issues": [{"shot": "s1", "kind": "subject|text-artifact|blank|framing|caption|continuity", '
            '"problem": string, "fix_prompt": string (revised image prompt for that shot, or empty if no new image is needed)}], '
            '"summary": string}. '
            "The title at the top of the first frame and the caption band at the bottom are drawn by the video editor on purpose; "
            "they are REQUIRED and must never be reported as issues. Only flag text that is inside the generated artwork itself "
            "(signs, garbled letters, logos or watermarks in the picture). "
            "Fail the video if any frame: (1) misses or contradicts the shot's narration/subject, (2) has garbled letters, "
            "signage or watermarks inside the artwork, (3) is blank, black, blurry or badly cropped, "
            "(4) has its caption band covering the main subject or unreadable, (5) breaks style continuity with the other shots. "
            "Be concrete. If a shot is fine, do not invent issues. Use an empty issues list when the video passes."
        )
        content: list[dict] = [{
            "type": "text",
            "text": (
                f"User's video prompt: {prompt}\nVideo title: {plan['title']}\nShared style: {plan['style']}\n"
                "Shots, in the order of the attached frames:\n" + "\n".join(shot_desc) +
                "\nReview these frames now and return the JSON verdict."
            ),
        }]
        for f in frames:
            content.append({
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(f.read_bytes()).decode("ascii")},
            })
        res = self.api_json("/v1/chat/completions", {
            "model": DEFAULT_VISION_MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "temperature": 0.1,
        })
        verdict = parse_json_block(res["choices"][0]["message"]["content"])
        verdict.setdefault("pass", False)
        verdict.setdefault("issues", [])
        verdict.setdefault("summary", "")
        (self.out / f"review-round-{round_no}.json").write_text(json.dumps(verdict, indent=2), encoding="utf-8")
        self.log("review", f"round {round_no}: pass={verdict['pass']} issues={len(verdict['issues'])} summary={verdict['summary']!r}")
        for issue in verdict["issues"]:
            self.log("review", f"round {round_no}: issue shot={issue.get('shot')} kind={issue.get('kind')} problem={issue.get('problem')!r}")
        return verdict

    # ---------- 5. repair ----------
    def repair(self, plan: dict, verdict: dict, media: dict[str, Path], round_no: int, seed: int) -> list[str]:
        changed = []
        issues = verdict.get("issues", [])
        flagged = sorted({i.get("shot") for i in issues if i.get("shot")})
        self.emit("repair.start", round=round_no, flagged=flagged)
        caption_fixed = False
        if any(i.get("kind") in ("caption", "framing") for i in issues):
            for shot in plan["shots"]:
                words = shot["caption"].split()
                if len(words) > 6:
                    old_caption = shot["caption"]
                    shot["caption"] = " ".join(words[:6])
                    self.log("repair", f"round {round_no}: shortened caption of {shot['id']} to {shot['caption']!r}")
                    self.emit("repair.prompt", round=round_no, shot=shot["id"], kind="caption",
                              old_prompt=old_caption, new_prompt=shot["caption"],
                              problem="caption too long")
                    self.emit("shot.status", shot=shot["id"], status="repaired", caption=shot["caption"])
                    changed.append(f"{shot['id']}:caption")
                    caption_fixed = True
        # A reviewer can label a subject problem as a caption issue. If no caption changed,
        # treat every issue as an image problem so a real flaw still gets a new shot.
        image_kinds = ("subject", "text-artifact", "blank", "framing", "continuity")
        for issue in issues:
            if issue.get("kind") not in image_kinds and (issue.get("kind") != "caption" or caption_fixed):
                continue
            sid = issue.get("shot")
            shot = next((s for s in plan["shots"] if s["id"] == sid), None)
            if not shot:
                continue
            old = shot["image_prompt"]
            fix = (issue.get("fix_prompt") or "").strip() or old
            if "no text" not in fix.lower():
                fix += ", no text, no letters, no watermark"
            self.log("repair", f"round {round_no}: regenerate {sid} because {issue.get('problem')!r}")
            self.log("repair", f"round {round_no}: old prompt={old!r}")
            self.log("repair", f"round {round_no}: new prompt={fix!r}")
            self.emit("repair.prompt", round=round_no, shot=sid, kind="image",
                      old_prompt=old, new_prompt=fix, problem=issue.get("problem", ""))
            try:
                self.reserve_budget("image")
                self.emit("shot.status", shot=sid, status="repairing")
                new_path = self.generate_image({**shot, "image_prompt": fix}, DEFAULT_IMAGE_MODEL, seed + round_no * 97, attempt=round_no + 1)
                shot["image_prompt"] = fix
                shot["repair_note"] = issue.get("problem", "")
                media[sid] = new_path
                changed.append(f"{sid}:image")
                self.emit("shot.media", shot=sid, kind="image", file=self.rel(new_path), bytes=new_path.stat().st_size, repaired=True)
                self.emit("shot.status", shot=sid, status="repaired")
                self.refresh_cost("repair")
            except BudgetExceeded:
                raise
            except Exception as e:
                self.log("repair", f"round {round_no}: regeneration of {sid} failed: {e}")
        self.emit("repair.done", round=round_no, changed=changed)
        return changed

    # ---------- 6. deliver ----------
    def check_output(self, final: Path) -> dict:
        info = self.probe(final)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        summary = {
            "duration_s": round(float(info["format"]["duration"]), 2),
            "size_bytes": int(info["format"]["size"]),
            "video": {"codec": v["codec_name"], "width": v["width"], "height": v["height"],
                      "fps": v.get("avg_frame_rate"), "pix_fmt": v.get("pix_fmt")},
            "audio": {"codec": a["codec_name"], "sample_rate": a.get("sample_rate"), "channels": a.get("channels")} if a else None,
        }
        summary["technical_pass"] = (
            summary["video"]["width"] == WIDTH and summary["video"]["height"] == HEIGHT
            and summary["video"]["codec"] == "h264" and summary["audio"] is not None
            and summary["duration_s"] > 3
        )
        self.log("deliver", f"ffprobe: {summary['duration_s']}s {summary['video']['width']}x{summary['video']['height']} "
                            f"{summary['video']['codec']}/{summary['video']['fps']} audio={summary['audio']}")
        return summary

    def upload(self, final: Path) -> str | None:
        self.log("deliver", f"uploading {final.name} ({final.stat().st_size//1024} KB) to media.pollinations.ai")
        status, _, body = self.request(
            MEDIA + "/upload", data=final.read_bytes(),
            headers={"Content-Type": "video/mp4", "X-Filename": final.name}, timeout=300,
        )
        if status >= 400:
            self.log("deliver", f"upload failed: HTTP {status} {body[:200]!r}")
            return None
        data = json.loads(body)
        url = data.get("url")
        self.log("deliver", f"media link: {url}")
        return url

    def usage_since(self, since_iso: str) -> list[dict]:
        try:
            rows = self.api_json("/account/key/usage?limit=200").get("usage", [])
            return [r for r in rows if str(r.get("timestamp", "")) >= since_iso]
        except Exception as e:
            self.log("cost", f"usage lookup failed: {e}")
            return []

    # ---------- pipeline ----------
    def run(self, args) -> dict:
        prompt = args.prompt
        if args.prompt_file:
            prompt = Path(args.prompt_file).read_text(encoding="utf-8").strip()
        if not prompt:
            raise SystemExit("Give --prompt or --prompt-file")
        if self.log_path.exists():
            self.log_path.unlink()
        if self.events_path.exists():
            self.events_path.unlink()
        self.seq = 0
        self.current_phase = None
        self.last_spent = 0.0
        self.emit("run.start", prompt=prompt, options={
            "shots": args.shots, "voice": args.voice, "seed": args.seed,
            "max_repairs": args.max_repairs, "max_cost": self.max_cost, "title": args.title,
        })
        try:
            # 1. plan
            with self.phase("plan"):
                self.log("start", f"KinoProof run; prompt={prompt!r}")
                bal_before = self.balance()
                self.start_total = self._total(bal_before)
                self.emit("cost.update", spent_usd=0.0 if self.start_total is not None else None,
                          balance_total=self.start_total, limit_usd=self.max_cost)
                since = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                if args.plan:
                    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
                    self.log("plan", f"reused plan from {args.plan}")
                else:
                    self.reserve_budget("plan")
                    plan = self.make_plan(prompt, args.shots, args.title)
                    (self.out / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
                    self.refresh_cost("plan")
                self.emit("plan.ready", title=plan["title"], logline=plan.get("logline", ""),
                          style=plan.get("style", ""), shots=[
                              {"id": s["id"], "narration": s["narration"], "caption": s["caption"],
                               "seconds": s["seconds"]} for s in plan["shots"]
                          ])
                for i, shot in enumerate(plan["shots"]):
                    self.emit("shot.status", shot=shot["id"], index=i, status="planned",
                              narration=shot["narration"], caption=shot["caption"], planned_seconds=shot["seconds"])

            # 2. generate
            media: dict[str, Path] = {}
            voices: dict[str, Path] = {}
            with self.phase("generate"):
                for i, shot in enumerate(plan["shots"]):
                    sid = shot["id"]
                    self.emit("shot.status", shot=sid, status="image-generating", attempt=1)
                    self.reserve_budget("image")
                    try:
                        media[sid] = self.generate_image(shot, args.image_model, seed=args.seed + i * 13)
                    except BudgetExceeded:
                        raise
                    except Exception as e:
                        self.log("generate", f"{sid}: primary image model failed ({e}); falling back to flux.1-schnell")
                        self.emit("shot.status", shot=sid, status="image-generating", attempt=2, fallback=True)
                        media[sid] = self.generate_image(shot, "black-forest-labs/flux.1-schnell", seed=args.seed + i * 13)
                    self.emit("shot.media", shot=sid, kind="image", file=self.rel(media[sid]),
                              bytes=media[sid].stat().st_size)
                    self.refresh_cost("generate")
                    self.emit("shot.status", shot=sid, status="image-ready")
                    self.emit("shot.status", shot=sid, status="audio-generating")
                    self.reserve_budget("audio")
                    voices[sid] = self.generate_voice(shot, args.voice)
                    self.emit("shot.media", shot=sid, kind="audio", file=self.rel(voices[sid]),
                              bytes=voices[sid].stat().st_size)
                    self.refresh_cost("generate")
                    self.emit("shot.status", shot=sid, status="audio-ready")

                # optional paid clip path
                if args.clip_shot:
                    shot = next((s for s in plan["shots"] if s["id"] == args.clip_shot), None)
                    if not shot:
                        raise SystemExit(f"unknown shot id {args.clip_shot}")
                    paid = (bal_before.get("accountBalance") or {}).get("paid", 0)
                    if paid <= 0 and not args.force_clip:
                        self.log("generate", f"clip shot {args.clip_shot} skipped: paid credit is 0 (video clips are paid-only); use --force-clip to try anyway")
                    else:
                        self.reserve_budget("clip")
                        media[shot["id"]] = self.generate_clip(shot)
                        self.emit("shot.media", shot=shot["id"], kind="clip", file=self.rel(media[shot["id"]]),
                                  bytes=media[shot["id"]].stat().st_size)
                        self.refresh_cost("generate")

            # 3-5. edit, look, repair loop
            final = None
            rounds = []
            round_no = 1
            while True:
                with self.phase("edit"):
                    for shot in plan["shots"]:
                        self.emit("shot.status", shot=shot["id"], status="composing")
                    final = self.assemble(plan, media, voices)
                    for shot in plan["shots"]:
                        self.emit("shot.status", shot=shot["id"], status="composed",
                                  render_seconds=shot.get("render_seconds"))
                    self.emit("render.file", file="final.mp4", pass_no=round_no)

                with self.phase("look"):
                    self.emit("review.start", round=round_no)
                    frames = self.extract_review_frames(final, plan)
                    at = 0.0
                    for shot, frame in zip(plan["shots"], frames):
                        dur = float(shot.get("render_seconds", shot["seconds"]))
                        self.emit("review.frame", round=round_no, shot=shot["id"],
                                  file=self.rel(frame), at_s=round(at + dur / 2.0, 2))
                        at += dur
                    self.emit("review.contact", round=round_no, file="frames/contact-sheet.jpg")
                    self.reserve_budget("vision")
                    verdict = self.review(prompt, plan, frames, round_no)
                    self.emit("review.round", **{"round": round_no, "pass": bool(verdict["pass"]),
                              "issues": verdict.get("issues", []), "summary": verdict.get("summary", "")})
                    self.refresh_cost("review")
                rounds.append({"round": round_no, "verdict": verdict})
                if verdict["pass"]:
                    self.log("review", f"round {round_no}: vision sign-off passed")
                    break
                if round_no == args.max_repairs + 1:
                    self.log("review", f"round {round_no}: max repair rounds reached; delivering with open warnings")
                    break
                with self.phase("repair"):
                    changed = self.repair(plan, verdict, media, round_no, args.seed)
                    if not changed:
                        self.log("repair", f"round {round_no}: no automatic repair available; stopping repair loop")
                    else:
                        self.log("repair", f"round {round_no}: changed {changed}; re-rendering")
                if not changed:
                    break
                round_no += 1

            # 6. deliver
            with self.phase("deliver"):
                check = self.check_output(final)
                self.emit("deliver.file", file="final.mp4", **check)
                bal_after = self.balance()
                total_after = self._total(bal_after)
                cost_usd = None
                if self.start_total is not None and total_after is not None:
                    cost_usd = round(self.start_total - total_after, 6)
                    self.last_spent = max(self.last_spent, cost_usd)
                self.emit("cost.update", spent_usd=cost_usd, balance_total=total_after, limit_usd=self.max_cost)
                usage = self.usage_since(since)
                media_url = None if args.skip_upload else self.upload(final)
                if media_url:
                    self.emit("deliver.media", media_url=media_url)

                result = {
                    "prompt": prompt,
                    "title": plan["title"],
                    "generated_at": now(),
                    "plan": plan,
                    "models": {"plan": DEFAULT_PLAN_MODEL, "image": args.image_model, "audio": DEFAULT_AUDIO_MODEL, "vision": DEFAULT_VISION_MODEL},
                    "voice": args.voice,
                    "output": {"file": "final.mp4", **check},
                    "media_url": media_url,
                    "review_rounds": rounds,
                    "cost": {
                        "balance_before": bal_before,
                        "balance_after": bal_after,
                        "total_credits_spent_usd": cost_usd,
                        "usage_records": [
                            {k: r.get(k) for k in ("timestamp", "type", "model", "cost_usd", "meter_source", "total_price")}
                            for r in usage
                        ],
                    },
                }
                (self.out / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
                review_pass = bool(rounds and rounds[-1]["verdict"].get("pass"))
                warnings = [i.get("problem", "") for i in (rounds[-1]["verdict"].get("issues", []) if rounds else [])]
            self.log("done", f"final.mp4 {check['duration_s']}s cost=${cost_usd} media={media_url}")
            self.emit("run.done", status="done", outcome="pass" if review_pass else "warn",
                      title=plan["title"], duration_s=check["duration_s"], cost_usd=cost_usd,
                      media_url=media_url, review_pass=review_pass, rounds=len(rounds),
                      warnings=warnings, video=check["video"], audio=check["audio"])
            return result
        except BudgetExceeded as e:
            self.log("cost", str(e))
            self.emit("run.error", status="failed", error="budget", message=str(e), spent_usd=self.last_spent)
            raise
        except KeyboardInterrupt:
            self.emit("run.stopped", status="stopped", spent_usd=self.last_spent)
            raise
        except Exception as e:
            self.log("error", f"run failed: {e}")
            self.emit("run.error", status="failed", error="runtime", message=str(e))
            raise


def parse_json_block(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def normalize_plan(plan: dict, prompt: str, title_hint: str | None) -> dict:
    plan.setdefault("title", title_hint or "Untitled")
    plan.setdefault("logline", prompt)
    plan.setdefault("style", "cinematic natural light, rich detail, photographic")
    shots = plan.get("shots") or []
    if not shots:
        raise RuntimeError("planner returned no shots")
    for i, s in enumerate(shots):
        s.setdefault("id", f"s{i+1}")
        s.setdefault("narration", prompt if i == 0 else "The story continues.")
        s.setdefault("image_prompt", f"{s['narration']}, {plan['style']}, no text, no letters, no watermark")
        s.setdefault("caption", " ".join(s["narration"].split()[:5]).upper())
        s["seconds"] = float(s.get("seconds", 5))
        if "no text" not in s["image_prompt"].lower():
            s["image_prompt"] += ", no text, no letters, no watermark"
    return plan


def estimate_clip() -> dict:
    """Price the optional paid generated-clip path without buying anything."""
    with urllib.request.urlopen(BASE + "/image/models", timeout=30) as r:
        models = json.loads(r.read())
    items = models if isinstance(models, list) else models.get("data", [])
    out = {"model": CLIP_MODEL, "note": "Video clips are paid-only. alibaba/wan-2.2-fast returns a fixed 5 s clip."}
    for m in items:
        if m.get("id") == CLIP_MODEL or CLIP_MODEL in (m.get("aliases") or []):
            out["pricing"] = m.get("pricing")
            break
    out["estimated_usd_for_5s"] = 0.05
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="KinoProof: prompt -> checked MP4")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--prompt-file", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default=None)
    ap.add_argument("--plan", default=None, help="reuse an existing plan.json")
    ap.add_argument("--shots", type=int, default=3)
    ap.add_argument("--voice", default="nova")
    ap.add_argument("--image-model", default=DEFAULT_IMAGE_MODEL)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-repairs", type=int, default=2)
    ap.add_argument("--max-cost", type=float, default=0.50, help="hard cost limit in USD (default 0.50)")
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--clip-shot", default=None, help="replace one shot with a paid generated clip")
    ap.add_argument("--force-clip", action="store_true")
    ap.add_argument("--estimate-clip", action="store_true", help="print the paid clip estimate and exit")
    args = ap.parse_args()

    if args.estimate_clip:
        print(json.dumps(estimate_clip(), indent=2))
        return

    key = os.environ.get("POLLINATIONS_API_KEY", "").strip()
    if not key:
        raise SystemExit("POLLINATIONS_API_KEY is not set. Export it in your shell; never write it to a file.")
    Director(Path(args.out), key, max_cost=args.max_cost).run(args)


if __name__ == "__main__":
    main()
