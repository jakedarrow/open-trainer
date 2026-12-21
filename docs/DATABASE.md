# Database migrations

The database's structure is built by the numbered files in
`src/trainer/migrations/`. The `schema_migrations` table records which have run, each
with the checksum of its file. `src/trainer/migrate.py` runs and checks them.

    trainer migrate              # what has run, what is pending (read-only)
    trainer migrate --apply --restore-point NAME

`--apply` runs the pending ones in order, each in its own transaction: if one fails,
it is undone, the earlier ones stay, and the next run starts from it. A new, empty
database needs no restore point.

## Before applying to a database with data

1. Take a database backup or snapshot branch (for example a Neon branch). Its name is the
   `--restore-point`. The command can't check that it exists; it asks so nobody
   forgets.
2. Run without `--apply` and read what is pending.
3. Apply, then merge or deploy the code that needs it. Applying first is safe, since
   every migration keeps the previous version of the program working (below).
   `scripts/merge_if_settled.py` refuses a PR with a migration until it is told
   `--migration-applied`.

Writing to a live database requires explicit confirmation from the athlete each time.

## Every job checks first

The check-in and import jobs, the upload server and every command read
`schema_migrations` before anything else, and stop if the database doesn't fit:

- **Too old:** it lacks a migration up to `migrate.NEEDS`. Run the migrations.
- **Too new:** it has a migration that this program is too old for. Update the program.

The jobs print `database_mismatch` with the reason, commands exit with it, and the
server answers 503, so the phone tries again later. `pi_recently_ran` doesn't check: any
problem there already means "run the job".

## Adding a migration

1. Add the next number, `011_what_it_does.sql`. No gaps, no repeats.
2. Start it with `-- works-with: 010`: the newest migration that the last released
   version has, so that version still runs after an update is undone. If one release
   brings several migrations, they all name the same number.
3. Only add: tables, columns with defaults, newly allowed values. Remove something in a
   later release, once no released version reads or writes it.
4. Add its line to `src/trainer/migrations/CHECKSUMS` (`shasum -a 256 FILE`). Two pull
   requests that add a migration then conflict in git, so they can't share a number.
5. Raise `NEEDS` in `migrate.py` if the code can't run without it, and say in the PR
   that it has a migration.
6. No `BEGIN`/`COMMIT`, `public.` or `CONCURRENTLY`: the runner supplies the
   transaction, and the baseline builds the files in a scratch schema.

Never edit a file that has run anywhere, not even a comment. The runner compares
checksums and stops.

## Saved state in `bot_state`

The JSON keys are part of the structure too. Code that rewrites a key starts from the
saved value and changes only what it means to, so a field written by a newer version
survives. `tests/test_unknown_fields.py` checks every key and fails on a new key
without a case.

## A database that was migrated by hand

`--baseline NNN` repairs an incomplete record. It builds what migrations 001 to NNN
create in a scratch schema, compares every column, constraint and index with the real
tables, and undoes the scratch schema. Only if nothing is missing or different does
`--apply` record them. Extra tables and columns are fine.

    trainer migrate --baseline 009                                 # check only
    trainer migrate --baseline 009 --apply --restore-point NAME    # record

## Switching to a squashed baseline

When moving an existing multi-migration database onto a release that starts
from a single squashed `001_initial_schema.sql`, `--rebaseline-squash` verifies
in a scratch schema that every table, column, constraint and index matches the
squashed file before replacing `schema_migrations` with that single verified
entry:

    trainer migrate --rebaseline-squash                                 # check only
    trainer migrate --rebaseline-squash --apply --restore-point NAME    # replace record
