"""Regression tests for the CI test-file inventory gate (no Nim compiler needed)."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from run_ci_shard import Command, check_coverage, load_manifest


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "tests").mkdir()
        self.write("ci_exclusions.json", "{}")
        self.commands = [Command(0, 1, "nim r tests/tests.nim", "", False)]

    def write(self, name, source):
        (self.root / "tests" / name).write_text(source, encoding="utf-8")

    def check(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return check_coverage(self.commands, self.root)

    def test_transitive_multiline_and_bracket_imports(self):
        self.write("tests.nim", "import\n  helper,\n  ./[test_b, test_c]\n")
        self.write("helper.nim", "import test_a # a real import\n")
        for name in ("a", "b", "c"):
            self.write(f"test_{name}.nim", "discard\n")
        self.assertTrue(self.check())

    def test_unlisted_file_fails_even_if_mentioned_in_comment(self):
        self.write("tests.nim", "# import test_new\n")
        self.write("test_new.nim", "discard\n")
        self.assertFalse(self.check())

    def test_direct_command_with_flags_and_working_directory(self):
        self.write("test_new.nim", "discard\n")
        self.commands = [Command(0, 1, "nim r -d:headless test_new.nim", "tests", False)]
        self.assertTrue(self.check())

    def test_import_cycle_does_not_hide_an_orphan(self):
        self.write("tests.nim", "import helper\n")
        self.write("helper.nim", "import tests\n")
        self.write("test_orphan.nim", "discard\n")
        self.assertFalse(self.check())

    def test_compile_only_does_not_count_as_running(self):
        self.write("test_new.nim", "discard\n")
        self.commands = [Command(0, 1, "nim c tests/test_new.nim", "", False)]
        self.assertFalse(self.check())

    def test_exclusions_need_reasons_and_must_not_be_stale_or_covered(self):
        self.write("tests.nim", "discard\n")
        self.write("test_assets.nim", "discard\n")
        self.write("ci_exclusions.json", json.dumps({"tests/test_assets.nim": "External assets"}))
        self.assertTrue(self.check())
        self.write("ci_exclusions.json", json.dumps({"tests/test_assets.nim": " "}))
        self.assertFalse(self.check())
        self.write("ci_exclusions.json", json.dumps({"tests/test_gone.nim": "External assets"}))
        self.assertFalse(self.check())
        self.write("ci_exclusions.json", json.dumps({"tests/test_assets.nim": "External assets"}))
        self.write("tests.nim", "import test_assets\n")
        self.assertFalse(self.check())

    def test_repository_inventory(self):
        self.assertTrue(check_coverage(load_manifest()))


if __name__ == "__main__":
    unittest.main()
