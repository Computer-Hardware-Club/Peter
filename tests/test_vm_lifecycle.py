from copy import deepcopy
import json
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


workshop = runpy.run_path(str(Path(__file__).resolve().parents[1] / "workshop"))
reset = workshop["reset"]


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.team = {"login": "demo-aaaaaaaa-team-1-aaaaaaaa", "portal_login": "1",
                     "password": "old-password", "ready": True}
        self.event = {"name": "demo", "run": "a" * 16, "image": "b" * 64, "teams": [self.team]}
        self.saved = []
        self.stubs = {
            "check_host": Mock(),
            "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: TemporaryDirectory()),
            "guests": lambda: {"ws-team-1": {"config": {"user.workshop.run": "a" * 16}}},
            "networks": lambda: {"wks1": {"config": {"user.workshop.run": "a" * 16}}},
            "save": lambda event: self.saved.append(deepcopy(event)),
            "incus": Mock(return_value=json.dumps([{"type": "virtual-machine", "fingerprint": "b" * 64}])),
            "revoke_access": Mock(),
            "remove_guest": Mock(),
            "set_reset_status": Mock(return_value="42"),
        }

    def test_missing_pinned_image_preserves_guest_and_access(self):
        self.stubs["incus"].return_value = json.dumps([{"type": "virtual-machine", "fingerprint": "c" * 64}])
        self.stubs["run"] = Mock(side_effect=RuntimeError("Unexpected VM provisioning"))
        original = deepcopy(self.event)
        with patch.dict(reset.__globals__, self.stubs):
            with self.assertRaisesRegex(RuntimeError, "pinned image"):
                reset(self.event, 1, keep_password=False)
        self.assertEqual(self.event, original)
        self.assertEqual(self.saved, [])
        for name in ("remove_guest", "revoke_access", "set_reset_status"):
            self.stubs[name].assert_not_called()

    def test_add_requires_the_pinned_vm_image_before_reserving_a_slot(self):
        self.stubs["incus"].return_value = json.dumps([{"type": "container", "fingerprint": self.event["image"]}])
        with patch.dict(reset.__globals__, self.stubs):
            with self.assertRaisesRegex(RuntimeError, "pinned image"):
                workshop["add_team"](self.event)
        self.assertEqual(self.event["teams"], [self.team])
        self.assertEqual(self.saved, [])

    def test_retry_after_failed_rotation_does_not_retain_old_password(self):
        def keygen(*args):
            private = Path(args[-1])
            private.write_text("private")
            private.with_suffix(".pub").write_text("public")

        self.stubs["revoke_access"].side_effect = [RuntimeError("Portal offline"), None]
        self.stubs.update({
            "run": keygen,
            "create_guest": Mock(),
            "wait_for_ssh": Mock(return_value="host"),
            "grant_access": Mock(),
        })
        with patch.dict(reset.__globals__, self.stubs):
            with self.assertRaisesRegex(RuntimeError, "Could not prepare"):
                reset(self.event, 1, keep_password=False)
            # A later dashboard retry uses the default keep-password mode.
            retry = deepcopy(self.saved[-1])
            password = retry["teams"][0]["password"]
            self.assertNotEqual(password, "old-password")
            reset(retry, 1)
            self.assertEqual(self.stubs["revoke_access"].call_count, 2)
            self.assertFalse(self.stubs["grant_access"].call_args.args[-1])
            self.assertTrue(self.saved[-1]["teams"][0]["ready"])
            self.assertEqual(self.saved[-1]["teams"][0]["password"], password)
            # Once committed, further resets should preserve the new account.
            reset(deepcopy(self.saved[-1]), 1)
            self.assertTrue(self.stubs["grant_access"].call_args.args[-1])

    def test_volume_lookup_failure_leaves_cleanup_retryable(self):
        self.stubs["db"] = Mock()
        for replies in ([], ["workshop_recordings"], ["workshop_screens"]):
            with self.subTest(replies=replies):
                self.stubs["run"] = Mock(side_effect=[*replies, subprocess.CalledProcessError(1, "docker")])
                with patch.dict(reset.__globals__, self.stubs):
                    with self.assertRaises(subprocess.CalledProcessError):
                        workshop["remove_teams"](deepcopy(self.event), [1])
                self.assertEqual(self.saved[-1]["teams"][0]["login"], self.team["login"])
                self.assertFalse(self.saved[-1]["teams"][0]["ready"])

    def test_cleanup_skips_absent_legacy_volume_and_preserves_other_teams(self):
        with TemporaryDirectory() as tmp:
            recording = Path(tmp) / (self.team["login"] + "-r123456abcdef.guac.1")
            other = Path(tmp) / "other-team.guac"
            recording.touch()
            other.touch()

            def docker(*args, **kwargs):
                if args[:3] == ("docker", "volume", "ls"):
                    return "workshop_screens\nother"
                self.assertEqual(args[-1], "workshop_screens")
                return tmp

            with patch.dict(reset.__globals__, {"run": docker}):
                workshop["clear_recordings"]([self.team])
            self.assertFalse(recording.exists())
            self.assertTrue(other.exists())

    def test_cleanup_rejects_invalid_directory_before_scanning(self):
        for path in ("", "/", "relative/path"):
            with self.subTest(path=path), patch.dict(reset.__globals__, {
                "run": Mock(side_effect=["workshop_screens", path]),
            }), patch.object(Path, "iterdir", return_value=[]) as scan:
                with self.assertRaisesRegex(RuntimeError, "mountpoint"):
                    workshop["clear_recordings"]([self.team])
                scan.assert_not_called()
