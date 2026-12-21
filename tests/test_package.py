"""Tests for the installable package and `trainer` CLI."""

import contextlib
import io
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from trainer import cli, db, exercise_library, settings

ROOT = Path(__file__).resolve().parents[1]


class CommandTest(unittest.TestCase):
    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_help_lists_every_command_and_an_unknown_one_fails(self):
        code, out, _ = self.call("--help")
        self.assertEqual(code, 0)
        for name in cli.COMMANDS:
            self.assertIn(name, out)
        for argv in ((), ("nope",)):
            code, out, err = self.call(*argv)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("usage: trainer", err)

    def test_the_command_gets_its_arguments_and_returns_its_exit_code(self):
        seen = []

        def fake_main():
            seen.extend(sys.argv)
            return 7

        with (
            patch.object(sys, "argv", ["trainer"]),
            patch("trainer.commands.query.main", fake_main),
        ):
            self.assertEqual(cli.main(["query", "plan"]), 7)
        self.assertEqual(seen, ["trainer query", "plan"])

    def test_a_missing_setting_is_one_line_not_a_traceback(self):
        problem = settings.SettingsError("missing setting 'athlete.id'")
        with (
            patch.object(sys, "argv", ["trainer"]),
            patch("trainer.commands.query.main", side_effect=problem),
        ):
            code, _, err = self.call("query", "goals")
        self.assertEqual((code, err), (2, "trainer: missing setting 'athlete.id'\n"))

    def test_asking_ingest_for_help_never_starts_an_import(self):
        with patch("trainer.cloud_ingestion.main") as job:
            self.assertEqual(self.call("ingest", "--help")[0], 0)
            self.assertEqual(self.call("ingest", "--dry-run")[0], 2)
        job.assert_not_called()

    def test_the_pi_check_has_help_but_still_takes_its_job(self):
        with patch("trainer.commands.pi_recently_ran.main", return_value=1) as check:
            code, out, _ = self.call("pi-recently-ran", "--help")
            self.assertEqual(code, 0)
            self.assertIn("checkins|ingestion", out)
            check.assert_not_called()
            with patch.object(sys, "argv", ["trainer"]):
                self.assertEqual(cli.main(["pi-recently-ran", "checkins"]), 1)
            check.assert_called_once()


class PackageTest(unittest.TestCase):
    def test_runtime_files_are_inside_the_package_and_declared(self):
        package = Path(db.__file__).parent
        self.assertTrue(exercise_library.load())
        self.assertTrue(exercise_library.HEVY_TITLES_PATH.is_file())
        self.assertTrue(list((package / "migrations").glob("*.sql")))
        patterns = self.pyproject()["tool"]["setuptools"]["package-data"]["trainer"]
        declared = {p for pattern in patterns for p in package.glob(pattern)}
        shipped = {
            p
            for p in package.rglob("*")
            if p.is_file() and p.suffix not in (".py", ".pyc")
        }
        self.assertEqual(shipped - declared, set())

    def pyproject(self):
        return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


class PrivateFolderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def test_only_a_source_checkout_counts_as_one(self):
        self.assertEqual(settings.CHECKOUT_DIR, ROOT)
        installed = self.dir / "lib/python3.12/site-packages/trainer/settings.py"
        self.assertIsNone(settings._checkout_dir(installed))
        self.assertIsNone(settings._checkout_dir(self.dir / "src/trainer/settings.py"))

    def test_private_files_sit_next_to_the_settings_then_the_checkout(self):
        (self.dir / "trainer.toml").write_text("schema = 1\n")
        named = {"TRAINER_CONFIG": str(self.dir / "trainer.toml")}
        other = self.dir / "elsewhere"
        self.assertEqual(settings.home_dir(named, cwd=other), self.dir)
        missing = {"TRAINER_CONFIG": str(self.dir / "missing.toml")}
        self.assertEqual(settings.home_dir(missing, cwd=other), ROOT)
        with patch.object(settings, "CHECKOUT_DIR", None):
            self.assertEqual(settings.home_dir({}, cwd=other), other)


if __name__ == "__main__":
    unittest.main()
