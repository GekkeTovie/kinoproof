import json
import os
import stat
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "studio"))

import backup  # noqa: E402
import monitor  # noqa: E402


class _FakeStore:
    def __init__(self):
        self.objects = {"gallery/data/runs/index.json": b'{"runs":[]}',
                        "gallery/media/run-01/a.jpg": b"jpg-bytes"}

    def configured(self):
        return True

    def list_keys(self, prefix):
        return [k for k in sorted(self.objects) if k.startswith(prefix)]

    def stat(self, key):
        return {"size": len(self.objects[key])}

    def get_bytes(self, key):
        return self.objects[key]


class BackupTest(unittest.TestCase):
    def test_archive_is_private_and_rotation_keeps_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            (store / "run-1").mkdir(parents=True)
            (store / "run-1" / "meta.json").write_text('{"id":"run-1"}', encoding="utf-8")
            cfg = root / "studio.env"
            cfg.write_text("STUDIO_PUBLIC_URL=https://kinoproof.vercel.app/studio\n", encoding="utf-8")
            out = root / "backups"
            res = backup.make_backup(store, out, configs=[str(cfg)], stamp="20261220-000001", keep=2)
            archive = Path(res["archive"])
            self.assertTrue(archive.exists())
            if os.name != "nt":  # Windows chmod only toggles the read-only bit
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
            with tarfile.open(archive, "r:gz") as tar:
                names = tar.getnames()
            self.assertTrue(any(n.endswith("store/run-1/meta.json") for n in names))
            self.assertIn("config/studio.env", names)
            for stamp in ("20261220-000002", "20261220-000003"):
                backup.make_backup(store, out, stamp=stamp, keep=2)
            left = sorted(p.name for p in out.glob("kinoproof-*.tar.gz"))
            self.assertEqual(left, ["kinoproof-20261220-000002.tar.gz", "kinoproof-20261220-000003.tar.gz"])

    def test_gallery_mirror_copies_and_skips_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "backups"
            res = backup.make_backup(tmp, out, gallery=_FakeStore(), stamp="20261220-000001", mirror=True)
            self.assertEqual(res["gallery"]["keys"], 2)
            self.assertEqual(res["gallery"]["written"], 2)
            target = out / "gallery" / "gallery" / "media" / "run-01" / "a.jpg"
            self.assertEqual(target.read_bytes(), b"jpg-bytes")
            res2 = backup.make_backup(tmp, out, gallery=_FakeStore(), stamp="20261220-000002", mirror=True)
            self.assertEqual(res2["gallery"]["written"], 0)


class _HealthHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/health":
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/api/auth/callback"):
            self.send_response(302)
            self.send_header("Location", "/studio/?auth=failed")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


class MonitorTest(unittest.TestCase):
    def test_health_and_callback_pass_on_a_good_server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = monitor.check_base(f"http://127.0.0.1:{server.server_address[1]}")
            self.assertTrue(result["ok"], result)
        finally:
            server.shutdown()
            server.server_close()

    def test_unreachable_base_fails(self):
        result = monitor.check_base("http://127.0.0.1:1", timeout=2)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["issues"]), 2)


if __name__ == "__main__":
    unittest.main()
