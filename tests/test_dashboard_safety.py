"""Regression checks at the dashboard HTTP, host socket, and recording boundaries."""

from http.client import HTTPMessage
from io import BytesIO
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "dashboard"), *sys.path]):
    host = runpy.run_path(str(ROOT / "dashboard/host.py"))["handle"]
server = runpy.run_path(str(ROOT / "dashboard/server.py"))
read_recording = host.__globals__["read_recording"]


class DashboardHTTPTest(unittest.TestCase):
    def setUp(self):
        self.app = server["Dashboard"](b"fixture-password")
        request = self.request = object.__new__(server["Request"])
        request.server = SimpleNamespace(host_header="dashboard.example.test",
                                         origin="https://dashboard.example.test",
                                         tailscale_login=None, dashboard=self.app)
        request.headers = HTTPMessage()
        request.headers["Host"] = request.server.host_header
        request.headers["Origin"] = request.server.origin
        request.headers["Content-Type"] = "application/json; charset=utf-8"
        data = json.dumps({"password": "fixture-password"}).encode()
        request.headers["Content-Length"] = str(len(data))
        request.rfile = BytesIO(data)
        request.path = "/api/login"
        request.respond = Mock()

    def test_valid_login_uses_secure_cookie(self):
        self.request.do_POST()
        self.assertEqual(self.request.respond.call_args.args[0], 200)
        cookie = self.request.respond.call_args.kwargs["cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Secure", cookie)

    def test_ambiguous_request_metadata_is_rejected_before_login(self):
        for name, value, expected in (("Host", "other.example.test", 421),
                                      ("Origin", "https://other.example.test", 403),
                                      ("Content-Length", "1", 400),
                                      ("Content-Type", "text/plain", 400),
                                      ("Transfer-Encoding", "chunked", 400)):
            with self.subTest(header=name):
                headers = self.request.headers
                original = headers.get(name)
                headers[name] = value
                self.request.rfile.seek(0)
                self.request.do_POST()
                del headers[name]
                if original:
                    headers[name] = original
                self.assertEqual(self.request.respond.call_args.args[0], expected)
        self.assertFalse(self.app.sessions)

    def test_duplicate_csrf_header_does_not_end_session(self):
        key, token = self.app.login("fixture-password")
        self.request.path = "/api/logout"
        self.request.headers["Cookie"] = f"workshop_session={key}"
        self.request.headers["X-CSRF-Token"] = token
        self.request.headers["X-CSRF-Token"] = "other"
        self.request.do_POST()
        self.assertEqual(self.request.respond.call_args.args[0], 403)
        self.assertEqual(self.app.session(key), token)

    def test_bad_host_reply_marks_job_failed(self):
        with patch.object(server["socket"], "socket") as client:
            stream = client.return_value.__enter__.return_value.makefile.return_value.__enter__.return_value
            for reply in (b"", b"[]\n", b'{"error":false}\n', b'{}'):
                with self.subTest(reply=reply):
                    stream.readline.return_value = reply
                    self.app.run_action({"action": "add"})
                    self.assertEqual(self.app.job["state"], "failed")
                    self.assertIn("did not report", self.app.job["error"])


class DashboardHostTest(unittest.TestCase):
    def test_outage_is_shared_across_polls_for_one_cache_interval(self):
        cached = host.__globals__["cached_active_logins"]
        login = "demo-aaaaaaaa-team-1-aaaaaaaa"
        probe = Mock(side_effect=[subprocess.TimeoutExpired("docker", 3), {login}, set()])
        with TemporaryDirectory() as tmp, patch.dict(host.__globals__, {
            "SESSION_CACHE": Path(tmp) / "status", "active_logins": probe,
            "time": SimpleNamespace(monotonic=lambda: now),
        }):
            now = 10
            for _ in range(3):
                with self.assertRaises((RuntimeError, subprocess.TimeoutExpired)):
                    cached("event")
            self.assertEqual(probe.call_count, 1)
            now += 2
            self.assertEqual(cached("event"), {login})
            self.assertEqual(cached("event"), {login})
            self.assertEqual(cached("new-event"), set())
            self.assertEqual(probe.call_count, 3)

    def test_unusable_snapshot_is_refreshed(self):
        cached = host.__globals__["cached_active_logins"]
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "status"
            with patch.dict(host.__globals__, {"SESSION_CACHE": path, "active_logins": set}):
                for snapshot in ([], {"event": "event"}, {"key": "event", "time": None}):
                    with self.subTest(snapshot=snapshot):
                        path.write_text(json.dumps(snapshot))
                        self.assertEqual(cached("event"), set())

    def test_changed_vm_is_rechecked_after_credential_probes(self):
        username = "demo-aaaaaaaa-team-1-aaaaaaaa"
        team = {"login": username, "ready": True, "password": "fixture"}
        states = [{"teams": [{**team, "screen_generation": generation}]} for generation in ("a", "b")]
        with patch.dict(host.__globals__, {
            "event_state": Mock(side_effect=states),
            "guest_statuses": lambda _: {"ws-team-1": "Running"}, "active_logins": set,
        }):
            with self.assertRaisesRegex(ValueError, "team changed"):
                host({"op": "credentials", "slot": 1, "username": username})

    def test_credentials_identify_the_checked_vm_generation(self):
        username = "demo-aaaaaaaa-team-1-aaaaaaaa"
        team = {"login": username, "ready": True, "password": "fixture", "screen_generation": "b"}
        with patch.dict(host.__globals__, {
            "event_state": lambda: {"teams": [team]},
            "guest_statuses": lambda _: {"ws-team-1": "Running"}, "active_logins": set,
        }):
            result = host({"op": "credentials", "slot": 1, "username": username})
            self.assertEqual(result["generation"], "b")

    def test_storage_warning_matches_guacd_pause_at_exact_reserve(self):
        storage = SimpleNamespace(f_bavail=4096, f_frsize=4096)
        with TemporaryDirectory() as tmp, patch.object(read_recording.__globals__["os"], "statvfs",
                                                      return_value=storage):
            self.assertTrue(read_recording(Path(tmp), "team-a")["storageLow"])

    def test_screen_polls_share_only_valid_volume_lookups(self):
        username = "demo-aaaaaaaa-team-1-aaaaaaaa"
        request = {"op": "screen", "slot": 1, "username": username}
        now = 10
        with TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve() / "workshop_screens" / "_data"
            directory.mkdir(parents=True)
            inspect = Mock(side_effect=["", "relative", str(directory), str(directory)])
            with patch.dict(host.__globals__, {
                "VOLUME_CACHE": Path(tmp) / "volume", "run": inspect,
                "time": SimpleNamespace(monotonic=lambda: now),
                "event_state": lambda: {"teams": [{"login": username}]},
            }):
                for _ in range(2):
                    with self.assertRaises(RuntimeError):
                        host(request)
                for _ in range(4):
                    self.assertIsNone(host(request)["token"])
                self.assertEqual(inspect.call_count, 3)
                now += 2
                host(request)
                self.assertEqual(inspect.call_count, 4)
