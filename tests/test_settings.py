"""The settings file and its environment overrides."""

import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from trainer import settings

ROOT = Path(__file__).resolve().parents[1]
GOOD = 'schema = 1\n\n[athlete]\nid = "sam"\n'


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, text, name="trainer.toml"):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_reads_the_athlete_from_the_file(self):
        path = self.write(GOOD)
        self.assertEqual(settings.load(path, environ={})["athlete"]["id"], "sam")

    def test_environment_overrides_the_file(self):
        path = self.write(GOOD)
        loaded = settings.load(path, environ={"TRAINER_ATHLETE_ID": "alex"})
        self.assertEqual(loaded["athlete"]["id"], "alex")

    def test_environment_alone_is_enough(self):
        with patch.object(settings, "CHECKOUT_DIR", self.dir):
            loaded = settings.load(environ={"TRAINER_ATHLETE_ID": "alex"}, cwd=self.dir)
            self.assertEqual(loaded["athlete"]["id"], "alex")
            with self.assertRaisesRegex(settings.SettingsError, "athlete.id"):
                settings.load(environ={}, cwd=self.dir)

    def test_missing_athlete_names_the_key_and_the_variable(self):
        path = self.write("schema = 1\n")
        with self.assertRaises(settings.SettingsError) as caught:
            settings.load(path, environ={})
        self.assertIn("athlete.id", str(caught.exception))
        self.assertIn("TRAINER_ATHLETE_ID", str(caught.exception))

    def test_unknown_keys_and_sections_are_refused(self):
        for text, name in (
            (GOOD + 'nickname = "x"\n', "athlete.nickname"),
            (GOOD + "\n[discord]\nchannel = 1\n", "discord"),
        ):
            with self.subTest(name=name):
                with self.assertRaises(settings.SettingsError) as caught:
                    settings.load(self.write(text), environ={})
                self.assertIn(name, str(caught.exception))

    def test_wrong_type_is_refused(self):
        path = self.write("schema = 1\n\n[athlete]\nid = 7\n")
        with self.assertRaisesRegex(settings.SettingsError, "athlete.id.*str"):
            settings.load(path, environ={})

    def test_schema_must_match(self):
        for text in ('[athlete]\nid = "sam"\n', 'schema = 2\n[athlete]\nid = "sam"\n'):
            with self.subTest(text=text):
                with self.assertRaisesRegex(settings.SettingsError, "schema"):
                    settings.load(self.write(text), environ={})

    def test_unreadable_file_is_refused(self):
        path = self.write("schema = = 1\n")
        with self.assertRaisesRegex(settings.SettingsError, "can't read"):
            settings.load(path, environ={})

    def test_trainer_config_wins_and_must_exist(self):
        named = self.write('schema = 1\n[athlete]\nid = "named"\n', "mine.toml")
        self.write(GOOD)
        env = {"TRAINER_CONFIG": str(named)}
        self.assertEqual(settings.find_config(env, cwd=self.dir), named)
        self.assertEqual(settings.athlete_id(env), "named")
        with self.assertRaisesRegex(settings.SettingsError, "doesn't exist"):
            settings.find_config({"TRAINER_CONFIG": str(self.dir / "no.toml")})

    def test_working_folder_file_comes_before_the_checkout_one(self):
        path = self.write(GOOD)
        self.assertEqual(settings.find_config({}, cwd=self.dir), path)

    def test_env_file_sits_next_to_the_settings_file(self):
        other = self.dir / "elsewhere"
        other.mkdir()
        named = self.write(GOOD, "elsewhere/trainer.toml")
        (other / ".env").write_text("X=1\n")
        env = {"TRAINER_CONFIG": str(named)}
        self.assertEqual(settings.env_file(env, cwd=self.dir), other / ".env")

    def test_env_file_falls_back_to_the_working_folder(self):
        (self.dir / ".env").write_text("X=1\n")
        named = self.write(GOOD, "solo.toml")
        env = {"TRAINER_CONFIG": str(named)}
        self.assertEqual(settings.env_file(env, cwd=self.dir), self.dir / ".env")

    def test_a_stray_working_folder_env_is_ignored_when_settings_are_elsewhere(self):
        other = self.dir / "elsewhere"
        other.mkdir()
        named = self.write(GOOD, "elsewhere/trainer.toml")
        (self.dir / ".env").write_text("DATABASE_URL=postgresql://wrong\n")
        env = {"TRAINER_CONFIG": str(named)}
        self.assertEqual(settings.env_file(env, cwd=self.dir), other / ".env")

    def test_env_file_never_raises_on_a_bad_trainer_config(self):
        (self.dir / ".env").write_text("X=1\n")
        env = {"TRAINER_CONFIG": str(self.dir / "missing.toml")}
        with patch.object(settings, "CHECKOUT_DIR", self.dir / "nowhere"):
            self.assertEqual(settings.env_file(env, cwd=self.dir), self.dir / ".env")

    def test_schema_must_be_the_number_one(self):
        path = self.write('schema = true\n[athlete]\nid = "sam"\n')
        with self.assertRaisesRegex(settings.SettingsError, "schema"):
            settings.load(path, environ={})

    def test_environment_values_take_the_setting_type(self):
        self.assertEqual(settings.from_env("5", int, "N"), 5)
        self.assertIs(settings.from_env("True", bool, "B"), True)
        self.assertEqual(settings.from_env("x", str, "S"), "x")
        with self.assertRaisesRegex(settings.SettingsError, "N='five'"):
            settings.from_env("five", int, "N")

    def test_the_example_file_is_valid_and_lists_every_key(self):
        example = ROOT / "trainer.example.toml"
        loaded = settings.load(example, environ={})
        raw = tomllib.loads(example.read_text(encoding="utf-8"))
        for section, keys in settings.KEYS.items():
            self.assertEqual(set(raw[section]), set(keys))
            self.assertEqual(set(loaded[section]), set(keys))


if __name__ == "__main__":
    unittest.main()
