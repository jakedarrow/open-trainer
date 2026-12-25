"""The ``trainer`` command: ``trainer COMMAND [options]``.

Each command is a module with a ``main()`` that reads ``sys.argv`` and returns an
exit code. Only the chosen one is imported, so a light command such as
``pi-recently-ran`` doesn't need the others' dependencies.
"""

import importlib
import sys

from trainer import settings

# name -> (module, what it does)
COMMANDS = {
    "query": (
        "trainer.commands.query",
        "Read-only PostgreSQL queries and the handoff journal",
    ),
    "publish": (
        "trainer.commands.publish_training",
        "Stage, publish and activate an approved program",
    ),
    "ingest": (
        "trainer.cloud_ingestion",
        "Import Hevy and check the phone's Apple Health uploads",
    ),
    "checkins": (
        "trainer.commands.run_workout_reviews",
        "Run the Discord check-in job",
    ),
    "migrate": (
        "trainer.commands.migrate",
        "Show or apply database migrations",
    ),
    "strategy": (
        "trainer.commands.revise_strategy",
        "Save an approved strategy revision",
    ),
    "environment": (
        "trainer.commands.set_training_environment",
        "Record the gear and constraints to train with",
    ),
    "injury": (
        "trainer.commands.injury_phase",
        "Read or change a tracked injury's phase",
    ),
    "food": (
        "trainer.commands.food",
        "Record and read the food log",
    ),
    "discord": (
        "trainer.commands.discord_history",
        "Search Discord history and attach missed replies",
    ),
    "replies": (
        "trainer.commands.replies",
        "List check-in replies nobody has dealt with, and close them",
    ),
    "sync-alerts": (
        "trainer.commands.sync_alerts",
        "Source-sync incident status and controls",
    ),
    "import-feedback": (
        "trainer.commands.import_unthreaded_feedback",
        "Import plain Discord messages as workout feedback",
    ),
    "pi-recently-ran": (
        "trainer.commands.pi_recently_ran",
        "Exit 0 when the Pi already ran a job",
    ),
    "check-hevy-names": (
        "trainer.commands.check_hevy_names",
        "Check library exercises against the Hevy catalog",
    ),
    "backfill-bot-state": (
        "trainer.commands.backfill_bot_state_tables",
        "Copy bot_state into its tables",
    ),
    "selfcheck": (
        "trainer.commands.selfcheck",
        "Check package imports, settings and database compatibility",
    ),
    "pair": (
        "trainer.commands.pair",
        "Generate a device token, server hash, and QR code for OpenTrainer on iPhone",
    ),
}

# Commands with no argument parser of their own, and what they take. `ingest` would
# ignore an option and run the job, even for --help.
PLAIN = {"ingest": "", "pi-recently-ran": "checkins|ingestion"}


def usage():
    width = max(map(len, COMMANDS))
    lines = ["usage: trainer COMMAND [options]", "", "commands:"]
    lines += [f"  {name:<{width}}  {text}" for name, (_, text) in COMMANDS.items()]
    return "\n".join([*lines, "", "`trainer COMMAND --help` lists its options."])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in ("-h", "--help"):
        print(usage())
        return 0
    if not argv or argv[0] not in COMMANDS:
        if argv:
            print(f"trainer: unknown command {argv[0]!r}\n", file=sys.stderr)
        print(usage(), file=sys.stderr)
        return 2
    if argv[0] in PLAIN:
        takes = PLAIN[argv[0]]
        asked = argv[1:] in (["-h"], ["--help"])
        if asked or (argv[1:] and not takes):
            print(
                f"usage: trainer {argv[0]} {takes or '(no options)'}\n\n"
                + COMMANDS[argv[0]][1],
                file=sys.stdout if asked else sys.stderr,
            )
            return 0 if asked else 2
    command = importlib.import_module(COMMANDS[argv[0]][0])
    # Help and error messages name the command as it was typed.
    sys.argv = ["trainer " + argv[0], *argv[1:]]
    try:
        return command.main()
    except settings.SettingsError as exc:
        print(f"trainer: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
