# Approved runs on Garmin watches

A Connect IQ watch app lists the approved week's upcoming runs. Picking one saves it on
the watch and opens it in Garmin's own Run activity, with every step set up. The runs
are the same `watch_running_workouts` document Apple Watch uses
([WATCH_RUNNING_WORKOUTS](WATCH_RUNNING_WORKOUTS.md)), so publishing a plan needs no
extra step. The finished run comes back through Garmin Connect and Health Connect.

## Endpoints

- `GET /v1/garmin/workouts`: `{"version": 1, "workouts": [...]}` with today's and later
  runs. Each has `id`, `rev` (changes when the file does), `title`, `date`, `day` and
  `minutes`.
- `GET /v1/garmin/workouts/<id>.fit`: that run as a FIT workout file.

Both accept the phone's token or the **watch token**, which is good for these two
endpoints only. It is `HMAC-SHA256(key = SHA-256(phone token),
"open-trainer/garmin-watch/v1")` in hex, so the phone can work it out, nothing new is
configured, and replacing the phone's token replaces it too. Anyone who can read
`HEALTH_UPLOAD_TOKEN_SHA256` can also work it out and read upcoming runs.

## How targets carry over

| Plan | On the watch |
| --- | --- |
| Pace range, heart rate zone or range, power range | The same range |
| Single pace, or a pacer run's pace | 15 seconds per mile either side |
| Single power | 5% either side |
| Cadence | Shown in the step's name, without alerts |
| `metric: average` | Current value; Garmin workouts have no average target |

Power targets need a watch that measures running power.
