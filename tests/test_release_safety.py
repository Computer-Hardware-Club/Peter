"""Local release checks. No Docker, Incus, or systemd changes."""
import fcntl
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PREPARE = runpy.run_path(str(ROOT / "infra/prepare-release.py"))


class InstallerSafetyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)

    def run_builder_guard(self, inherited=None):
        # Run just the lock/event checks with a portable flock stand-in on macOS.
        builder = (ROOT / "build-template.sh").read_text()
        guard = builder.split("guest_assets=", 1)[1].split("\nfi\n", 1)[1].split("incus=(", 1)[0]
        guard = guard.replace("/var/lib/workshop", "$state")
        script = """
set -eu
state=$1
if [[ -n ${2:-} ]]; then exec 9>&"$2"; fi
flock() {
    python3 -c 'import fcntl, sys
try:
    fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)' "$2"
}
""" + guard
        fds = () if inherited is None else (inherited.fileno(),)
        return subprocess.run(["bash", "-c", script, "builder", str(self.state), *map(str, fds)],
                              pass_fds=fds, text=True, capture_output=True)

    def test_installer_can_build_without_releasing_its_lock(self):
        with (self.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_builder_guard(lock)
            self.assertEqual(result.returncode, 0, result.stderr)
            with (self.state / "other").open("a") as other:
                result = self.run_builder_guard(other)
                self.assertIn("Another workshop command", result.stderr)
            self.assertIn("Another workshop command", self.run_builder_guard().stderr)
        self.assertEqual(self.run_builder_guard().returncode, 0)
        (self.state / "event.json").touch()
        self.assertIn("Destroy the active event", self.run_builder_guard().stderr)

    def test_rollback_checks_saved_release_before_stopping_portal(self):
        installer = (ROOT / "install.sh").read_text()
        rollback = installer.split("if [[ $mode == --rollback-portal ]]; then\n", 1)[1].split("\nfi\n", 1)[0]
        script = """
set -eu
previous=$1
unavailable=$2
docker() { [[ "$*" == 'image inspect '* && $unavailable != image ]]; }
compose_at() { [[ "$*" == "$previous config --quiet" && $unavailable != compose ]]; }
nft() { [[ "$*" == "-c -f $previous/infra/firewall.nft" && $unavailable != firewall ]]; }
stop_portal() { exit 73; }
""" + rollback
        (self.state / ".guacd-image").write_text("sha256:" + "a" * 64 + " peter-guacd:test\n")
        for failed in ("image", "compose", "firewall", "none"):
            with self.subTest(failed=failed):
                result = subprocess.run(["bash", "-c", script, "rollback", str(self.state), failed],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 73 if failed == "none" else 1, result.stderr)

    def release_trees(self):
        release, base, candidate = (self.state / folder for folder in ("new", "base", "active"))
        for tree in (release, base, candidate):
            (tree / "portal-reset").mkdir(parents=True)
            for filename in PREPARE["EXTENSION"]:
                (tree / "portal-reset" / filename).write_text("extension\n")
            (tree / "workshop").write_text("new\n" if tree == release else "old\n")
            (tree / "workshop").chmod(0o755)
        return release, base, candidate

    def test_missing_jar_still_checks_symlinked_extension_sources(self):
        release, base, candidate = self.release_trees()
        asset = candidate / "portal-reset/reset.js"
        asset.unlink()
        asset.symlink_to(base / "portal-reset/reset.js")
        with self.assertRaisesRegex(SystemExit, "symlinked extension source reset.js"):
            PREPARE["prepare"](release, base, candidate)
        self.assertFalse((candidate / PREPARE["JAR"]).exists())

    def test_update_preserves_restricted_site_permissions(self):
        release, base, candidate = self.release_trees()
        candidate.chmod(0o750)
        (candidate / "workshop").chmod(0o750)
        PREPARE["prepare"](release, base, candidate)
        self.assertEqual((candidate / "workshop").read_text(), "new\n")
        self.assertEqual((candidate / "workshop").stat().st_mode & 0o777, 0o750)
        self.assertEqual(candidate.stat().st_mode & 0o777, 0o750)
