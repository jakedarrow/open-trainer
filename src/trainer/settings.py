"""Athlete settings from one TOML file plus environment overrides.

The file is TOML, found at ``$TRAINER_CONFIG``, else ``./trainer.toml``, else
``trainer.toml`` at the top of the source checkout this runs from (nowhere once
the package is installed). Secrets never go in it; they stay in environment
variables, read from the ``.env`` next to the settings file.

Only what the program needs to know before it can read PostgreSQL lives here.
Goals, injuries, equipment and targets stay in PostgreSQL, changed through the
approval commands. ``trainer.example.toml`` lists every key.

An environment variable overrides a file value: ``TRAINER_ATHLETE_ID`` for
``athlete.id``, ``DISCORD_CHANNEL_ID`` for ``discord.coach_channel_id``, and so
on. A missing file is fine when the environment supplies every required value.
Anything else wrong stops the program with a message naming the key.
"""

import os
from pathlib import Path
import tomllib

SCHEMA = 1
FILE_NAME = "trainer.toml"


def _checkout_dir(module=__file__):
    """The source checkout holding ``src/trainer``, or None for an installed copy."""
    package = Path(module).resolve().parent
    root = package.parent.parent
    if package.parent.name == "src" and (root / "pyproject.toml").is_file():
        return root
    return None


CHECKOUT_DIR = _checkout_dir()

# section -> key -> (type, environment variable that overrides it, required)
KEYS = {
    "athlete": {
        "id": (str, "TRAINER_ATHLETE_ID", True),
        "name": (str, "TRAINER_ATHLETE_NAME", False),
        "time_zone": (str, "TRAINER_TIME_ZONE", False),
        "units": (str, "TRAINER_UNITS", False),
    },
    "discord": {
        "coach_channel_id": (str, "DISCORD_CHANNEL_ID", False),
        "nutrition_channel_id": (str, "NUTRITION_CHANNEL_ID", False),
        "ops_channel_id": (str, "DISCORD_OPS_CHANNEL_ID", False),
        "athlete_user_id": (str, "DISCORD_ATHLETE_USER_ID", False),
    },
    "health": {
        "transport": (str, "APPLE_HEALTH_TRANSPORT", False),
        "upload_athlete": (str, "HEALTH_UPLOAD_ATHLETE", False),
        "stale_alert_hours": (int, "HEALTHKIT_STALE_ALERT_HOURS", False),
        "stale_confirm_hours": (int, "HEALTHKIT_STALE_CONFIRM_HOURS", False),
    },
    "bodyweight": {
        "prompt": (bool, "BODYWEIGHT_PROMPT_ENABLED", False),
        "prompt_time": (str, "BODYWEIGHT_PROMPT_TIME", False),
        "deadline": (str, "BODYWEIGHT_PROMPT_DEADLINE", False),
    },
    "food_log": {
        "reminder": (bool, "FOOD_LOG_REMINDER_ENABLED", False),
        "reminder_time": (str, "FOOD_LOG_REMINDER_TIME", False),
        "deadline": (str, "FOOD_LOG_REMINDER_DEADLINE", False),
    },
    "features": {
        "run_intensity_heads_up": (bool, "RUN_INTENSITY_HEADS_UP_ENABLED", False),
    },
    "ops": {
        "github_repo": (str, "TRAINER_OPS_GITHUB_REPO", False),
        "upload_health_url": (str, "TRAINER_OPS_UPLOAD_HEALTH_URL", False),
    },
}


class SettingsError(ValueError):
    """The settings are missing, unreadable or invalid; the message names the key."""


def _folders(cwd=None):
    """Where to look for files, in order: the working folder, then the checkout."""
    here = Path.cwd() if cwd is None else Path(cwd)
    return [here] if CHECKOUT_DIR is None else [here, CHECKOUT_DIR]


def find_config(environ=None, cwd=None):
    """The settings file to read, or None when there is none."""
    environ = os.environ if environ is None else environ
    named = environ.get("TRAINER_CONFIG")
    if named:
        path = Path(named).expanduser()
        if not path.is_file():
            raise SettingsError(f"TRAINER_CONFIG names {path}, which doesn't exist")
        return path
    for folder in _folders(cwd):
        path = folder / FILE_NAME
        if path.is_file():
            return path
    return None


def env_file(environ=None, cwd=None):
    """The ``.env`` to load. With a settings file, only the one next to it, so a
    stray ``.env`` in the working folder never fills in a database URL. Without
    one, the working folder's, else the source checkout's. Never raises: a bad
    ``TRAINER_CONFIG`` is reported by ``load``, where callers handle it."""
    try:
        config = find_config(environ, cwd)
    except SettingsError:
        config = None
    if config is not None:
        return config.parent / ".env"
    folders = _folders(cwd)
    for folder in folders:
        if (folder / ".env").is_file():
            return folder / ".env"
    return folders[0] / ".env"


def home_dir(environ=None, cwd=None):
    """Where private files (``token.json``, ``data/``) live: next to the settings
    file, else the source checkout, else the working folder. Never raises."""
    try:
        config = find_config(environ, cwd)
    except SettingsError:
        config = None
    if config is not None:
        return config.resolve().parent
    return (CHECKOUT_DIR or _folders(cwd)[0]).resolve()


def load(path=None, environ=None, cwd=None):
    """Read, override and check the settings; returns ``{section: {key: value}}``."""
    environ = os.environ if environ is None else environ
    path = find_config(environ, cwd) if path is None else Path(path)
    raw = {}
    if path is not None:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise SettingsError(f"can't read {path}: {exc}") from None
        if type(raw.get("schema")) is not int or raw["schema"] != SCHEMA:
            raise SettingsError(
                f"{path}: schema is {raw.get('schema')!r}; this program reads "
                f"schema = {SCHEMA}"
            )
    where = path or "the environment"
    unknown = sorted(set(raw) - set(KEYS) - {"schema"})
    if unknown:
        raise SettingsError(f"{where}: unknown setting {unknown[0]!r}")
    result = {}
    for section, keys in KEYS.items():
        given = raw.get(section, {})
        if not isinstance(given, dict):
            raise SettingsError(f"{where}: [{section}] must be a table")
        extra = sorted(set(given) - set(keys))
        if extra:
            raise SettingsError(f"{where}: unknown setting '{section}.{extra[0]}'")
        result[section] = {}
        for key, (kind, env_name, required) in keys.items():
            value = given.get(key)
            if environ.get(env_name):
                value = from_env(environ[env_name], kind, env_name)
            if value is None or value == "":
                if required:
                    raise SettingsError(
                        f"missing setting '{section}.{key}': add it to {FILE_NAME} "
                        f"or set {env_name}"
                    )
                continue
            if kind is bool and type(value) is not bool:
                raise SettingsError(f"{where}: '{section}.{key}' must be a bool")
            if kind is int and type(value) is not int:
                raise SettingsError(f"{where}: '{section}.{key}' must be an int")
            if kind is str and not isinstance(value, str):
                raise SettingsError(f"{where}: '{section}.{key}' must be a str")
            result[section][key] = value
    return result


def from_env(text, kind, name):
    """An environment value as the setting's type."""
    if kind is str:
        return text
    if kind is bool and text.strip().lower() in ("true", "false"):
        return text.strip().lower() == "true"
    if kind is int and text.strip().lstrip("-").isdigit():
        return int(text)
    raise SettingsError(f"{name}={text!r} isn't a {kind.__name__}")


def get(section, key, default=None, environ=None):
    """Read one optional setting from the file or environment, falling back to
    ``default`` when the key is absent."""
    return load(environ=environ).get(section, {}).get(key, default)


def athlete_id(environ=None):
    """The athlete this program serves, read fresh each call (cheap, and tests
    and ``.env`` loading can change the environment between calls)."""
    return load(environ=environ)["athlete"]["id"]
