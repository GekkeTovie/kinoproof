"""Unit tests for the structured event stream written by the KinoProof pipeline."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "kinoproof" / "scripts"))

import kinoproof  # noqa: E402

KEY = "sk_test_secret_1234567890abcdef"


class FakeDirector(kinoproof.Director):
    """Director with network and FFmpeg replaced; keeps the real event code."""

    def __init__(self, out: Path, max_cost: float | None, verdicts: list[dict]):
        super().__init__(out, KEY, max_cost=max_cost)
        self.spent = 0.0
        self.verdicts = list(verdicts)
        self.cost_per_image = 0.03

    def balance(self) -> dict:
        return {"accountBalance": {"total": round(100.0 - self.spent, 6), "paid": 0}}

    def make_plan(self, prompt, n_shots, title_hint):
        self.spent += 0.005
        self.log("plan", "title='Fake Film' shots=['s1', 's2', 's3']")
        return {
            "title": "Fake Film",
            "logline": "A test logline.",
            "style": "test style",
            "shots": [
                {"id": f"s{i}", "narration": f"Narration {i}.", "image_prompt": f"Scene {i}, no text",
                 "caption": f"Caption {i}", "seconds": 4.0}
                for i in (1, 2, 3)
            ],
        }

    def generate_image(self, shot, model, seed, attempt=1):
        self.spent += self.cost_per_image
        path = self.out / "shots" / f"{shot['id']}.jpg"
        path.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
        self.log("generate", f"{shot['id']}: image ({model}, seed {seed}, attempt {attempt})")
        return path

    def generate_voice(self, shot, voice):
        self.spent += 0.001
        path = self.out / "shots" / f"{shot['id']}.mp3"
        path.write_bytes(b"ID3" + b"0" * 32)
        return path

    def assemble(self, plan, media, voices):
        for shot in plan["shots"]:
            shot["render_seconds"] = 4.5
        final = self.out / "final.mp4"
        final.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return final

    def extract_review_frames(self, final, plan):
        frames = []
        for shot in plan["shots"]:
            path = self.out / "frames" / f"review_{shot['id']}.jpg"
            path.write_bytes(b"\xff\xd8\xff" + b"1" * 32)
            frames.append(path)
        return frames

    def review(self, prompt, plan, frames, round_no):
        self.spent += 0.003
        verdict = self.verdicts.pop(0)
        self.log("review", f"round {round_no}: pass={verdict['pass']} issues={len(verdict['issues'])}")
        return verdict

    def check_output(self, final):
        return {
            "duration_s": 13.5, "size_bytes": 1234,
            "video": {"codec": "h264", "width": 1280, "height": 720, "fps": "30/1", "pix_fmt": "yuv420p"},
            "audio": {"codec": "aac", "sample_rate": "48000", "channels": 1},
            "technical_pass": True,
        }

    def upload(self, final):
        return "https://media.pollinations.ai/fake-video"

    def usage_since(self, since_iso):
        return []


def make_args(**overrides):
    values = dict(prompt="A tiny test film about a paper boat.", prompt_file="", plan=None, shots=3,
                  title=None, voice="nova", image_model=kinoproof.DEFAULT_IMAGE_MODEL, seed=7,
                  max_repairs=2, max_cost=0.25, skip_upload=False, clip_shot=None, force_clip=False)
    values.update(overrides)
    return SimpleNamespace(**values)


def read_events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class EventStreamTest(unittest.TestCase):
    def test_full_run_with_repair_writes_safe_ordered_events(self):
        verdicts = [
            {"pass": False, "summary": "Shot 3 misses the boat.",
             "issues": [{"shot": "s3", "kind": "subject", "problem": "No boat in frame.",
                         "fix_prompt": "A white paper boat on a puddle, no text"}]},
            {"pass": True, "summary": "All shots match.", "issues": []},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            director = FakeDirector(Path(tmp), max_cost=0.25, verdicts=verdicts)
            result = director.run(make_args())
            events = read_events(director.events_path)
            raw = director.events_path.read_text(encoding="utf-8")

            self.assertEqual(result["output"]["duration_s"], 13.5)
            self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
            types = [e["type"] for e in events]
            self.assertEqual(types[0], "run.start")
            self.assertEqual(types[-1], "run.done")
            for required in ("plan.ready", "shot.media", "phase.start", "phase.end", "render.file",
                             "review.start", "review.frame", "review.round", "repair.start",
                             "repair.prompt", "repair.done", "deliver.file", "deliver.media",
                             "cost.update", "log.line"):
                self.assertIn(required, types)

            phases = [e["data"]["phase"] for e in events if e["type"] == "phase.start"]
            self.assertEqual(phases[:4], ["plan", "generate", "edit", "look"])
            self.assertIn("repair", phases)
            self.assertEqual(phases[-1], "deliver")

            rounds = [e["data"] for e in events if e["type"] == "review.round"]
            self.assertEqual([(r["round"], r["pass"]) for r in rounds], [(1, False), (2, True)])
            prompt_change = next(e["data"] for e in events if e["type"] == "repair.prompt")
            self.assertEqual(prompt_change["shot"], "s3")
            self.assertIn("paper boat", prompt_change["new_prompt"])
            self.assertEqual(sum(1 for t in types if t == "review.frame"), 6)
            done = events[-1]["data"]
            self.assertEqual(done["outcome"], "pass")
            self.assertTrue(done["review_pass"])
            self.assertEqual(done["cost_usd"], 0.134)
            self.assertNotIn(KEY, raw)
            self.assertNotIn(str(Path(tmp).resolve()), raw)
            self.assertNotIn(str(Path(tmp)), raw)
            for event in events:
                self.assertNotIn("sk_test", json.dumps(event))

    def test_cost_limit_stops_run_before_second_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            director = FakeDirector(Path(tmp), max_cost=0.05, verdicts=[{"pass": True, "summary": "", "issues": []}])
            with self.assertRaises(kinoproof.BudgetExceeded):
                director.run(make_args(max_cost=0.05))
            events = read_events(director.events_path)
            self.assertEqual(events[-1]["type"], "run.error")
            self.assertEqual(events[-1]["data"]["error"], "budget")
            self.assertNotIn("run.done", [e["type"] for e in events])
            self.assertLessEqual(director.last_spent, 0.05)
            images = [e for e in events if e["type"] == "shot.media" and e["data"]["kind"] == "image"]
            self.assertEqual(len(images), 1)

    def test_emit_redacts_key_and_absolute_output_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            director = FakeDirector(Path(tmp), max_cost=None, verdicts=[])
            director.emit("note", text=f"boom {KEY} at {director.out / 'shots' / 's1.jpg'}",
                          nested={"token": KEY})
            event = read_events(director.events_path)[0]
            self.assertEqual(event["seq"], 1)
            self.assertNotIn(KEY, json.dumps(event))
            self.assertNotIn(str(director.out), json.dumps(event))
            self.assertEqual(event["data"]["nested"]["token"], "[redacted]")

    def test_phase_records_start_end_and_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            director = FakeDirector(Path(tmp), max_cost=None, verdicts=[])
            with director.phase("plan"):
                pass
            events = read_events(director.events_path)
            self.assertEqual([e["type"] for e in events], ["phase.start", "phase.end"])
            self.assertEqual(events[0]["data"]["phase"], "plan")
            self.assertIn("seconds", events[1]["data"])


if __name__ == "__main__":
    unittest.main()
