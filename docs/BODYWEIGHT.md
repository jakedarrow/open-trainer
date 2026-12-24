# Daily weigh-in and bodyweight trend

Bodyweight is tracked by multi-week trend rather than single-day scale swings,
via a short Discord weigh-in (no smart scale required). Code:
`src/trainer/bodyweight.py`.

## Reading the trend

Morning weigh-ins naturally swing ~1–2 lb day to day, while weekly body-weight
targets are often only a few tenths of a pound per week. Comparing one week's
average with the last carries too much noise, so the trend is read over weeks:

- The rate is a line fitted through the last 28 days of weigh-ins, with a 95%
  confidence interval. At ~5 weigh-ins/week that interval narrows from roughly
  ±1.4 lb/week after 2 weeks to ±0.5 after 4 and ±0.27 after 6.
- No verdict (`insufficient_data`) until there are 12 weigh-ins spread over at
  least 21 days. After that, `below_target` or `above_target` triggers only
  when the whole confidence interval falls outside the target; otherwise
  `no_clear_miss`.
- Large misses show within a few weeks; fine distinctions take 4–6 weeks on any
  bathroom scale. Coaching reviews the trend every 2 weeks and acts only on
  clear misses, in small food-based steps (~150 kcal/day). It never changes
  calories or training automatically.
- Weight lost while sick—and the water/glycogen rebound afterward—looks like a
  trend but isn't. Coaching discounts a fit window that includes an illness and
  suggests no calorie change until the illness has passed out of the 28-day
  window.

## Behavior

- One morning prompt per local day in the coach channel: "Morning weigh-in?
  Reply to this message with your weight (e.g. 185.4 or 185.4 lb)." Sent inside
  a configurable window (default `07:30`–`10:30`) in the current published
  location's time zone. A delayed run inside the window still sends it; after
  the window nothing is sent that day. Skipped if a weight is already logged
  for that day. Outbox key `prompt:YYYY-MM-DD` makes delivery idempotent.
- Quiet hours follow workout-review settings (`22:00`–`08:00`), with the
  configured morning window as an explicit exception. Set
  `bodyweight.prompt_time = "08:00"` (or `BODYWEIGHT_PROMPT_TIME=08:00`) to
  keep prompts outside quiet hours.
- Accepted weigh-ins, from the configured athlete Discord user ID only:
  - any message that is **clearly a weigh-in**, plain or Reply: exactly one
    number, a plausible weight with an optional unit, and otherwise only
    weigh-in words (`weighed in at`, `this morning`, `today`, `my weight is`,
    `on the scale`, `about`, ...), punctuation and emoji: `185.4`, `84.2kg`,
    `195.5 this morning!`. Any other word or number rules it out, so efforts
    (`5/10`, `effort 7`), pain (`1 out of 10`), sets (`185 x 5`), reps and
    durations (`45 min`, `1:30:00`) are never recorded as weights;
  - a Discord **Reply** to a weigh-in prompt may also carry other words, up to
    60 characters with exactly one number, e.g. `185 after coffee`.
- A message mixing a weight with something else (e.g. `196 and the run felt
  great`) is not recorded automatically. When one clause is clearly a weigh-in
  and within 5% of the previous entry, the job asks the athlete to send the
  number on its own while routing the full message to workout feedback as usual.
- Units: `lb`, `lbs`, `pound(s)`, `#`, `kg`, `kgs`, `kilo(s)`, `kilogram(s)`;
  unitless numbers default to pounds. Plausible ranges are 80–450 lb and
  36–205 kg; unitless numbers below 80 are not guessed as kg. At most two
  decimals.
- Spelled-out dictation numbers (`one eighty five point four`, `eighty four
  kilos`) are parsed to digits first and then follow every rule above.
- Entries belong to the message's local date. A second different weight on the
  same day replaces the first (keeping previous values in `replaced`). The
  acknowledgement echoes the value, shows the 7-day average when at least 4 of
  7 days are logged, and asks for a check when the entry differs by more than
  3% from the previous one.

`bodyweight.is_weight_message(text)` is the exact "clearly a weigh-in" check.
Workout-feedback routing (`src/trainer/feedback_routing.py`) calls it so
weigh-ins are never filed as workout feedback.

## Storage

`bot_state.state.bodyweight_v1`: its own Discord cursor, `entries` keyed by
local date, and the prompt/ack outbox. Only this key is updated (`jsonb_set`).
Delivery follows the workout-review contract (durable send claim before POST,
nonce + `PT review` footer reconciliation, `uncertain` instead of duplicate
sends, retry only on definite 429).

If Apple Health exports include an optional `body_mass_kg` column in
`daily_metrics.csv`, ingestion stores it in `daily_metrics.weight_kg`
(36–205 kg). When both sources exist for a day, the Discord weigh-in takes
precedence and the HealthKit value is shown as `also_recorded`.

## Enable

1. Ensure the workout-review loop is initialized and running
   (`WORKOUT_REVIEWS_ENABLED=true`, see `POST_WORKOUT_REVIEWS.md`).
2. Set `bodyweight.prompt = true` in `trainer.toml` or
   `BODYWEIGHT_PROMPT_ENABLED=true` in the environment. Optional:
   `prompt_time` / `BODYWEIGHT_PROMPT_TIME` (default `07:30`) and `deadline` /
   `BODYWEIGHT_PROMPT_DEADLINE` (default `10:30`). The window must start at or
   after `04:00` and end by `12:00`.

## Query

`trainer query weight [--days N]` (default 28): daily entries, smoothed trend
weight, 28-day fitted rate with 95% confidence interval, 7-day averages, and
`trend_vs_target`; see `TRAINER_QUERIES.md`.

## Evening food-log reminder

The same check-in job can send one evening reminder per local day asking the
athlete to post their day's food in a dedicated `#nutrition` channel. It only
reminds; food parsing runs separately. Code: `src/trainer/food_log_reminder.py`.

- One message per local day: "Evening food log: drop what you ate today. Rough
  meat/protein weights (or fraction of a pack), milk or protein brand, and
  bread/tortilla size help most." Mentions the athlete.
- Sent inside a configurable window (default `20:45`–`21:45`) in the published
  location's time zone; skipped if the athlete has already posted in
  `#nutrition` since local noon. Morning posts don't count: they are usually
  yesterday's food or a weigh-in.
- Quiet hours (`22:00`–`08:00`) apply with no exception, so the window must end
  by `22:00`.
- Delivery uses the same durable outbox contract (`reminder:YYYY-MM-DD`, state
  key `food_log_reminder_v1`).

### Enable

1. Give the Discord bot **View Channel**, **Read Message History** and **Send
   Messages** access to `#nutrition`.
2. Configure `discord.nutrition_channel_id` / `NUTRITION_CHANNEL_ID` and
   `food_log.reminder = true` / `FOOD_LOG_REMINDER_ENABLED=true`. Optional:
   `reminder_time` (`20:45`) and `deadline` (`21:45`), within `12:00`–`22:00`.

Without `nutrition_channel_id`, or if it matches the coach channel ID, the
reminder is skipped safely.
