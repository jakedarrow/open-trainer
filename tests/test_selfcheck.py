"""Tests for `trainer selfcheck` and unconfigured ops metadata."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import psycopg2

from trainer import migrate, trainer_operations
from trainer.commands import selfcheck


class SelfcheckTest(unittest.TestCase):
    def test_offline_selfcheck_passes_with_valid_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "trainer.toml"
            cfg.write_text('schema = 1\n\n[athlete]\nid = "alex"\n', encoding="utf-8")
            with patch.dict("os.environ", {"TRAINER_CONFIG": str(cfg)}, clear=True):
                ok, report = selfcheck.run_selfcheck(offline=True)
        self.assertTrue(ok)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["checks"]["imports"]["status"], "ok")
        self.assertEqual(report["checks"]["settings"]["status"], "ok")
        self.assertEqual(report["checks"]["database"]["status"], "skipped")

    def test_selfcheck_fails_when_settings_are_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "trainer.toml"
            cfg.write_text("schema = 99\n", encoding="utf-8")
            with patch.dict("os.environ", {"TRAINER_CONFIG": str(cfg)}, clear=True):
                ok, report = selfcheck.run_selfcheck(offline=True)
        self.assertFalse(ok)
        self.assertEqual(report["checks"]["settings"]["status"], "failed")

    def test_online_selfcheck_verifies_database_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "trainer.toml"
            cfg.write_text('schema = 1\n\n[athlete]\nid = "alex"\n', encoding="utf-8")
            env = {
                "TRAINER_CONFIG": str(cfg),
                "DATABASE_URL": "postgresql://user:secret@example.invalid/db",
            }
            fake_db = MagicMock()
            with (
                patch.dict("os.environ", env, clear=True),
                patch("trainer.db.Database", return_value=fake_db),
                patch("trainer.migrate.check") as check,
            ):
                ok, report = selfcheck.run_selfcheck(offline=False)
                self.assertTrue(ok)
                self.assertEqual(report["checks"]["database"]["status"], "ok")
                check.assert_called_once_with(fake_db)
                fake_db.close.assert_called_once()

    def test_online_selfcheck_hides_database_credentials_on_driver_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "trainer.toml"
            cfg.write_text('schema = 1\n\n[athlete]\nid = "alex"\n', encoding="utf-8")
            env = {
                "TRAINER_CONFIG": str(cfg),
                "DATABASE_URL": "postgresql://user:supersecret@db.example.invalid/db",
            }
            with (
                patch.dict("os.environ", env, clear=True),
                patch("trainer.db.Database", return_value=MagicMock()),
                patch(
                    "trainer.migrate.check",
                    side_effect=psycopg2.OperationalError("supersecret db.example.com"),
                ),
            ):
                ok, report = selfcheck.run_selfcheck(offline=False)
        self.assertFalse(ok)
        serialized = json.dumps(report)
        self.assertNotIn("supersecret", serialized)
        self.assertNotIn("db.example.com", serialized)

    def test_online_selfcheck_reports_schema_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "trainer.toml"
            cfg.write_text('schema = 1\n\n[athlete]\nid = "alex"\n', encoding="utf-8")
            env = {"TRAINER_CONFIG": str(cfg), "DATABASE_URL": "postgresql://local/db"}
            with (
                patch.dict("os.environ", env, clear=True),
                patch("trainer.db.Database", return_value=MagicMock()),
                patch(
                    "trainer.migrate.check",
                    side_effect=migrate.SchemaError("missing 010"),
                ),
            ):
                ok, report = selfcheck.run_selfcheck(offline=False)
        self.assertFalse(ok)
        self.assertIn("missing 010", report["checks"]["database"]["error"])

    def test_cli_exit_code_matches_result(self):
        out = io.StringIO()
        with (
            patch(
                "trainer.commands.selfcheck.run_selfcheck",
                return_value=(True, {"status": "ok", "checks": {}}),
            ),
            contextlib.redirect_stdout(out),
        ):
            code = selfcheck.main(["--offline"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "ok")


class OpsSettingsTest(unittest.TestCase):
    def test_collect_ops_returns_not_configured_without_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "trainer.toml"
            cfg.write_text('schema = 1\n\n[athlete]\nid = "alex"\n', encoding="utf-8")
            with patch.dict("os.environ", {"TRAINER_CONFIG": str(cfg)}, clear=True):
                result = trainer_operations.collect_ops(enabled=True)
        self.assertEqual(result["github"]["status"], "not_configured")
        self.assertEqual(result["upload_health"]["status"], "not_configured")


if __name__ == "__main__":
    unittest.main()
