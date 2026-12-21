#!/usr/bin/env python3
"""Check every library exercise against the live Hevy catalog.

Read-only: lists library entries whose hevy_name matches no Hevy exercise
template (built-in or custom), or more than one. Exits 1 when any do. With
--record it saves only Hevy's built-in catalog titles (excluding custom
exercises) to src/trainer/data/hevy_exercise_titles.json, which
tests/test_exercise_library.py checks offline. Cardio that Hevy has no exercise
for is not listed.
"""

import argparse
import json
import os
from pathlib import Path
import sys

from trainer import settings
from trainer import exercise_library

RECORDED = exercise_library.HEVY_TITLES_PATH


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env-file", type=Path, default=settings.env_file())
    p.add_argument(
        "--record",
        action="store_true",
        help="save titles to the source checkout's " + RECORDED.name,
    )
    a = p.parse_args()
    if a.record and settings.CHECKOUT_DIR is None:
        sys.exit("--record only works in a source checkout")
    from dotenv import load_dotenv

    load_dotenv(a.env_file)
    if not os.environ.get("HEVY_API_KEY"):
        sys.exit("HEVY_API_KEY is not set")
    from trainer.program_publication import HevyClient

    catalog = HevyClient(os.environ["HEVY_API_KEY"]).templates()
    titles = sorted({t.get("title", "") for t in catalog if t.get("title")})
    built_in = sorted(
        {
            t.get("title", "")
            for t in catalog
            if t.get("title") and not t.get("is_custom")
        }
    )
    problems = exercise_library.unmatched_in_hevy(exercise_library.load(), titles)
    if a.record:
        RECORDED.write_text(
            json.dumps(built_in, indent=1, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"recorded {len(built_in)} built-in titles")
    for key, name, why in problems:
        print(f"{why}: {key} ({name})")
    print(f"{len(problems)} library exercises without exactly one Hevy template")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
