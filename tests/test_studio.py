"""Unit and HTTP tests for KinoProof Studio (stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studio import examples, publish, server  # noqa: E402
from studio.s3_store import GalleryStore, StoreError  # noqa: E402

KEY = "sk_dev_secret_1234567890abcdef"


class FakeGalleryStore:
    """In-memory stand-in for the S3 gallery store."""

    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.fail = False

    def configured(self):
        return True

    def _check(self):
        if self.fail:
            raise StoreError("Gallery storage error: ConnectTimeoutError: endpoint unreachable")

    def put_bytes(self, key, data, content_type=None):
        self._check()
        self.objects[key] = (bytes(data), content_type or "application/octet-stream")

    def put_file(self, key, path, content_type=None):
        self._check()
        self.objects[key] = (Path(path).read_bytes(), content_type or "application/octet-stream")

    def get_bytes(self, key):
        self._check()
        if key not in self.objects:
            raise KeyError(key)
        return self.objects[key][0]

    def stat(self, key):
        self._check()
        if key not in self.objects:
            raise KeyError(key)
        data, ctype = self.objects[key]
        return {"size": len(data), "content_type": ctype}

    def open_range(self, key, start, end):
        import io
        self._check()
        if key not in self.objects:
            raise KeyError(key)
        return io.BytesIO(self.objects[key][0][start:end + 1])

    def list_keys(self, prefix):
        self._check()
        return [k for k in sorted(self.objects) if k.startswith(prefix)]

    def delete(self, key):
        self._check()
        self.objects.pop(key, None)


class ExampleEventsTest(unittest.TestCase):
    def test_examples_synthesize_replay_events_without_secrets_or_paths(self):
        run1 = examples.synthesize_events(ROOT / "examples" / "run-01-lighthouse")
        run2 = examples.synthesize_events(ROOT / "examples" / "run-02-sunset")
        for data in (run1, run2):
            events = data["events"]
            self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
            self.assertEqual(events[0]["type"], "run.start")
            self.assertEqual(events[-1]["type"], "run.done")
            raw = json.dumps(events)
            self.assertNotIn(str(ROOT), raw)
            self.assertNotIn("sk_", raw)
            self.assertTrue(data["meta"]["review_pass"])
            self.assertEqual(data["meta"]["outcome"], "pass")
        types = [e["type"] for e in run1["events"]]
        for required in ("plan.ready", "shot.media", "review.round", "repair.prompt", "repair.done",
                         "render.file", "deliver.file", "deliver.media", "run.done", "log.line"):
            self.assertIn(required, types)
        phases = {e["data"]["phase"] for e in run1["events"] if e["type"] == "phase.start"}
        self.assertEqual(phases, {"plan", "generate", "edit", "look", "repair", "deliver"})
        prompt_change = next(e["data"] for e in run1["events"] if e["type"] == "repair.prompt")
        self.assertEqual(prompt_change["shot"], "s3")
        self.assertIn("foghorn", prompt_change["new_prompt"].lower())
        self.assertNotEqual(prompt_change["old_prompt"], prompt_change["new_prompt"])


class OAuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.studio = server.Studio(store=Path(self.tmp.name), app_key="pk_testapp", import_examples=False, workers=0)
        self.studio._fetch_userinfo = lambda token: {"name": "Test Director", "username": "director", "picture": ""}

    def tearDown(self):
        self.tmp.cleanup()

    def test_login_url_uses_pkce_and_callback_exchanges_code_server_side(self):
        redirect = "http://127.0.0.1:8787/api/auth/callback"
        url = self.studio.begin_login(redirect)
        parsed = urllib.parse.urlsplit(url)
        self.assertEqual(parsed.scheme + "://" + parsed.netloc + parsed.path, server.AUTHORIZE_URL)
        q = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(q["response_type"], ["code"])
        self.assertEqual(q["client_id"], ["pk_testapp"])
        self.assertEqual(q["redirect_uri"], [redirect])
        self.assertEqual(q["scope"], ["profile usage"])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["budget"], ["5"])
        self.assertEqual(q["expiry"], ["7"])
        state = q["state"][0]
        entry = self.studio.login_states[state]
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(entry["verifier"].encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        self.assertEqual(q["code_challenge"], [expected])

        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"access_token": KEY, "token_type": "bearer", "expires_in": 604800,
                                   "scope": "profile usage"}).encode()

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = req.data.decode()
            captured["headers"] = dict(req.header_items())
            return FakeResponse()

        with mock.patch("studio.server.urllib.request.urlopen", fake_urlopen):
            sid, expires = self.studio.complete_login("oauth_code_123", state)
        self.assertEqual(captured["url"], server.TOKEN_URL)
        form = urllib.parse.parse_qs(captured["body"])
        self.assertEqual(form["grant_type"], ["authorization_code"])
        self.assertEqual(form["code"], ["oauth_code_123"])
        self.assertEqual(form["client_id"], ["pk_testapp"])
        self.assertEqual(form["redirect_uri"], [redirect])
        self.assertEqual(form["code_verifier"], [entry["verifier"]])
        self.assertEqual(expires, 604800)
        session = self.studio.get_session(sid)
        self.assertIsNotNone(session)
        self.assertEqual(session.api_key, KEY)
        self.assertEqual(session.user["name"], "Test Director")
        # The state is single use.
        with self.assertRaises(server.ApiError):
            self.studio.complete_login("oauth_code_123", state)
        # Session info never returns the key.
        with mock.patch.object(self.studio, "get_balance", return_value={"total": 10.0, "paid": 0.0}):
            info = self.studio.session_info(session)
        self.assertNotIn(KEY, json.dumps(info))
        self.assertNotIn("api_key", info)

    def test_login_without_app_key_omits_client_id(self):
        studio = server.Studio(store=Path(self.tmp.name) / "second", import_examples=False, workers=0)
        url = studio.begin_login("http://localhost:8787/api/auth/callback")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertNotIn("client_id", q)


class StudioLogicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.studio = server.Studio(store=Path(self.tmp.name), dev_login=True, dev_key=KEY,
                                    import_examples=False, workers=0, max_queue=1)
        self.sid = self.studio.create_dev_session()

    def tearDown(self):
        self.tmp.cleanup()

    def test_validation_rejects_bad_values(self):
        good = {"prompt": "A calm film about a lighthouse in fog.", "shots": 3, "max_repairs": 2,
                "seed": 42, "max_cost": 0.25, "voice": "nova", "title": "Fog Light"}
        opts = self.studio.validate_submit(good)
        self.assertEqual(opts["max_cost"], 0.25)
        bad_cases = [
            {"prompt": "short"}, {"prompt": "A valid prompt here", "shots": 99},
            {"prompt": "A valid prompt here", "max_repairs": 9},
            {"prompt": "A valid prompt here", "max_cost": 5},
            {"prompt": "A valid prompt here", "max_cost": 0.01},
            {"prompt": "A valid prompt here", "voice": "evil; rm -rf"},
            {"prompt": "A valid prompt here", "seed": "abc"},
            {"prompt": "A valid prompt here", "shots": True},
        ]
        for payload in bad_cases:
            with self.assertRaises(server.ApiError):
                self.studio.validate_submit(payload)

    def test_one_run_per_visitor_queue_limit_and_owner_only_stop(self):
        payload = {"prompt": "A calm film about a lighthouse in fog."}
        run = self.studio.submit(self.sid, payload)
        self.assertEqual(run.meta["status"], "queued")
        self.assertNotIn(KEY, json.dumps(run.meta))
        self.assertNotIn(KEY, json.dumps(self.studio.list_row(run)))
        with self.assertRaises(server.ApiError) as ctx:
            self.studio.submit(self.sid, payload)
        self.assertEqual(ctx.exception.status, 409)
        other = self.studio.create_dev_session()
        # Queue is full for another visitor.
        with self.assertRaises(server.ApiError) as ctx:
            self.studio.submit(other, payload)
        self.assertEqual(ctx.exception.status, 429)
        with self.assertRaises(server.ApiError) as ctx:
            self.studio.stop_run(run.id, other)
        self.assertEqual(ctx.exception.status, 403)
        self.studio.stop_run(run.id, self.sid)
        self.assertEqual(run.meta["status"], "stopped")
        events = server.read_events(run.events_path)
        self.assertEqual(events[-1]["type"], "run.stopped")
        # After the stop the visitor may start again.
        again = self.studio.submit(self.sid, payload)
        self.assertEqual(again.meta["status"], "queued")


class StudioHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.studio = server.Studio(store=Path(cls.tmp.name), dev_login=True, dev_key=KEY,
                                   import_examples=True, examples_dir=ROOT / "examples", workers=0)
        cls.httpd = server.StudioHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.studio = cls.studio
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        hdrs = {"Content-Type": "application/json"} if isinstance(body, (dict, list)) else {}
        hdrs.update(headers or {})
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        out = (resp.status, dict(resp.getheaders()), raw)
        conn.close()
        return out

    def test_health_config_and_public_runs_hide_internals(self):
        status, _, raw = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["mode"], "runner")
        status, _, raw = self.request("GET", "/api/config")
        config = json.loads(raw)
        self.assertEqual(config["auth"]["flow"], "oauth2-pkce")
        self.assertEqual(config["limits"]["cost_max"], 0.5)
        self.assertNotIn(KEY, raw.decode())
        status, _, raw = self.request("GET", "/api/runs")
        runs = json.loads(raw)["runs"]
        self.assertGreaterEqual(len([r for r in runs if r["example"]]), 2)
        text = raw.decode()
        self.assertNotIn("owner", text)
        self.assertNotIn(KEY, text)
        self.assertNotIn(str(ROOT), text)
        example = next(r for r in runs if r["example"])
        self.assertTrue(example["token"])
        status, _, raw = self.request("GET", f"/api/view/{example['token']}")
        view = json.loads(raw)
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["media_base"], f"/media/{view['id']}/")
        self.assertNotIn("owner", view)

    def test_media_range_and_path_traversal_are_safe(self):
        runs = json.loads(self.request("GET", "/api/runs")[2])["runs"]
        example = next(r for r in runs if r["id"].endswith("run-01-lighthouse"))
        status, headers, raw = self.request("GET", f"/media/{example['id']}/final.mp4",
                                            headers={"Range": "bytes=0-99"})
        self.assertEqual(status, 206)
        self.assertEqual(len(raw), 100)
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertTrue(headers.get("Content-Range", "").startswith("bytes 0-99/"))
        for bad in ("/media/%s/../run-01-lighthouse/plan.json" % example["id"],
                    "/media/%s/..%%2f..%%2fREADME.md" % example["id"],
                    "/media/%s/render/font.ttf" % example["id"]):
            status, _, _ = self.request("GET", bad)
            self.assertEqual(status, 404, bad)

    def test_auth_gate_submit_viewer_sse_and_stop(self):
        status, _, _ = self.request("POST", "/api/runs", {"prompt": "A tiny film about a paper boat."})
        self.assertEqual(status, 401)
        status, headers, raw = self.request("POST", "/api/auth/dev")
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";")[0]
        self.assertIn("kp_session=", cookie)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        payload = {"prompt": "A tiny film about a paper boat at dawn.", "shots": 2, "title": "Paper Boat",
                   "seed": 7, "max_repairs": 1, "max_cost": 0.2, "voice": "nova"}
        status, _, raw = self.request("POST", "/api/runs", payload, {"Cookie": cookie})
        self.assertEqual(status, 201)
        created = json.loads(raw)
        run_id, token = created["run_id"], created["run"]["token"]
        self.assertTrue(created["view_url"].startswith("/v/"))
        self.assertNotIn(KEY, raw.decode())
        # Public viewer metadata and the owner's run page are readable, without auth.
        status, _, raw = self.request("GET", f"/api/view/{token}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["status"], "queued")
        status, _, raw = self.request("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        # Owner stops the queued run; another visitor cannot read the owner stream.
        status, _, _ = self.request("POST", f"/api/runs/{run_id}/stop", {}, {"Cookie": cookie})
        self.assertEqual(status, 200)
        status, _, raw = self.request("GET", f"/api/view/{token}/stream")
        self.assertEqual(status, 200)
        self.assertIn(b'"type":"run.stopped"', raw)
        self.assertNotIn(KEY.encode(), raw)
        self.assertNotIn(str(Path(self.tmp.name)).encode(), raw)
        status, _, raw = self.request("GET", f"/api/view/{token}/events")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["events"][-1]["type"], "run.stopped")
        status, _, _ = self.request("GET", f"/api/runs/{run_id}/stream")
        self.assertEqual(status, 401)
        status, headers2, _ = self.request("POST", "/api/auth/dev")
        other_cookie = headers2["Set-Cookie"].split(";")[0]
        status, _, _ = self.request("GET", f"/api/runs/{run_id}/stream", headers={"Cookie": other_cookie})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", f"/api/runs/{run_id}/stop", {}, {"Cookie": other_cookie})
        self.assertEqual(status, 403)

    def test_unknown_viewer_token_is_404(self):
        status, _, _ = self.request("GET", "/api/view/doesnotexist")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/api/view/doesnotexist/stream")
        self.assertEqual(status, 404)


class StudioUpgradeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "store"

    def tearDown(self):
        self.tmp.cleanup()

    def wait_done(self, studio, run_id, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            run = studio.find_by_id(run_id)
            if run.meta.get("status") in ("done", "failed", "stopped"):
                return run
            time.sleep(0.1)
        self.fail(f"run {run_id} did not finish; status={studio.find_by_id(run_id).meta.get('status')}")

    def test_fake_provider_run_edit_version_publish_and_quota(self):
        s3 = FakeGalleryStore()
        with mock.patch.dict(os.environ, {"STUDIO_FAKE_SLEEP": "0.01"}):
            studio = server.Studio(store=self.store, dev_login=True, dev_key=KEY, import_examples=False,
                                   workers=1, fake_provider=True, gallery_store=s3,
                                   max_runs_per_day=4, retention_days=0, retention_max_runs=0)
            sid = studio.create_dev_session()
            run = studio.submit(sid, {"prompt": "A tiny stub film about a paper boat at dawn.", "shots": 2,
                                      "title": "Paper Boat", "max_cost": 0.25, "max_repairs": 1})
            done = self.wait_done(studio, run.id)
            self.assertEqual(done.meta["status"], "done", done.meta.get("error"))
            self.assertTrue(done.meta["review_pass"])
            self.assertEqual(done.meta["version"], 1)
            plan = json.loads((done.work / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(len(plan["shots"]), 2)

            # Publish version 1 to the S3 gallery. No git repo and no GitHub token are involved.
            pub1 = studio.publish_run(done.id, sid)
            self.assertTrue(pub1["ok"])
            self.assertEqual(pub1["storage"], "s3")
            self.assertTrue(pub1["example_id"].startswith("run-01-"))
            self.assertNotIn("committed", pub1)
            self.assertNotIn("pushed", pub1)
            ex1 = pub1["example_id"]
            uploaded1 = b"".join(v for k, (v, _) in s3.objects.items() if k.startswith("gallery/media/" + ex1 + "/")).decode("utf-8", "replace")
            self.assertNotIn("sk_", uploaded1)
            self.assertNotIn(str(Path(self.tmp.name)), uploaded1)
            self.assertIn("gallery/media/" + ex1 + "/final.mp4", s3.objects)
            self.assertIn("gallery/media/" + ex1 + "/events.jsonl", s3.objects)
            index = json.loads(s3.get_bytes("gallery/data/runs/index.json"))
            self.assertEqual([r["token"] for r in index["runs"]], [pub1["token"]])
            self.assertEqual(index["runs"][0]["media_base"], "/gallery-media/" + ex1 + "/")

            # Edit creates a second version and keeps the first intact.
            child = studio.edit_run(done.id, sid, {
                "title": "Paper Boat, Recut", "max_cost": 0.25,
                "shots": [{"id": "s1", "caption": "New Dawn Caption", "narration": "New narration line.",
                           "seconds": 3.0, "image_prompt": "A paper boat in golden dawn light, no text"}],
            })
            self.assertEqual(child.meta["version"], 2)
            self.assertEqual(child.meta["parent_id"], done.id)
            self.assertEqual(child.meta["root_id"], done.id)
            child_done = self.wait_done(studio, child.id)
            self.assertEqual(child_done.meta["status"], "done", child_done.meta.get("error"))
            child_plan = json.loads((child_done.work / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(child_plan["title"], "Paper Boat, Recut")
            self.assertEqual(child_plan["shots"][0]["caption"], "New Dawn Caption")
            self.assertEqual(child_plan["shots"][0]["seconds"], 3.0)
            self.assertEqual(child_plan["shots"][1]["caption"], plan["shots"][1]["caption"])
            # The old version is still there, unchanged, with its own viewer token.
            self.assertEqual(done.meta["status"], "done")
            self.assertEqual(done.meta["title"], "Paper Boat")
            self.assertTrue((done.work / "final.mp4").exists())
            self.assertNotEqual(done.view_token, child.view_token)
            view = studio.view_meta(child_done)
            self.assertEqual([v["version"] for v in view["versions"]], [1, 2])
            self.assertNotIn(KEY, json.dumps(view))
            events = server.read_events(child_done.events_path)
            plan_event = next(e for e in events if e["type"] == "plan.ready")
            self.assertEqual(plan_event["data"]["shots"][0]["caption"], "New Dawn Caption")
            self.assertEqual(events[-1]["type"], "run.done")

            # Publish version 2. Version 1 stays in the bucket and in the gallery index.
            pub2 = studio.publish_run(child_done.id, sid)
            self.assertTrue(pub2["ok"])
            self.assertEqual(pub2["storage"], "s3")
            self.assertTrue(pub2["example_id"].startswith("run-02-"))
            self.assertNotEqual(pub2["token"], pub1["token"])
            index = json.loads(s3.get_bytes("gallery/data/runs/index.json"))
            rows = {r["id"]: r for r in index["runs"]}
            self.assertEqual(set(rows), {pub1["example_id"], pub2["example_id"]})
            self.assertEqual(rows[pub2["example_id"]]["parent_id"], done.id)
            self.assertEqual(rows[pub2["example_id"]]["version"], 2)
            self.assertEqual(rows[pub1["example_id"]]["version"], 1)
            self.assertIn("gallery/data/runs/" + pub1["token"] + ".json", s3.objects)
            self.assertIn("gallery/media/" + pub1["example_id"] + "/final.mp4", s3.objects)
            payload = json.loads(s3.get_bytes("gallery/data/runs/" + pub2["token"] + ".json"))
            self.assertEqual(payload["meta"]["media_base"], "/gallery-media/" + pub2["example_id"] + "/")
            self.assertTrue(payload["events"])
            self.assertNotIn("sk_", json.dumps(payload))
            # Publishing the same run again is idempotent: same id, same token, same index size.
            again_same = publish.publish_run(done.work, done.meta, store=s3)
            self.assertEqual(again_same["example_id"], pub1["example_id"])
            self.assertEqual(again_same["token"], pub1["token"])
            self.assertEqual(len(json.loads(s3.get_bytes("gallery/data/runs/index.json"))["runs"]), 2)
            self.assertTrue(child_done.meta.get("example_id"))
            again = studio.publish_run(child_done.id, sid)
            self.assertTrue(again.get("already_published"))
            # Another visitor cannot publish or edit it.
            other = studio.create_dev_session()
            with self.assertRaises(server.ApiError) as ctx:
                studio.publish_run(child_done.id, other)
            self.assertEqual(ctx.exception.status, 403)
            with self.assertRaises(server.ApiError) as ctx:
                studio.publish_run(done.id, other)
            self.assertEqual(ctx.exception.status, 403)

    def test_edit_validation_rejects_bad_values(self):
        studio = server.Studio(store=self.store, dev_login=True, dev_key=KEY, import_examples=False, workers=0)
        sid = studio.create_dev_session()
        run = studio.submit(sid, {"prompt": "A tiny film about a paper boat at dawn.", "max_cost": 0.25})
        run.meta["status"] = "done"
        (run.work / "plan.json").write_text(json.dumps({"title": "X", "shots": [
            {"id": "s1", "narration": "N", "caption": "C", "seconds": 4, "image_prompt": "A scene prompt"}]}),
            encoding="utf-8")
        for payload in ({"shots": [{"id": "s9", "caption": "x"}]},
                        {"shots": [{"id": "s1", "seconds": 99}]},
                        {"shots": [{"id": "s1", "image_prompt": "hi"}]},
                        {"max_cost": 99}, {"shots": []}):
            with self.assertRaises(server.ApiError):
                studio.validate_edit(run, payload)

    def test_quota_rate_limit_and_queue_restart(self):
        studio = server.Studio(store=self.store, dev_login=True, dev_key=KEY, import_examples=False,
                               workers=0, max_runs_per_day=1)
        sid = studio.create_dev_session()
        first = studio.submit(sid, {"prompt": "A tiny film about a paper boat at dawn."})
        self.assertEqual(first.meta["status"], "queued")
        studio.stop_run(first.id, sid)
        with self.assertRaises(server.ApiError) as ctx:
            studio.submit(sid, {"prompt": "A tiny film about a paper boat at dawn."})
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, "quota_runs")

        for _ in range(2):
            studio.check_rate("unitkey", 2, 60)
        with self.assertRaises(server.ApiError) as ctx:
            studio.check_rate("unitkey", 2, 60)
        self.assertEqual(ctx.exception.code, "rate_limited")

        # A queued job survives a studio restart and is put back on the queue.
        store2 = Path(self.tmp.name) / "store2"
        s1 = server.Studio(store=store2, dev_login=True, dev_key=KEY, import_examples=False, workers=0)
        sid2 = s1.create_dev_session()
        queued = s1.submit(sid2, {"prompt": "A tiny film about a paper boat at dawn."})
        s2 = server.Studio(store=store2, dev_login=True, dev_key=KEY, import_examples=False, workers=0)
        reloaded = s2.find_by_id(queued.id)
        self.assertEqual(reloaded.meta["status"], "queued")
        self.assertEqual(s2.queue.qsize(), 1)

    def test_retention_prunes_old_unpublished_runs(self):
        studio = server.Studio(store=self.store, dev_login=True, dev_key=KEY, import_examples=False,
                               workers=0, retention_days=1, retention_max_runs=0)
        sid = studio.create_dev_session()
        run = studio.submit(sid, {"prompt": "A tiny film about a paper boat at dawn."})
        studio.stop_run(run.id, sid)
        run.meta["created_at"] = "2020-01-01T00:00:00Z"
        studio._persist(run)
        removed = studio.prune_runs()
        self.assertEqual(removed, 1)
        self.assertFalse(run.work.exists())
        with self.assertRaises(server.ApiError):
            studio.find_by_id(run.id)


class GalleryHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeGalleryStore()
        self.fake.put_bytes("gallery/data/runs/index.json", json.dumps({"runs": [
            {"id": "run-01-test", "token": "tok_test_123", "title": "Test", "view_url": "/v/tok_test_123",
             "media_base": "/gallery-media/run-01-test/"}]}).encode(), "application/json")
        self.fake.put_bytes("gallery/data/runs/tok_test_123.json", json.dumps({
            "meta": {"id": "run-01-test", "token": "tok_test_123", "media_base": "/gallery-media/run-01-test/",
                     "status": "done", "title": "Test"}, "events": []}).encode(), "application/json")
        self.fake.put_bytes("gallery/media/run-01-test/final.mp4", b"0123456789" * 20, "video/mp4")
        self.studio = server.Studio(store=Path(self.tmp.name), dev_login=True, dev_key=KEY, import_examples=False,
                                    workers=0, gallery_store=self.fake)
        self.httpd = server.StudioHTTPServer(("127.0.0.1", 0), server.Handler)
        self.httpd.studio = self.studio
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def request(self, path, method="GET", body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        hdrs = {"Content-Type": "application/json"} if isinstance(body, dict) else {}
        hdrs.update(headers or {})
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        out = (resp.status, dict(resp.getheaders()), raw)
        conn.close()
        return out

    def test_gallery_routes_media_range_errors_and_fallback(self):
        status, _, raw = self.request("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["gallery"], "s3")
        status, _, raw = self.request("/gallery/data/runs/index.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["runs"][0]["id"], "run-01-test")
        status, _, raw = self.request("/gallery/data/runs/tok_test_123.json")
        self.assertEqual(status, 200)
        status, headers, raw = self.request("/gallery/media/run-01-test/final.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(len(raw), 200)
        self.assertIn("video/mp4", headers.get("Content-Type", ""))
        self.assertIn("bytes", headers.get("Accept-Ranges", ""))
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        status, headers, raw = self.request("/gallery/media/run-01-test/final.mp4", headers={"Range": "bytes=0-9"})
        self.assertEqual(status, 206)
        self.assertEqual(raw, b"0123456789")
        self.assertEqual(headers.get("Content-Range"), "bytes 0-9/200")
        self.assertEqual(headers.get("Content-Length"), "10")
        status, _, raw = self.request("/gallery/media/run-01-test/final.mp4", headers={"Range": "bytes=190-"})
        self.assertEqual(status, 206)
        self.assertEqual(raw, b"0123456789")
        status, _, _ = self.request("/gallery/media/run-01-test/final.mp4", headers={"Range": "bytes=500-"})
        self.assertEqual(status, 416)
        status, _, _ = self.request("/gallery/data/runs/missing.json")
        self.assertEqual(status, 404)
        status, _, _ = self.request("/gallery/media/run-01-test/..%2fmeta.json")
        self.assertEqual(status, 404)
        status, _, _ = self.request("/gallery/media/run-01-test/plan.json")
        self.assertEqual(status, 404)

        # NUC/S3 unreachable: the public gallery routes answer 503, publish gives a clean 502.
        self.fake.fail = True
        status, _, raw = self.request("/gallery/data/runs/index.json")
        self.assertEqual(status, 503)
        self.assertNotIn("endpoint unreachable", raw.decode().lower())
        status, _, _ = self.request("/gallery/media/run-01-test/final.mp4")
        self.assertEqual(status, 503)
        sid = self.studio.create_dev_session()
        run = self.studio.submit(sid, {"prompt": "A tiny film about a paper boat at dawn.", "max_cost": 0.25})
        run.meta["status"] = "done"
        run.meta["review_pass"] = True
        (run.work / "final.mp4").write_bytes(b"x")
        (run.work / "events.jsonl").write_text(
            json.dumps({"v": 1, "seq": 1, "ts": "2026-12-19T00:00:00Z", "type": "run.done", "data": {}}) + "\n",
            encoding="utf-8")
        with self.assertRaises(server.ApiError) as ctx:
            self.studio.publish_run(run.id, sid)
        self.assertEqual(ctx.exception.status, 502)
        self.assertFalse(run.meta.get("example_id"))
        self.assertNotIn("127.0.0.1", ctx.exception.message)
        self.assertNotIn("endpoint", ctx.exception.message.lower())

    def test_gallery_off_and_store_error_scrubs_credentials(self):
        off = server.Studio(store=Path(self.tmp.name) / "unconf", import_examples=False, workers=0,
                            gallery_store=GalleryStore(endpoint="", bucket="", access_key="", secret_key=""))
        self.assertFalse(off.gallery_store.configured())

        class BoomClient:
            def put_object(self, **kwargs):
                raise RuntimeError("boom AKIATESTKEY123 s3secretvalue")

        store = GalleryStore(endpoint="http://x", bucket="b", access_key="AKIATESTKEY123",
                             secret_key="s3secretvalue", client=BoomClient())
        with self.assertRaises(StoreError) as ctx:
            store.put_bytes("k", b"x")
        self.assertNotIn("AKIATESTKEY123", str(ctx.exception))
        self.assertNotIn("s3secretvalue", str(ctx.exception))


class BasePathHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.studio = server.Studio(store=Path(cls.tmp.name), public_url="https://kinoproof.vercel.app/studio",
                                   dev_login=True, dev_key=KEY, import_examples=False, workers=0)
        cls.httpd = server.StudioHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.studio = cls.studio
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def request(self, path, method="GET", body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        hdrs = {"Content-Type": "application/json"} if isinstance(body, dict) else {}
        hdrs.update(headers or {})
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        out = (resp.status, dict(resp.getheaders()), raw)
        conn.close()
        return out

    def test_base_path_routes_assets_cookie_and_oauth_redirect(self):
        status, _, raw = self.request("/studio/api/health")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["base_path"], "/studio")
        self.assertEqual(data["mode"], "runner")
        status, _, raw = self.request("/studio/")
        self.assertEqual(status, 200)
        html = raw.decode()
        self.assertIn('<meta name="kp-base" content="/studio">', html)
        self.assertIn('/studio/assets/app.js', html)
        self.assertIn('/studio/assets/styles.css', html)
        self.assertIn('/studio/favicon.svg', html)
        status, headers, _ = self.request("/studio/assets/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        status, headers, _ = self.request("/studio/api/auth/login")
        self.assertEqual(status, 302)
        loc = urllib.parse.urlsplit(headers["Location"])
        q = urllib.parse.parse_qs(loc.query)
        self.assertEqual(q["redirect_uri"], ["https://kinoproof.vercel.app/studio/api/auth/callback"])
        status, headers, _ = self.request("/studio/api/auth/callback?code=x&state=bad")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "/studio/?auth=failed")
        status, headers, _ = self.request("/studio/api/auth/dev", method="POST")
        self.assertEqual(status, 200)
        self.assertIn("Path=/studio", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("Secure", headers["Set-Cookie"])
        # The same routes work without the prefix, as the Vercel rewrite strips it.
        status, _, raw = self.request("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["base_path"], "/studio")
        # Redirect URI with no public URL still carries the base path.
        fallback = server.Studio(store=Path(self.tmp.name) / "fallback", base_path="/studio",
                                 import_examples=False, workers=0)
        self.assertEqual(fallback.redirect_uri("kinoproof-origin.example"),
                         "http://kinoproof-origin.example/studio/api/auth/callback")


if __name__ == "__main__":
    unittest.main()
