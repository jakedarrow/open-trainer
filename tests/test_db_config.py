"""Connection configuration is independent of application import order."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class TestDatabaseConfiguration(unittest.TestCase):
    def check_config(self, file_value, environment_value, expected):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = Path(__file__).resolve().parents[1] / "src" / "trainer"
            (root / "trainer").mkdir()
            for name in ("__init__.py", "db.py", "settings.py"):
                shutil.copy2(package / name, root / "trainer" / name)
            if file_value:
                (root / ".env").write_text("DATABASE_URL=" + file_value + "\n")
            env = dict(os.environ)
            env.pop("DATABASE_URL", None)
            if environment_value:
                env["DATABASE_URL"] = environment_value
            code = "from trainer import db; assert db.DEFAULT_DATABASE_URL == " + repr(
                expected
            )
            subprocess.run(
                [sys.executable, "-c", code],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )

    def test_db_reads_dotenv_without_another_module_loading_it_first(self):
        self.check_config(
            "postgresql://example.invalid/cloud",
            None,
            "postgresql://example.invalid/cloud",
        )

    def test_process_environment_takes_precedence_over_dotenv(self):
        self.check_config(
            "postgresql://example.invalid/file",
            "postgresql://example.invalid/process",
            "postgresql://example.invalid/process",
        )

    def test_no_cloud_configuration_preserves_local_connection(self):
        self.check_config(
            None,
            None,
            f"postgresql://{os.environ.get('USER', 'postgres')}@localhost:5432/personaltrainer",
        )
