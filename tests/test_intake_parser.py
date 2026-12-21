"""load_taxonomy is the only part of intake_parser live code uses."""

import json
import tempfile
import unittest
from pathlib import Path

from trainer.intake_parser import load_taxonomy


class LoadTaxonomyTests(unittest.TestCase):
    def test_default_reads_the_repo_taxonomy(self):
        repo_file = (
            Path(__file__).resolve().parent.parent
            / "src/trainer/data/exercise_taxonomy.json"
        )
        expected = json.loads(repo_file.read_text(encoding="utf-8"))
        self.assertEqual(load_taxonomy(), expected)
        self.assertTrue(expected)

    def test_reads_a_given_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tax.json"
            path.write_text('{"ex_a": {"name": "A"}}', encoding="utf-8")
            self.assertEqual(load_taxonomy(str(path)), {"ex_a": {"name": "A"}})

    def test_missing_file_gives_an_empty_taxonomy(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_taxonomy(str(Path(tmp) / "absent.json")), {})


if __name__ == "__main__":
    unittest.main()
