"""Ensure timer cleanup keeps the same latest screen as the dashboard."""

import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
prune = runpy.run_path(str(ROOT / "infra/prune-recordings.py"))["prune"]
read = runpy.run_path(str(ROOT / "dashboard/mirror.py"))["read_recording"]
TEAM = "demo-aaaaaaaa-team-1-bbbbbbbb-r123456abcdef"
NOW = 200 * 10**9


class RetentionTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def recording(self, suffix, stamp):
        path = self.folder / f"{TEAM}.guac{suffix}"
        path.write_bytes(b"fixture")
        os.utime(path, (stamp, stamp))
        return path

    def test_same_timestamp_does_not_change_dashboard_selection(self):
        # Reuse of the base filename can give it a higher inode than an existing suffix.
        first, second = self.recording(".1", 1), self.recording(".2", 1)
        lower, higher = sorted((first, second), key=lambda path: path.stat().st_ino)
        higher.rename(self.folder / f"{TEAM}.guac")
        before = read(self.folder, TEAM)["token"]
        prune(self.folder, NOW)
        self.assertEqual(read(self.folder, TEAM)["token"], before)
        self.assertEqual(list(self.folder.iterdir()), [lower])

    def test_recent_files_and_other_slots_survive(self):
        old = self.recording(".3", 10)
        recent = self.recording(".1", 150)
        latest = self.recording("", 151)
        other = self.folder / latest.name.replace("team-1", "team-2")
        other.write_bytes(b"other")
        os.utime(other, (1, 1))
        link = self.folder / (latest.name + ".4")
        link.symlink_to(other)
        prune(self.folder, NOW)
        self.assertFalse(old.exists())
        self.assertEqual(set(self.folder.iterdir()), {other, recent, latest, link})

    def test_replaced_path_is_left_alone_after_lock(self):
        old = self.recording("", 1)
        self.recording(".1", 2)

        def replace_after_open(*args):
            old.unlink()
            old.write_bytes(b"replacement")

        with patch("fcntl.lockf", side_effect=replace_after_open):
            prune(self.folder, NOW)
        self.assertEqual(old.read_bytes(), b"replacement")
