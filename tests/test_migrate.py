"""Tests for the migration runner, squashed baseline and version window."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import uuid

from trainer import migrate
from trainer.commands import migrate as command

URL = os.getenv("TRAINER_TEST_DATABASE_URL") or os.getenv(
    "STATE_STORE_TEST_DATABASE_URL"
)


def row(number, name=None, works_with=None):
    return {
        "migration_name": name or f"{number:03d}_x.sql",
        "works_with": works_with,
    }


class ChecksumsAndFilesTest(unittest.TestCase):
    def test_files_are_numbered_from_001_and_match_checksums(self):
        files = migrate.load()
        self.assertGreaterEqual(len(files), 1)
        recorded = {}
        for line in (migrate.FOLDER / "CHECKSUMS").read_text().splitlines():
            digest, name = line.split()
            recorded[name] = digest
        self.assertEqual(recorded, {m.name: m.checksum for m in files})

    def test_files_contain_no_unsafe_sql_constructs(self):
        for m in migrate.load():
            self.assertNotRegex(m.sql, r"(?im)^\s*(BEGIN|COMMIT)\b")
            self.assertNotIn("public.", m.sql)
            self.assertNotIn("CONCURRENTLY", m.sql)

    def test_numbering_rejects_gaps_and_bad_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "001_a.sql").write_text("SELECT 1;")
            (folder / "003_c.sql").write_text("SELECT 1;")
            with self.assertRaises(migrate.SchemaError):
                migrate.load(folder)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "bad.sql").write_text("SELECT 1;")
            with self.assertRaises(migrate.SchemaError):
                migrate.load(folder)


class CompatibilityTest(unittest.TestCase):
    def test_compatibility_window(self):
        files = [migrate.Migration(1, "001_initial_schema.sql", "", "h1", None)]
        self.assertIsNotNone(migrate.compatibility({}, files, needs=1))
        self.assertIsNone(
            migrate.compatibility({1: row(1, "001_initial_schema.sql")}, files, needs=1)
        )
        # Newer migration that declares works-with: 001 is allowed
        self.assertIsNone(
            migrate.compatibility(
                {
                    1: row(1, "001_initial_schema.sql"),
                    2: row(2, "002_add.sql", works_with=1),
                },
                files,
                needs=1,
            )
        )
        # Newer migration without compatible works-with is refused
        self.assertIsNotNone(
            migrate.compatibility(
                {
                    1: row(1, "001_initial_schema.sql"),
                    2: row(2, "002_break.sql", works_with=2),
                },
                files,
                needs=1,
            )
        )


class RebaselineSquashUnitTest(unittest.TestCase):
    def test_refuses_when_folder_has_more_than_one_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "001_a.sql").write_text("CREATE TABLE a (id INT);\n")
            (folder / "002_b.sql").write_text("CREATE TABLE b (id INT);\n")
            with self.assertRaisesRegex(migrate.SchemaError, "single squashed"):
                migrate.rebaseline_squash(MagicMock(), write=False, folder=folder)

    def test_verifies_structure_and_replaces_records_when_write_is_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "001_initial_schema.sql").write_text(
                "CREATE TABLE a (id INT);\n", encoding="utf-8"
            )
            cursor = MagicMock()
            db = MagicMock()
            db.get_cursor.return_value.__enter__.return_value = cursor
            existing = {
                1: {"migration_name": "001_initial_schema.sql"},
                2: {"migration_name": "002_extra.sql"},
            }
            with (
                patch.object(migrate, "records", return_value=existing),
                patch.object(migrate, "missing_structure", return_value=[]),
            ):
                preview = migrate.rebaseline_squash(db, write=False, folder=folder)
                self.assertEqual(preview["baseline"], "001_initial_schema.sql")
                applied = migrate.rebaseline_squash(db, write=True, folder=folder)
                self.assertEqual(applied["baseline"], "001_initial_schema.sql")
                sqls = [c.args[0] for c in cursor.execute.call_args_list]
                self.assertTrue(any("DELETE FROM schema_migrations" in s for s in sqls))


@unittest.skipUnless(URL, "set TRAINER_TEST_DATABASE_URL for live Postgres tests")
class LiveDatabaseTest(unittest.TestCase):
    def setUp(self):
        from trainer.db import Database

        self.schema = "t_mig_" + uuid.uuid4().hex[:8]
        admin = Database(URL, minconn=1, maxconn=2)
        with admin.get_cursor() as c:
            c.execute(f"CREATE SCHEMA {self.schema}")
        admin.close()
        sep = "&" if "?" in URL else "?"
        self.dsn = f"{URL}{sep}options=-csearch_path%3D{self.schema}"
        self.db = Database(self.dsn, minconn=1, maxconn=2)
        self.addCleanup(self._drop)

    def _drop(self):
        from trainer.db import Database

        self.db.close()
        admin = Database(URL, minconn=1, maxconn=2)
        with admin.get_cursor() as c:
            c.execute(f"DROP SCHEMA IF EXISTS {self.schema} CASCADE")
        admin.close()

    def test_apply_squashed_baseline_and_check_passes(self):
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"DATABASE_URL": self.dsn}),
            contextlib.redirect_stdout(out),
        ):
            code = command.main(["--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(out.getvalue())["applied"], ["001_initial_schema.sql"]
        )
        migrate.check(self.db)
        self.assertTrue(re.match(r"^001_", migrate.load()[0].name))


if __name__ == "__main__":
    unittest.main()
