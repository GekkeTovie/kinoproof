"""Unit and HTTP tests for KinoProof Studio (stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studio import examples, server  # noqa: E402

KEY = "sk_dev_secret_1234567890abcdef"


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
        self.assertEqual(len([r for r in runs if r["example"]]), 2)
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


if __name__ == "__main__":
    unittest.main()
