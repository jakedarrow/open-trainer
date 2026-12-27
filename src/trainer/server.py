"""Authenticated, bounded, atomic Apple Health uploads. WSGI: application.

Only token hashes are configured on the server; no health data or credentials
are written to HTTP logs. The existing CSV parsers remain the source of truth.
"""

from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import parse_qs
from uuid import UUID

from psycopg2.extras import RealDictCursor

from trainer.cloud_ingestion import ExportError, validate_exports
from trainer.db import Database, SyncRunRepository
from trainer.sync_service import SyncService
from trainer.running_workout_delivery import read_running_workouts
from trainer import garmin_workouts, migrate, mobile_api, settings

logging.getLogger("sync_service").disabled = True

MAX_BODY = 16 * 1024 * 1024
GARMIN_LIST = "/v1/garmin/workouts"
GARMIN_FILE = re.compile(r"/v1/garmin/workouts/([0-9a-fA-F-]{36})\.fit")
FILES = frozenset(
    (
        "daily_workouts.csv",
        "daily_metrics.csv",
        "daily_sleep_raw.csv",
        "health_alerts_and_safety.csv",
    )
)


def upload_athlete():
    """The athlete uploads are stored under: ``health.upload_athlete``
    (``HEALTH_UPLOAD_ATHLETE``), else ``athlete.id``."""
    return (
        os.environ.get("HEALTH_UPLOAD_ATHLETE")
        or settings.get("health", "upload_athlete")
        or settings.athlete_id()
    )


def failure_athlete(database, athlete=None):
    """Who a failed upload is recorded for, even when the settings are what broke.

    The server stores uploads for one athlete, so without usable settings the
    athlete of the latest accepted upload is the right one.
    """
    try:
        return athlete or upload_athlete()
    except settings.SettingsError:
        with database.get_cursor() as cur:
            cur.execute(
                "SELECT athlete_id FROM health_upload_receipt ORDER BY completed_at DESC LIMIT 1"
            )
            return cur.fetchone()["athlete_id"]


class UploadError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


class TransactionDatabase:
    """Make every repository use one transaction, including success markers."""

    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def get_cursor(self, cursor_factory=RealDictCursor):
        # Recover locally so SyncService can record a caught SQL failure. The
        # enclosing import still rolls everything back when its result fails.
        with self.connection.cursor(cursor_factory=cursor_factory) as cur:
            cur.execute("SAVEPOINT repository_operation")
            try:
                yield cur
                cur.execute("RELEASE SAVEPOINT repository_operation")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT repository_operation")
                cur.execute("RELEASE SAVEPOINT repository_operation")
                raise


def validate_batch(body, now=None):
    now = now or datetime.now(timezone.utc)
    try:
        batch = json.loads(body)
        if not isinstance(batch, dict) or batch.get("version") != 1:
            raise ValueError()
        batch_id = str(UUID(batch["batch_id"]))
        generated = datetime.fromisoformat(batch["generated_at"].replace("Z", "+00:00"))
        if generated.tzinfo is None or not now - timedelta(
            hours=48
        ) <= generated <= now + timedelta(minutes=5):
            raise ValueError()
        files = batch["files"]
        if not isinstance(files, dict) or set(files) != FILES:
            raise ValueError()
        if any(
            not isinstance(value, str) or "\x00" in value for value in files.values()
        ):
            raise ValueError()
        # Alerts are preserved with the batch even though the existing importer
        # currently materializes only workouts, sleep and daily metrics.
        reader = csv.DictReader(
            io.StringIO(files["health_alerts_and_safety.csv"]), strict=True
        )
        required = {"event_id", "timestamp", "alert_type", "details"}
        if not required <= set(reader.fieldnames or []):
            raise ValueError()
        seen = set()
        for row in reader:
            if None in row or any(
                row.get(k) in (None, "") for k in required - {"details"}
            ):
                raise ValueError()
            stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            if stamp.tzinfo is None or row["event_id"] in seen:
                raise ValueError()
            seen.add(row["event_id"])
        digest = hashlib.sha256(
            json.dumps(batch, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return batch_id, generated, files, digest
    except (ValueError, TypeError, KeyError, AttributeError, csv.Error, UnicodeError):
        raise UploadError(422, "invalid_batch") from None


def import_batch(db, athlete, body):
    batch_id, generated, files, digest = validate_batch(body)
    with tempfile.TemporaryDirectory(prefix="health-upload-") as directory:
        for name, value in files.items():
            (Path(directory) / name).write_text(value, encoding="utf-8")
        try:
            validate_exports(directory)
        except (ExportError, ValueError, csv.Error, UnicodeError):
            raise UploadError(422, "invalid_exports") from None
        with db.get_connection() as connection:
            bound = TransactionDatabase(connection)
            with bound.get_cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '90s'")
                cur.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS acquired",
                    (f"trainer:ingestion:{athlete}",),
                )
                if not cur.fetchone()["acquired"]:
                    raise UploadError(409, "sync_busy")
                cur.execute(
                    "SELECT payload_sha256, result FROM health_upload_receipt WHERE athlete_id=%s AND batch_id=%s",
                    (athlete, batch_id),
                )
                receipt = cur.fetchone()
                if receipt:
                    if not hmac.compare_digest(receipt["payload_sha256"], digest):
                        raise UploadError(409, "batch_id_reused")
                    return receipt["result"]
                cur.execute(
                    "SELECT max(generated_at) AS latest FROM health_upload_receipt WHERE athlete_id=%s",
                    (athlete,),
                )
                latest = cur.fetchone()["latest"]
                if latest and generated <= latest:
                    raise UploadError(409, "superseded_batch")
            service = SyncService(bound)
            if not service.athlete_repo.get_athlete(athlete):
                raise UploadError(503, "athlete_unavailable")
            result = service.sync_apple_health(
                athlete, trigger_type="direct_upload", source_dir=Path(directory)
            )
            if result.get("status") != "completed":
                raise UploadError(503, "import_failed")
            completed = datetime.now(timezone.utc).isoformat(timespec="seconds")
            result = {
                k: v
                for k, v in result.items()
                if k
                in {"status", "workouts_new", "workouts_updated", "metrics_updated"}
            }
            result.update(batch_id=batch_id, completed_at=completed)
            with bound.get_cursor() as cur:
                cur.execute(
                    "INSERT INTO health_upload_receipt (athlete_id,batch_id,payload_sha256,generated_at,result) VALUES (%s,%s,%s,%s,%s::jsonb)",
                    (athlete, batch_id, digest, generated, json.dumps(result)),
                )
                cur.execute(
                    "INSERT INTO raw_payload (athlete_id,source,payload,expires_at) VALUES (%s,'apple_health',%s::jsonb,NOW()+INTERVAL '90 days')",
                    (athlete, json.dumps({"batch_id": batch_id, "files": files})),
                )
            return result


def create_app(db=None, token_hash=None, athlete=None):
    database = db

    def app(environ, start_response):
        nonlocal database
        status, payload = 200, {"status": "ok"}
        importing = False
        sync_error = None
        try:
            path, method = environ.get("PATH_INFO"), environ.get("REQUEST_METHOD")
            garmin_file = GARMIN_FILE.fullmatch(path or "") if method == "GET" else None
            if path == "/healthz" and method == "GET":
                pass
            elif path == "/readyz" and method == "GET":
                expected = token_hash or os.environ.get(
                    "HEALTH_UPLOAD_TOKEN_SHA256", ""
                )
                if len(expected) != 64:
                    raise UploadError(503, "service_unavailable")
                _ = athlete or upload_athlete()
                database = database or Database(os.environ["DATABASE_URL"])
                migrate.check(database)
            elif not garmin_file and (path, method) not in {
                ("/v1/status", "GET"),
                ("/v1/health/batches", "POST"),
                ("/v1/training/running-workouts", "GET"),
                ("/v1/training/week", "GET"),
                ("/v1/checkins/pending", "GET"),
                ("/v1/checkins/reply", "POST"),
                ("/v1/bodyweight", "POST"),
                ("/v1/profile", "POST"),
                ("/v1/exercises", "GET"),
                ("/v1/lifts/workouts", "POST"),
                ("/v1/lifts/history", "GET"),
                ("/v1/runs/history", "GET"),
                ("/v1/nutrition/today", "GET"),
                ("/v1/nutrition/log", "POST"),
                ("/v1/metrics/overview", "GET"),
                (GARMIN_LIST, "GET"),
            }:
                raise UploadError(404, "not_found")
            else:
                expected = token_hash or os.environ.get(
                    "HEALTH_UPLOAD_TOKEN_SHA256", ""
                )
                if len(expected) != 64:
                    raise UploadError(503, "upload_unconfigured")
                authorization = environ.get("HTTP_AUTHORIZATION", "")
                scheme, _, token = authorization.partition(" ")
                accepted = [expected]
                if garmin_file or path == GARMIN_LIST:
                    # A Garmin watch has its own token, good only for these two.
                    own = garmin_workouts.watch_token(expected)
                    accepted.append(hashlib.sha256(own.encode()).hexdigest())
                given = hashlib.sha256(token.encode()).hexdigest()
                if (
                    scheme != "Bearer"
                    or not token
                    or not any([hmac.compare_digest(given, one) for one in accepted])
                ):
                    raise UploadError(401, "unauthorized")
                if method == "GET":
                    database = database or Database(os.environ["DATABASE_URL"])
                    migrate.check(database)
                    target_athlete = athlete or upload_athlete()
                    if garmin_file:
                        payload = garmin_workouts.read_garmin_workout_file(
                            database, target_athlete, garmin_file[1].lower()
                        )
                        if payload is None:
                            raise UploadError(404, "not_found")
                    elif path == GARMIN_LIST:
                        payload = garmin_workouts.read_garmin_workouts(
                            database, target_athlete
                        )
                    elif path == "/v1/status":
                        payload = mobile_api.read_status(database, target_athlete)
                    elif path == "/v1/training/week":
                        payload = mobile_api.read_approved_week(
                            database, target_athlete
                        )
                    elif path == "/v1/checkins/pending":
                        payload = mobile_api.read_pending_checkins(
                            database, target_athlete
                        )
                    elif path == "/v1/exercises":
                        payload = mobile_api.read_exercises(database, target_athlete)
                    elif path == "/v1/lifts/history":
                        qs = parse_qs(environ.get("QUERY_STRING", ""))
                        limit = (qs.get("limit") or ["20"])[0]
                        ex_id = (qs.get("exercise_id") or [None])[0]
                        payload = mobile_api.read_lifts_history(
                            database, target_athlete, limit=limit, exercise_id=ex_id
                        )
                    elif path == "/v1/runs/history":
                        qs = parse_qs(environ.get("QUERY_STRING", ""))
                        limit = (qs.get("limit") or ["20"])[0]
                        payload = mobile_api.read_runs_history(
                            database, target_athlete, limit=limit
                        )
                    elif path == "/v1/nutrition/today":
                        payload = mobile_api.read_nutrition_today(
                            database, target_athlete
                        )
                    elif path == "/v1/metrics/overview":
                        qs = parse_qs(environ.get("QUERY_STRING", ""))
                        window = (qs.get("window") or ["90d"])[0]
                        baseline = (qs.get("baseline") or ["trained"])[0]
                        mode = (qs.get("mode") or ["current"])[0]
                        payload = mobile_api.read_metrics_overview(
                            database,
                            target_athlete,
                            window=window,
                            baseline=baseline,
                            mode=mode,
                        )
                    else:
                        payload = read_running_workouts(database, target_athlete)
                else:
                    if (
                        environ.get("CONTENT_TYPE", "").split(";")[0]
                        != "application/json"
                    ):
                        raise UploadError(415, "json_required")
                    try:
                        length = int(environ.get("CONTENT_LENGTH", ""))
                    except ValueError:
                        raise UploadError(411, "length_required") from None
                    max_len = (
                        MAX_BODY
                        if path == "/v1/health/batches"
                        else mobile_api.MAX_LIFT_WORKOUT_BODY
                        if path == "/v1/lifts/workouts"
                        else mobile_api.MAX_CHECKIN_BODY
                        if path == "/v1/checkins/reply"
                        else mobile_api.MAX_PROFILE_BODY
                        if path == "/v1/profile"
                        else mobile_api.MAX_BODYWEIGHT_BODY
                    )
                    if length <= 0 or length > max_len:
                        raise UploadError(413, "batch_too_large")
                    body = environ["wsgi.input"].read(length)
                    if len(body) != length:
                        raise UploadError(400, "incomplete_body")
                    # Only health uploads record a failed apple_health sync run.
                    importing = path == "/v1/health/batches"
                    database = database or Database(os.environ["DATABASE_URL"])
                    migrate.check(database)
                    target_athlete = athlete or upload_athlete()
                    if path == "/v1/health/batches":
                        payload = import_batch(database, target_athlete, body)
                    elif path == "/v1/lifts/workouts":
                        payload = mobile_api.record_lift_workout(
                            database, target_athlete, body
                        )
                    elif path == "/v1/nutrition/log":
                        payload = mobile_api.record_food_log(
                            database, target_athlete, body
                        )
                    elif path == "/v1/checkins/reply":
                        payload = mobile_api.record_checkin_reply(
                            database, target_athlete, body
                        )
                    elif path == "/v1/profile":
                        payload = mobile_api.update_profile(
                            database, target_athlete, body
                        )
                    else:
                        payload = mobile_api.record_bodyweight(
                            database, target_athlete, body
                        )
        except (UploadError, mobile_api.MobileAPIError) as exc:
            status, payload = exc.status, {"status": "failed", "error": exc.code}
        except settings.SettingsError as exc:
            # The message names the missing or bad setting; it holds no secrets.
            logging.getLogger(__name__).error("settings: %s", exc)
            status, payload = 503, {"status": "failed", "error": "service_unavailable"}
        except migrate.SchemaError as exc:
            logging.getLogger(__name__).error("database: %s", exc)
            sync_error = "schema_mismatch"
            status, payload = 503, {"status": "failed", "error": "service_unavailable"}
        except Exception:  # noqa: BLE001 - any import error returns a sanitized 503
            # Never echo SQL, credentials, or health records to clients/logs.
            status, payload = 503, {"status": "failed", "error": "service_unavailable"}
        if importing and database is not None and status >= 422:
            # The failed import rolled back (or failed pre-import checks like
            # schema validation). Record a sanitized failure for diagnostics.
            try:
                repository = SyncRunRepository(database)
                run_id = repository.start_sync_run(
                    failure_athlete(database, athlete),
                    "apple_health",
                    trigger_type="direct_upload",
                )
                repository.finish_sync_run(
                    run_id,
                    status="failed",
                    error_message=sync_error or payload["error"],
                )
            except Exception:  # noqa: BLE001 - best-effort failure record; the response still goes out
                pass
        from http import HTTPStatus

        is_file = isinstance(payload, bytes)
        encoded = payload if is_file else json.dumps(payload).encode()
        headers = [
            ("Content-Type", "application/fit" if is_file else "application/json"),
            ("Content-Length", str(len(encoded))),
            ("Cache-Control", "no-store"),
        ]
        if status in (409, 503):
            headers.append(("Retry-After", "15"))
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [encoded]

    return app


application = create_app()
