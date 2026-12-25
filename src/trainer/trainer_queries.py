"""Targeted, athlete-scoped read-only facts. No snapshot/report persistence."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from psycopg2.extras import RealDictCursor
from trainer.trainer_metrics import (
    METRIC_VERSION,
    clean,
    digest,
    fields,
    group_workouts,
    safe_approval,
    compact_feedback,
    step_progress,
    concern_context,
)
from trainer.strength_exposure import analyze_strength_exposure
from trainer.injury_phases import (
    KEY as KEY_PHASES,
    active_concerns,
    untracked_signals,
    phase_constraints,
    records as phase_records,
)
from trainer import state_store
from trainer import settings

RESOURCES = (
    "workouts",
    "exercise",
    "exposure",
    "steps",
    "plan",
    "goals",
    "symptoms",
    "feedback",
    "health",
    "rings",
    "options",
    "injuries",
    "weight",
    "nutrition",
    "recovery",
    "runs",
    "adherence",
    "progression",
    "metrics",
)
WORKOUT_COLUMNS = "source,external_id,workout_type,start_time,end_time,duration_min,distance_meters,avg_heart_rate_bpm,avg_power_watts,avg_cadence_spm,notes"
SET_COLUMNS = "source,external_id,workout_external_id,exercise_title,weight_kg,reps,rpe,set_type,set_order,performed_at"


def bounded(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError("query_limit_out_of_range")
    return value


class TrainerQueries:
    def __init__(self, db, athlete=None):
        self.db, self.athlete = db, athlete or settings.athlete_id()

    def query(
        self,
        resource,
        *,
        days=14,
        limit=20,
        name=None,
        planned=(),
        now=None,
        external=False,
        patterns=(),
        muscles=(),
        modality="strength",
        location=None,
        proposed_entries=None,
        baseline="trained",
        mode="current",
    ):
        if resource not in RESOURCES:
            raise ValueError("unknown_query")
        days = bounded(days, 365)
        limit = bounded(limit, 100)
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError("aware_query_time_required")
        if resource == "exercise" and (not isinstance(name, str) or not name.strip()):
            raise ValueError("exercise_name_required")
        refs = []
        truncated = False
        tables = []
        with self.db.get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as c:
                c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                c.execute(
                    "SELECT home_tz FROM athlete WHERE athlete_id=%s", (self.athlete,)
                )
                athlete = c.fetchone()
                if not athlete:
                    raise ValueError("unknown_athlete")
                zone = athlete["home_tz"]
                today = now.astimezone(ZoneInfo(zone)).date()
                start = datetime.combine(
                    today - timedelta(days=days), time(), ZoneInfo(zone)
                )
                window = {"start": start.isoformat(), "end": now.isoformat()}
                if resource in ("workouts", "exposure"):
                    c.execute(
                        f"""SELECT {WORKOUT_COLUMNS} FROM workout WHERE athlete_id=%s
                        AND start_time>=%s AND end_time<=%s ORDER BY start_time DESC LIMIT 501""",
                        (self.athlete, start, now),
                    )
                    rows = [dict(x) for x in c.fetchall()]
                    truncated = len(rows) > 500
                    rows = rows[:500]
                    from trainer.trainer_core import LIFT_SOURCES, is_lift_source

                    ids = [
                        w["external_id"] for w in rows if is_lift_source(w["source"])
                    ]
                    sets = []
                    if ids:
                        c.execute(
                            f"""SELECT {SET_COLUMNS} FROM lift_set WHERE athlete_id=%s AND source=ANY(%s)
                            AND workout_external_id=ANY(%s) ORDER BY performed_at DESC,external_id LIMIT 10001""",
                            (self.athlete, list(LIFT_SOURCES), ids),
                        )
                        sets = [dict(x) for x in c.fetchall()]
                        truncated = truncated or len(sets) > 10000
                        sets = sets[:10000]
                    sessions = group_workouts(rows, sets)
                    tables = ["workout", "lift_set"]
                    if resource == "workouts":
                        truncated = truncated or len(sessions) > limit
                        data = {"sessions": sessions[:limit]}
                    else:
                        data = analyze_strength_exposure(sessions, now, planned=planned)
                    selected = data["sessions"]
                    refs = [w["evidence_ref"] for w in selected]
                elif resource == "runs":
                    from trainer import run_intensity

                    found = run_intensity.fetch(c, self.athlete, start, now)
                    verdicts = run_intensity.evaluate(
                        found["rows"],
                        found["approvals"],
                        found["review_sessions"],
                        start,
                    )
                    truncated = found["truncated"] or len(verdicts) > limit
                    data = {
                        "runs": verdicts[:limit],
                        "coverage": run_intensity.coverage(verdicts),
                        "run_intensity_version": run_intensity.CALCULATION_VERSION,
                        "settings": {
                            "hr_elevation_bpm": run_intensity.HR_ELEVATION_BPM,
                            "baseline_days": run_intensity.BASELINE_DAYS,
                            "baseline_max_runs": run_intensity.BASELINE_MAX_RUNS,
                            "baseline_min_runs": run_intensity.BASELINE_MIN_RUNS,
                            "pace_match_seconds_per_mile": run_intensity.PACE_MATCH_SECONDS,
                            "assumed_walk_seconds_per_mile": run_intensity.ASSUMED_WALK_SECONDS_PER_MILE,
                            "duration_over_flag": run_intensity.DURATION_OVER_FLAG,
                        },
                        "limitations": run_intensity.LIMITATIONS,
                        "interpretation": (
                            "Information for the coach and the athlete: no readiness score, no plan change. "
                            "Unknown verdicts mean missing data, not an easy run."
                        ),
                    }
                    window = {
                        **window,
                        "baseline_lookback_days": run_intensity.BASELINE_DAYS,
                    }
                    tables = [
                        "workout",
                        "bot_state.approved_coaching_weeks",
                        "bot_state.post_workout_review_v1.sessions",
                    ]
                    refs = [v["evidence_ref"] for v in verdicts[:limit]]
                    refs += sorted(
                        {
                            ref
                            for v in verdicts[:limit]
                            for ref in v.get("hr_check", {})
                            .get("baseline", {})
                            .get("evidence_refs", [])
                        }
                        - set(refs)
                    )
                    refs += sorted(
                        {
                            "approval:" + v["prescribed"]["approval_id"]
                            for v in verdicts[:limit]
                            if v.get("prescribed", {}).get("approval_id")
                        }
                    )
                elif resource == "exercise":
                    # Exact title matching (case-insensitive), never a cable-to-barbell conversion.
                    c.execute(
                        """WITH selected AS (
                        SELECT DISTINCT w.source,w.external_id,w.start_time,w.end_time FROM workout w
                        JOIN lift_set s ON s.athlete_id=w.athlete_id AND s.source=w.source AND s.workout_external_id=w.external_id
                        WHERE w.athlete_id=%s AND w.source IN ('opentrainer','hevy') AND w.start_time>=%s AND w.end_time<=%s
                          AND lower(s.exercise_title)=lower(%s)
                        ORDER BY w.start_time DESC,w.external_id LIMIT %s)
                        SELECT s.source,s.external_id,s.workout_external_id,s.exercise_title,s.weight_kg,s.reps,s.rpe,s.set_type,s.set_order,
                               w.start_time,w.end_time FROM selected w JOIN lift_set s ON s.source=w.source AND s.workout_external_id=w.external_id
                        WHERE s.athlete_id=%s AND s.source IN ('opentrainer','hevy') AND lower(s.exercise_title)=lower(%s)
                        ORDER BY w.start_time DESC,s.external_id LIMIT 2001""",
                        (self.athlete, start, now, name, limit, self.athlete, name),
                    )
                    rows = [dict(x) for x in c.fetchall()]
                    truncated = len(rows) > 2000
                    data = {
                        "exercise_title_requested": name,
                        "matching": "exact title, case-insensitive",
                        "sets": rows[:2000],
                    }
                    tables = ["workout", "lift_set"]
                    refs = sorted(
                        {
                            f"workout:{r.get('source', 'hevy')}:{r['workout_external_id']}"
                            for r in rows[:2000]
                        }
                    )
                elif resource == "rings":
                    from trainer.activity_rings import activity_ring_rows

                    c.execute(
                        """SELECT r.batch_id,r.generated_at,r.completed_at,
                        p.payload->'files'->>'daily_metrics.csv' AS metrics_csv
                        FROM health_upload_receipt r LEFT JOIN LATERAL (
                          SELECT payload FROM raw_payload WHERE athlete_id=r.athlete_id
                          AND source='apple_health' AND payload->>'batch_id'=r.batch_id::text
                          ORDER BY created_at DESC LIMIT 1
                        ) p ON true WHERE r.athlete_id=%s AND r.generated_at<=%s
                        ORDER BY r.generated_at DESC LIMIT 1""",
                        (self.athlete, now),
                    )
                    upload = c.fetchone()
                    data = activity_ring_rows(
                        upload["metrics_csv"] if upload else None, now, zone, days
                    )
                    if upload:
                        data["upload"] = {
                            k: upload[k] for k in ("generated_at", "completed_at")
                        }
                        data["upload"]["batch_id"] = str(upload["batch_id"])
                        refs = ["health_upload:" + str(upload["batch_id"])]
                    tables = ["health_upload_receipt", "raw_payload"]
                    ring_today = now.astimezone(
                        ZoneInfo(data.get("timezone", zone))
                    ).date()
                    window = {
                        "start": str(ring_today - timedelta(days=days - 1)),
                        "end_inclusive": str(ring_today),
                        "includes_partial_today": True,
                    }
                elif resource == "steps":
                    c.execute(
                        """SELECT date,step_count FROM daily_metrics WHERE athlete_id=%s AND date>=%s
                        AND date<%s ORDER BY date""",
                        (self.athlete, today - timedelta(days=days), today),
                    )
                    rows = [dict(x) for x in c.fetchall()]
                    goal = self._state(c, "athlete_goals_v1").get("daily_steps", {})
                    target = (
                        goal.get("target_steps")
                        if goal.get("status") == "active_goal"
                        else None
                    )
                    data = step_progress(rows, now, zone, target, days)
                    data["daily_records"] = rows
                    tables = ["daily_metrics", "bot_state.athlete_goals_v1"]
                    refs = ["metric:steps:" + str(r["date"]) for r in rows]
                    window = {
                        "start": str(today - timedelta(days=days)),
                        "end_exclusive": str(today),
                    }
                elif resource == "plan":
                    window = None
                    row = state_store.plan_snapshot(c, self.athlete)
                    a = row["approval"] if row else None
                    data = {
                        "approved_program": (
                            safe_approval(a)
                            if a and a.get("status") == "approved"
                            else None
                        )
                    }
                    from trainer.training_strategy import consistency

                    data["strategy_consistency"] = consistency(
                        (row or {}).get("macrocycle"),
                        a,
                        (row or {}).get("strategy_ledger"),
                    )
                    from trainer.coaching_publication import pending_summary

                    data["pending_publication"] = pending_summary(
                        {
                            "coaching_publication_v1": {
                                "pending": row.get("pending") if row else None
                            }
                        }
                    )
                    tables = [
                        "bot_state.current_approved_coaching_week",
                        "bot_state.approved_coaching_weeks",
                        "bot_state.coaching_publication_v1",
                        "bot_state.athlete_goals_v1.macrocycle_plan",
                        "bot_state.training_strategy_v1",
                    ]
                    if (row or {}).get("macrocycle"):
                        refs.append("goal:macrocycle_plan")
                    if data["approved_program"]:
                        refs.append("approval:" + a["approval_id"])
                    if row and (row.get("pending") or {}).get("fingerprint"):
                        refs.append("publication:" + row["pending"]["fingerprint"])
                elif resource == "goals":
                    window = None
                    data = fields(
                        self._state(c, "athlete_goals_v1"),
                        (
                            "version",
                            "daily_steps",
                            "macrocycle_plan",
                            "coaching_preferences",
                            "activity_rings",
                            "training_environment",
                        ),
                    )
                    tables = ["bot_state.athlete_goals_v1"]
                    refs = ["goal:daily_steps"] if data.get("daily_steps") else []
                    if data.get("macrocycle_plan"):
                        refs.append("goal:macrocycle_plan")
                    for key in (
                        "coaching_preferences",
                        "activity_rings",
                        "training_environment",
                    ):
                        if data.get(key):
                            refs.append("goal:" + key)
                elif resource == "options":
                    data, refs, tables = self._options(
                        c,
                        start,
                        now,
                        planned,
                        patterns,
                        muscles,
                        modality,
                        location,
                        proposed_entries,
                    )
                    window = {
                        **window,
                        "basis": "recent_sessions counts Hevy sessions in this window",
                    }
                elif resource in ("adherence", "progression"):
                    from trainer import adherence

                    data, refs, tables, truncated, window = adherence.run(
                        c,
                        resource,
                        self.athlete,
                        zone,
                        start,
                        now,
                        today,
                        external=external,
                    )
                elif resource == "injuries":
                    window = None
                    data, refs, tables = self._injuries(c, zone, today)
                    truncated = data.pop("_signals_truncated")
                elif resource == "weight":
                    from trainer.bodyweight import KEY as KEY_BODYWEIGHT, weight_query

                    data, refs, tables, window = weight_query(
                        c,
                        self.athlete,
                        today,
                        days,
                        self._state(c, KEY_BODYWEIGHT),
                        self._state(c, "athlete_goals_v1"),
                    )
                elif resource == "nutrition":
                    from trainer.bodyweight import KEY as KEY_BODYWEIGHT
                    from trainer.food_log_reminder import KEY as KEY_FOOD_REMINDER
                    from trainer.nutrition import nutrition_query

                    data, refs, tables, window = nutrition_query(
                        c,
                        self.athlete,
                        today,
                        days,
                        self._state(c, KEY_BODYWEIGHT),
                        self._state(c, "athlete_goals_v1"),
                        self._state(c, KEY_FOOD_REMINDER),
                    )
                elif resource == "recovery":
                    from trainer.recovery import recovery_query

                    data, refs, tables, window = recovery_query(
                        c, self.athlete, today, days, zone
                    )
                elif resource == "symptoms":
                    window = None
                    c.execute(
                        """SELECT id,canonical_region,side,category,severity,status,raw_text,exercise_context,
                        first_reported_date,last_mentioned_date,source FROM injury_signal
                        WHERE athlete_id=%s AND status='active' ORDER BY last_mentioned_date DESC,id LIMIT 101""",
                        (self.athlete,),
                    )
                    rows = [dict(x) for x in c.fetchall()]
                    truncated = len(rows) > 100
                    book = state_store.injury_phases(c, self.athlete)
                    phases = {KEY_PHASES: book}
                    active = active_concerns(book)
                    untracked = untracked_signals(book, rows[:100])
                    data = {
                        "active_concerns": [
                            fields(
                                r,
                                (
                                    "concern_id",
                                    "label",
                                    "region",
                                    "side",
                                    "phase",
                                    "phase_since",
                                    "pain_limit",
                                ),
                            )
                            for r in active
                        ],
                        "untracked_signals": concern_context(untracked),
                    }
                    data["cleared_concerns"] = [
                        fields(
                            r,
                            (
                                "concern_id",
                                "label",
                                "signal_ids",
                                "cleared_on",
                                "clearance_basis",
                            ),
                        )
                        for r in phase_records(phases).values()
                        if r["phase"] == "cleared"
                    ]
                    feedback = compact_feedback(
                        self._state(c, "post_workout_review_v1"), start, now
                    )
                    truncated = truncated or len(feedback) > limit
                    data["recent_self_reports"] = [
                        fields(s, ("evidence_ref", "local_day", "kind", "responses"))
                        for s in feedback[:limit]
                        if s.get("responses")
                    ]
                    data["self_report_window"] = {
                        "start": start.isoformat(),
                        "end": now.isoformat(),
                        "includes_older_unresolved_feedback": True,
                    }
                    data["interpretation"] = (
                        "active_concerns come from the injury phase tracker and are the only active list. "
                        "untracked_signals are recorded reports and source notes no tracked concern covers: "
                        "proposals to ask the athlete about and track, not active concerns or training restrictions. "
                        "Source-note flags are unconfirmed. Read exact recent self-reports alongside "
                        "historical records; no diagnosis, resolution, or current symptoms inferred."
                    )
                    tables = [
                        "injury_signal",
                        "bot_state.post_workout_review_v1",
                        "bot_state.injury_phases_v1",
                    ]
                    refs = ["injury_phase:" + r["concern_id"] for r in active]
                    refs += ["concern:" + r["id"] for r in untracked]
                    refs += [s["evidence_ref"] for s in data["recent_self_reports"]]
                elif resource == "feedback":
                    window["includes_older_unresolved_feedback"] = True
                    rows = compact_feedback(
                        self._state(c, "post_workout_review_v1"), start, now
                    )
                    truncated = len(rows) > limit
                    data = {"sessions": rows[:limit]}
                    tables = ["bot_state.post_workout_review_v1"]
                    refs = [r["evidence_ref"] for r in rows[:limit]]
                elif resource == "metrics":
                    from trainer import metrics_overview

                    data = metrics_overview.build_metrics_overview(
                        c,
                        self.athlete,
                        window_days=days,
                        baseline=baseline,
                        mode=mode,
                        now=now,
                    )
                    tables = [
                        "athlete",
                        "workout",
                        "lift_set",
                        "daily_metrics",
                        "food_log",
                        "bot_state.bodyweight_v1",
                        "bot_state.post_workout_review_v1",
                        "bot_state.athlete_goals_v1",
                    ]
                    refs = [f"metrics:{days}d:{baseline}:{mode}"]
                else:
                    window = None
                    c.execute(
                        """SELECT DISTINCT ON (source) source,status,started_at,finished_at FROM sync_run
                        WHERE athlete_id=%s ORDER BY source,started_at DESC,id DESC""",
                        (self.athlete,),
                    )
                    sources = [dict(r) for r in c.fetchall()]
                    c.execute(
                        """SELECT generated_at,completed_at FROM health_upload_receipt WHERE athlete_id=%s
                        ORDER BY generated_at DESC LIMIT 1""",
                        (self.athlete,),
                    )
                    row = c.fetchone()
                    data = {
                        "latest_source_attempts": sources,
                        "latest_health_upload": dict(row) if row else None,
                    }
                    tables = ["sync_run", "health_upload_receipt"]
                    refs = ["operations:ingestion"]
                c.execute(
                    """SELECT source,max(finished_at) AS last_success_at FROM sync_run
                    WHERE athlete_id=%s AND status='completed' GROUP BY source""",
                    (self.athlete,),
                )
                freshness = [dict(x) for x in c.fetchall()]
        if resource == "health" and external:
            from trainer.trainer_operations import collect_ops

            data["external_checks"] = collect_ops()
            refs.append("operations:external")
        result = clean(
            {
                "query": resource,
                "query_version": 1,
                "calculation_version": METRIC_VERSION,
                "athlete_id": self.athlete,
                "as_of": now.isoformat(),
                "timezone": zone,
                "window": window,
                "units": {
                    "weight": "kg",
                    "distance": "meters",
                    "duration": "minutes",
                    "steps": "total including runs",
                },
                "coverage": {
                    "truncated": truncated,
                    "limitations": [
                        "Missing records are unknown, not zero or symptom-free.",
                        "No prescription or clearance is generated.",
                    ],
                },
                "provenance": {
                    "tables": tables,
                    "last_successful_imports": freshness,
                    "record_refs": refs,
                },
                "data": data,
            }
        )
        result["query_id"] = "query-" + digest(result)[:24]
        result["receipt"] = {
            k: result[k]
            for k in (
                "query_id",
                "query",
                "query_version",
                "calculation_version",
                "athlete_id",
                "as_of",
            )
        }
        result["receipt"].update(
            result_hash=digest(
                {k: v for k, v in result.items() if k not in ("query_id", "receipt")}
            ),
            record_refs=refs,
        )
        return result

    def _options(
        self,
        c,
        start,
        now,
        planned,
        patterns,
        muscles,
        modality,
        location,
        proposed_entries=None,
    ):
        """Library shortlist under the recorded gear/constraints; never a prescription."""
        from trainer import exercise_library
        from trainer.exercise_selection import check_planned, shortlist

        env = self._state(c, "athlete_goals_v1").get("training_environment")
        tables = ["bot_state.athlete_goals_v1.training_environment"]
        if not env:
            return (
                {
                    "status": "training_environment_missing",
                    "next_step": "Record gear and confirmed constraints with scripts/set_training_environment.py",
                },
                [],
                tables,
            )
        library = exercise_library.load()
        refs = ["goal:training_environment:" + str(env.get("revision"))]
        phase_rules = phase_constraints(
            {KEY_PHASES: state_store.injury_phases(c, self.athlete)}
        )
        env = {**env, "constraints": list(env.get("constraints", [])) + phase_rules}
        tables.append("bot_state.injury_phases_v1")
        refs += [r["id"] for r in phase_rules]
        if planned:
            return (
                {
                    "status": "planned_check",
                    "environment_revision": env.get("revision"),
                    "check": check_planned(
                        library, env, list(planned), proposed_entries
                    ),
                },
                refs,
                tables,
            )
        if not patterns and not muscles:
            raise ValueError("options_slot_required")
        from trainer.trainer_core import LIFT_SOURCES

        c.execute(
            """SELECT s.exercise_title, count(DISTINCT s.workout_external_id) AS sessions FROM lift_set s
            JOIN workout w ON w.athlete_id=s.athlete_id AND w.source=s.source AND w.external_id=s.workout_external_id
            WHERE s.athlete_id=%s AND s.source=ANY(%s) AND w.start_time>=%s AND w.end_time<=%s
            GROUP BY s.exercise_title""",
            (self.athlete, list(LIFT_SOURCES), start, now),
        )
        index = exercise_library.name_index(library)
        recent, unresolved = {}, []
        for row in c.fetchall():
            key = exercise_library.resolve(row["exercise_title"], index=index)
            if key:
                recent[key] = recent.get(key, 0) + row["sessions"]
            else:
                unresolved.append(row["exercise_title"])
        data = shortlist(
            library,
            env,
            patterns=tuple(patterns),
            muscles=tuple(muscles),
            modality=modality or None,
            location=location,
            recent=recent,
        )
        data.update(
            status="shortlist",
            environment_revision=env.get("revision"),
            recent_titles_not_in_library=sorted(unresolved),
        )
        return data, refs, tables + ["lift_set", "workout"]

    def _injuries(self, c, zone, today):
        """Tracked phases with what the next step still needs; untracked active concerns."""
        from trainer import exercise_library
        from trainer.injury_phases import (
            RUN_REF,
            checkin_evidence,
            eligibility,
            run_loads,
            session_loads,
        )
        from trainer.trainer_core import LIFT_SOURCES, kind

        book = state_store.injury_phases(c, self.athlete)
        tracked = phase_records({KEY_PHASES: book})
        c.execute(
            "SELECT id,canonical_region,side,source,last_mentioned_date FROM injury_signal "
            "WHERE athlete_id=%s AND status='active' ORDER BY last_mentioned_date DESC,id LIMIT 101",
            (self.athlete,),
        )
        signals = [dict(x) for x in c.fetchall()]
        open_records = [r for r in tracked.values() if r["phase"] != "cleared"]
        sessions, runs = {}, {}
        if open_records:
            since = min(r["phase_since"] for r in open_records)
            c.execute(
                """SELECT w.source, w.external_id,(w.start_time AT TIME ZONE %s)::date AS day,s.exercise_title
                FROM workout w JOIN lift_set s ON s.athlete_id=w.athlete_id AND s.source=w.source
                  AND s.workout_external_id=w.external_id
                WHERE w.athlete_id=%s AND w.source=ANY(%s) AND (w.start_time AT TIME ZONE %s)::date>=%s""",
                (zone, self.athlete, list(LIFT_SOURCES), zone, since),
            )
            for row in c.fetchall():
                ref = f"workout:{row.get('source', 'hevy')}:{row['external_id']}"
                entry = sessions.setdefault(
                    ref, {"date": str(row["day"]), "titles": set()}
                )
                entry["titles"].add(row["exercise_title"])
            # Apple Health runs load a concern through the library's running entries.
            c.execute(
                """SELECT external_id,workout_type,(start_time AT TIME ZONE %s)::date AS day
                FROM workout WHERE athlete_id=%s AND source='apple_health'
                  AND (start_time AT TIME ZONE %s)::date>=%s""",
                (zone, self.athlete, zone, since),
            )
            runs = {
                row["external_id"]: str(row["day"])
                for row in c.fetchall()
                if kind(row) == "run"
            }
        library = exercise_library.load()
        index = exercise_library.name_index(library)
        review = state_store.checkins(c, self.athlete) if open_records else None
        checkin_of = {
            "workout:" + alias: sid
            for sid, x in ((review or {}).get("sessions") or {}).items()
            for alias in x.get("aliases", [])
        }
        result = []
        for r in sorted(tracked.values(), key=lambda x: x["concern_id"]):
            candidates = sorted(
                ref
                for ref, e in sessions.items()
                if e["date"] >= r["phase_since"]
                and session_loads(r, e["titles"], library, index)
            )
            if run_loads(r, library):
                candidates += sorted(
                    RUN_REF + wid
                    for wid, day in runs.items()
                    if day >= r["phase_since"]
                )
            # Workouts sharing a check-in are one session; a lift's ref wins.
            by_checkin = {}
            for ref in candidates:
                by_checkin.setdefault(checkin_of.get(ref, ref), ref)
            loaded = sorted(by_checkin.values())
            item = {**r, "eligibility": eligibility(r, today, loaded)}
            if r["phase"] != "cleared":
                # Check-ins that asked about it: refs to cite, answers in the athlete's words.
                item["checkin_evidence"] = checkin_evidence(r, review)
            result.append(item)
        data = {
            "tracked": result,
            "active_concern_ids": [r["concern_id"] for r in active_concerns(book)],
            "untracked_signals": untracked_signals(book, signals[:100]),
            "_signals_truncated": len(signals) > 100,
            "interpretation": (
                "The tracker decides what is active: every tracked concern not cleared "
                "(active_concern_ids). untracked_signals are injury_signal rows no tracked "
                "concern cites: proposals to confirm with the athlete and track, not active concerns. "
                "Phases advance only on cited, tolerated loaded sessions plus minimum time; "
                "silence never advances. checkin_evidence lists check-ins that asked about "
                "each concern; read the pain number from the athlete's words before citing one, and "
                "cite only entries marked citable. A cited run's or lift's pain report "
                "must be its own check-in's answer about that concern. "
                "Record changes with scripts/injury_phase.py."
            ),
        }
        refs = ["injury_phase:" + r["concern_id"] for r in result]
        return (
            data,
            refs,
            ["bot_state.injury_phases_v1", "injury_signal", "workout", "lift_set"],
        )

    def _state(self, c, key):
        return state_store.read_key(c, self.athlete, key)
