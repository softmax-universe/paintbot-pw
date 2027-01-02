"""Offline fault-injection regressions for the CI-only Nimby wrapper."""
import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path

import install_ci_dependencies as setup


class DependencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.quarantine = self.root / "quarantine"
        self.quarantine.mkdir()

    def retry(self, run):
        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()):
            code = setup.retry(["nimby", "sync", "polyworld/nimby.lock"], self.root,
                               self.home, {"mummy"}, self.quarantine, run=run, sleep=sleeps.append)
        return code, sleeps

    def test_transient_index_failure_clears_stale_lock_and_partial_index(self):
        calls = []
        def run(*args, **kwargs):
            self.assertEqual(kwargs["env"]["NIMBY_HOME"], str(self.home))
            lock = self.home / "nimbylock"
            self.assertFalse(lock.exists())
            calls.append(1)
            if len(calls) == 1:
                lock.mkdir()
                (self.home / "pkgs" / "packages").mkdir(parents=True)
                return subprocess.CompletedProcess(args, 1, "index clone failed\n")
            self.assertFalse((self.home / "pkgs" / "packages").exists())
            return subprocess.CompletedProcess(args, 0, "ok\n")
        self.assertEqual(self.retry(run), (0, [10]))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(list(self.quarantine.iterdir())), 1)

    def test_failed_new_partial_checkout_is_quarantined_not_reset(self):
        calls = []
        def run(*args, **kwargs):
            calls.append(1)
            path = self.root / "mummy"
            if len(calls) == 1:
                path.mkdir()
                # A no-checkout clone can have tracked deletions after fetch failure.
                (path / "partial").write_text("preserve me")
                (self.home / "nimbylock").mkdir()
                return subprocess.CompletedProcess(args, 7,
                    'error running command `git -C mummy fetch --depth 1 origin deadbeef`\n')
            self.assertFalse(path.exists())
            self.assertFalse((self.home / "nimbylock").exists())
            return subprocess.CompletedProcess(args, 0, "ok\n")
        self.assertEqual(self.retry(run), (0, [10]))
        saved = list(self.quarantine.iterdir())
        self.assertEqual((saved[0] / "partial").read_text(), "preserve me")

    def test_only_identified_eligible_dependency_is_moved(self):
        for name in ("mummy", "other", "preexisting"):
            (self.root / name).mkdir()
            (self.root / name / "work").write_text("modified")
        output = ('git -C preexisting checkout bad\n'
                  'git -C ../other fetch bad\n'
                  'Package mummy repo exists and has changes.\n')
        setup.recover(self.root, self.home, output, {"mummy"}, self.quarantine)
        for name in ("mummy", "other", "preexisting"):
            self.assertEqual((self.root / name / "work").read_text(), "modified")
        self.assertEqual(list(self.quarantine.iterdir()), [])

    def test_checkout_failure_is_identified(self):
        (self.root / "mummy").mkdir()
        setup.recover(self.root, self.home, 'git -C mummy checkout deadbeef',
                      {"mummy"}, self.quarantine)
        self.assertFalse((self.root / "mummy").exists())

    def test_persistent_failure_propagates_third_exit_and_bounded_backoff(self):
        calls = []
        def run(*args, **kwargs):
            calls.append(1)
            (self.home / "nimbylock").mkdir()
            return subprocess.CompletedProcess(args, 23, "persistent failure\n")
        self.assertEqual(self.retry(run), (23, [10, 20]))
        self.assertEqual(len(calls), 3)

    def test_nonempty_lock_is_not_deleted(self):
        lock = self.home / "nimbylock"
        lock.mkdir()
        (lock / "unknown").write_text("keep")
        with self.assertRaises(OSError):
            setup.recover(self.root, self.home, "", set(), self.quarantine)
        self.assertEqual((lock / "unknown").read_text(), "keep")

    def test_complete_index_is_preserved(self):
        index = self.home / "pkgs" / "packages"
        index.mkdir(parents=True)
        (index / "packages.json").write_text("[]")
        setup.recover(self.root, self.home, "", set(), self.quarantine)
        self.assertTrue((index / "packages.json").is_file())


if __name__ == "__main__":
    unittest.main()
