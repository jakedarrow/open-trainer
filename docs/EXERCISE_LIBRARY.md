# Exercise library

`src/trainer/data/exercise_taxonomy.json` is the only list of exercises. Code reads it through
`src/trainer/exercise_library.py`; no module keeps its own exercise-name table.

## Identity
- `hevy_name` is the canonical title. `aliases` are other spellings of the
  *same exercise on the same equipment* (for example "Barbell Bench Press").
- A different implement or machine is a different entry, even when the movement
  pattern matches. Dumbbell and barbell bench are separate entries.
- `exercise_library.resolve(title)` matches exactly, ignoring case, punctuation
  and word order. If a title doesn't resolve, add an entry or alias. Don't
  fuzzy-match in code.

## Hevy titles
- `hevy_name` must be the exact title of one Hevy exercise template, built-in or
  custom, so a routine can be published with it. When a
  Hevy title differs from ours, `hevy_name` takes Hevy's and our old name becomes
  an alias, so past workouts and plans still resolve.
- Entries that depend on custom templates in an athlete's Hevy account carry
  `"hevy_custom": true`. `src/trainer/data/hevy_exercise_titles.json` ships only
  Hevy's built-in catalog titles.
- Cardio goes in a routine like any other exercise, with `duration_seconds` (for
  example a 5-minute `Cycling` warm-up). Hevy has no exercise for some entries (a
  tempo run, basketball): `publish_training.py validate` reports those as
  `hevy_template_missing`.
- `trainer check-hevy-names` reads the live Hevy catalog (read-only)
  and lists any exercise without exactly one template, except cardio Hevy lacks.
  `--record` saves Hevy's built-in catalog titles (excluding custom templates) to
  `src/trainer/data/hevy_exercise_titles.json`, which the tests check offline.
  When adding an exercise Hevy doesn't have, create it as a custom exercise in
  Hevy first (with the athlete's OK) and mark `"hevy_custom": true`.

## Fields
| Field | Meaning |
|---|---|
| `modality` | `strength`, `prehab`, `mobility` or `conditioning` |
| `movement_pattern` | Pattern used for exposure and swap logic (for example `horizontal_push`, `dip`, `elbow_extension_isolation`) |
| `primary_muscles`, `joint_stress_points`, `equipment` | Plain lists and labels, without percentages |
| `resistance_profile` | Where it's hardest: `lengthened`, `mid`, `shortened`, `even` |
| `stability` | `machine`, `supported` (bench/pad/chest support) or `free` |
| `systemic_fatigue`, `skill_demand` | `low`, `moderate`, `high` |
| `valsalva_risk`, `vocal_safety_cue` | Breathing and intra-thoracic pressure cues (used when an athlete has breathing/Valsalva constraints) |
| `tier_actions` | Cue → load scale → swap ladder; swap ids must exist in the library |

The four categorical fields are coarse coaching labels, not measurements. They
apply to every modality except `conditioning`. Don't add per-exercise numeric
estimates (muscle-activation %, joint shear coefficients, leverage curves).
Nothing in the athlete's data can check them, and they drift.

Effectiveness for the athlete is measured from training history, not stored here.

## Integrity
`tests/test_exercise_library.py` checks that:
- every entry has the required fields and valid categories
- no title resolves to two entries
- every swap points to an existing entry
- every entry except cardio Hevy lacks and `hevy_custom` entries matches the recorded built-in Hevy catalog
- known common exercise titles resolve unambiguously
- exposure classification still matches the former hardcoded table
