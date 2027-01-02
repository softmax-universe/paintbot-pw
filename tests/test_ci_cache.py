"""Regression checks for per-command caches and parallel shard scheduling (no Nim needed)."""
import contextlib
import io
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import run_ci_shard as runner


class ShardTests(unittest.TestCase):
    def command(self, index, text=None, cwd="", serial=False):
        return runner.Command(index, index + 1, text or f"command-{index}", cwd, False, serial)

    def test_cache_disabled_without_root(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(runner.command_env(self.command(0), []))

    def test_cache_key_includes_flags_and_cwd(self):
        commands = [self.command(0, "nim r test.nim"),
                    self.command(1, "nim r -d:debug test.nim"),
                    self.command(2, "nim r test.nim", "examples")]
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"CI_NIMCACHE_ROOT": root}):
            envs = [runner.command_env(c, []) for c in commands]
            self.assertEqual(len({e["CI_COMMAND_NIMCACHE"] for e in envs}), 3)
            for env in envs:
                self.assertEqual(env["XDG_CACHE_HOME"], env["CI_COMMAND_NIMCACHE"])
                self.assertTrue(Path(env["CI_COMMAND_NIMCACHE"]).is_absolute())
                self.assertEqual(env.get("USERPROFILE"), os.environ.get("USERPROFILE"))
                self.assertEqual(env.get("HOME"), os.environ.get("HOME"))
            self.assertEqual(envs[0], runner.command_env(commands[0], []))

    def test_windows_config_consumes_cache_without_changing_home(self):
        config = (runner.ROOT / "config.nims").read_text()
        self.assertIn('when defined(windows):\n  let ciCache = getEnv("CI_COMMAND_NIMCACHE")', config)
        self.assertIn('switch("nimcache", ciCache / "$projectname")', config)

    def test_parallel_commands_serial_barrier_and_failure_collection(self):
        # Barrier requires two actual workers: a silent fallback to serial would fail.
        commands = [self.command(0), self.command(1), self.command(2, serial=True)]
        barrier = threading.Barrier(2, timeout=5)
        finished = []
        def run(c, label, capture):
            if c.serial:
                self.assertCountEqual(finished, [0, 1])
                self.assertFalse(capture)
            else:
                barrier.wait()
                finished.append(c.index)
                self.assertTrue(capture)
            return ("FAIL(1)" if c.index == 0 else "ok"), 0.0, "output\n"
        with patch.dict(os.environ, {"CI_NIMCACHE_ROOT": "cache"}), \
                patch.object(runner, "run_one", side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(runner.run_shard(commands, 0, 1, {}, jobs=2))
        self.assertIn("3 commands, 1 failed", output.getvalue())

    def test_no_cache_falls_back_to_serial(self):
        captures = []
        def run(c, label, capture):
            captures.append(capture)
            return "ok", 0.0, None
        with patch.dict(os.environ, {}, clear=True), patch.object(runner, "run_one", side_effect=run), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(runner.run_shard([self.command(0), self.command(1)], 0, 1, {}, jobs=2))
        self.assertEqual(captures, [False, False])

    def test_windows_duration_overlay(self):
        import json
        windows = json.loads((runner.ROOT / "tests/ci_windows_durations.json").read_text())["seconds"]
        self.assertGreater(len(windows), 100)
        with patch.object(runner.os, "name", "nt"):
            durations = runner.load_durations()
        for command, seconds in windows.items():
            self.assertEqual(command, command.strip())
            self.assertEqual(durations[command], seconds)

    def test_manifest_still_assigns_every_command_once(self):
        commands = runner.load_manifest()
        for count in (4, 8):
            bins, _ = runner.plan(commands, count, runner.load_durations())
            self.assertEqual(sorted(c.index for b in bins for c in b), list(range(len(commands))))


if __name__ == "__main__":
    unittest.main()
