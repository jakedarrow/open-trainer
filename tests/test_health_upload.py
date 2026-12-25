"""Upload boundary tests plus real transaction tests on an explicit test DB."""

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import logging
import os
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from trainer.migrate import SchemaError
from trainer.settings import SettingsError
from trainer.server import (
    MAX_BODY,
    UploadError,
    create_app,
    import_batch,
    validate_batch,
)

TOKEN = "test-device-token-" + "x" * 40
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()


def batch():
    now = datetime.now(timezone.utc)
    day = now.astimezone(__import__("zoneinfo").ZoneInfo("America/Los_Angeles")).date()
    return {
        "version": 1,
        "batch_id": str(uuid4()),
        "generated_at": now.isoformat(),
        "files": {
            "daily_workouts.csv": f"workout_id,workout_type,start_date,end_date,duration_min,distance_miles\nw1,Running,{day}T09:00:00-07:00,{day}T09:30:00-07:00,30,3\n",
            "daily_sleep_raw.csv": f"record_id,start_date,end_date,duration_hours,stage\ns1,{day}T00:00:00-07:00,{day}T08:00:00-07:00,8,Core\n",
            "daily_metrics.csv": f"date,step_count\n{day},8000\n",
            "health_alerts_and_safety.csv": "event_id,timestamp,alert_type,details\n",
        },
    }


def request(app, data, **overrides):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    env = {
        "PATH_INFO": "/v1/health/batches",
        "REQUEST_METHOD": "POST",
        "HTTP_AUTHORIZATION": "Bearer " + TOKEN,
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }
    env.update(overrides)
    response = []
    encoded = b"".join(
        app(env, lambda status, headers: response.append((status, dict(headers))))
    )
    return int(response[0][0].split()[0]), json.loads(encoded), response[0][1]


class UploadBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.app = create_app(self.db, TOKEN_HASH, "upload-test")

    def test_authentication_precedes_body_and_database_access(self):
        stream = MagicMock()
        status, _, _ = request(
            self.app,
            batch(),
            HTTP_AUTHORIZATION="Bearer wrong",
            **{"wsgi.input": stream},
        )
        self.assertEqual(status, 401)
        stream.read.assert_not_called()
        self.db.get_connection.assert_not_called()

    def test_length_and_content_type(self):
        for value, expected in [("bad", 411), ("0", 413), (str(MAX_BODY + 1), 413)]:
            self.assertEqual(
                request(self.app, batch(), CONTENT_LENGTH=value)[0], expected
            )
        self.assertEqual(request(self.app, batch(), CONTENT_TYPE="text/plain")[0], 415)
        self.assertEqual(request(self.app, b"{}", CONTENT_LENGTH="10")[0], 400)

    def test_health_and_unknown_routes(self):
        self.assertEqual(
            request(self.app, b"", PATH_INFO="/healthz", REQUEST_METHOD="GET")[0], 200
        )
        self.assertEqual(request(self.app, b"", PATH_INFO="/wrong")[0], 404)
        self.db.get_connection.assert_not_called()

    def test_a_database_that_does_not_fit_is_refused_before_importing(self):
        logging.disable(logging.NOTSET)  # the jobs' own tests turn logging off
        problem = SchemaError("this database is missing 010_x.sql")
        with (
            patch("trainer.migrate.check", side_effect=problem),
            patch("trainer.server.import_batch") as importer,
            patch("trainer.server.SyncRunRepository") as repo_cls,
            self.assertLogs("trainer.server", "ERROR") as logs,
        ):
            repo_cls.return_value.start_sync_run.return_value = 42
            status, payload, _ = request(self.app, batch())
        self.assertEqual((status, payload["error"]), (503, "service_unavailable"))
        self.assertIn("010_x.sql", logs.output[0])
        importer.assert_not_called()
        repo_cls.return_value.start_sync_run.assert_called_once_with(
            "upload-test", "apple_health", trigger_type="direct_upload"
        )
        repo_cls.return_value.finish_sync_run.assert_called_once_with(
            42, status="failed", error_message="schema_mismatch"
        )

    def test_a_schema_failure_on_a_checkin_reply_records_no_sync_run(self):
        logging.disable(logging.NOTSET)
        reply = {"message_id": "m1", "text": "Felt good"}
        with (
            patch("trainer.migrate.check", side_effect=SchemaError("missing 010")),
            patch("trainer.server.SyncRunRepository") as repo_cls,
            self.assertLogs("trainer.server", "ERROR"),
        ):
            status, payload, _ = request(
                self.app, reply, PATH_INFO="/v1/checkins/reply"
            )
        self.assertEqual((status, payload["error"]), (503, "service_unavailable"))
        repo_cls.assert_not_called()

    def test_a_settings_failure_is_recorded_for_the_last_uploading_athlete(self):
        cursor = self.db.get_cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"athlete_id": "upload-test"}
        with (
            patch("trainer.migrate.check"),
            patch(
                "trainer.server.upload_athlete", side_effect=SettingsError("missing")
            ),
            patch("trainer.server.SyncRunRepository") as repo_cls,
        ):
            repo_cls.return_value.start_sync_run.return_value = 42
            status, _, _ = request(create_app(self.db, token_hash=TOKEN_HASH), batch())
        self.assertEqual(status, 503)
        repo_cls.return_value.start_sync_run.assert_called_once_with(
            "upload-test", "apple_health", trigger_type="direct_upload"
        )
        repo_cls.return_value.finish_sync_run.assert_called_once_with(
            42, status="failed", error_message="service_unavailable"
        )

    def test_readyz_checks_config_and_schema_without_leaking_errors(self):
        logging.disable(logging.NOTSET)
        with patch("trainer.migrate.check") as check:
            status, payload, _ = request(
                self.app, b"", PATH_INFO="/readyz", REQUEST_METHOD="GET"
            )
        self.assertEqual((status, payload), (200, {"status": "ok"}))
        check.assert_called_once_with(self.db)

        with (
            patch(
                "trainer.migrate.check",
                side_effect=SchemaError("missing 001_initial_schema.sql"),
            ),
            patch("trainer.server.SyncRunRepository") as repo_cls,
            self.assertLogs("trainer.server", "ERROR") as logs,
        ):
            status, payload, headers = request(
                self.app, b"", PATH_INFO="/readyz", REQUEST_METHOD="GET"
            )
        self.assertEqual((status, payload["error"]), (503, "service_unavailable"))
        self.assertEqual(headers["Retry-After"], "15")
        self.assertNotIn("001_initial_schema.sql", json.dumps(payload))
        self.assertIn("001_initial_schema.sql", logs.output[0])
        repo_cls.assert_not_called()

        with patch.dict(os.environ, {"HEALTH_UPLOAD_TOKEN_SHA256": ""}):
            status, payload, _ = request(
                create_app(self.db, athlete="upload-test"),
                b"",
                PATH_INFO="/readyz",
                REQUEST_METHOD="GET",
            )
        self.assertEqual((status, payload["error"]), (503, "service_unavailable"))

    @patch("trainer.migrate.check")
    def test_success_and_private_error_redaction(self, check):
        with patch("trainer.server.import_batch", return_value={"status": "completed"}):
            status, payload, headers = request(self.app, batch())
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
        with patch(
            "trainer.server.import_batch",
            side_effect=RuntimeError("private sql password"),
        ):
            status, payload, _ = request(self.app, batch())
            self.assertEqual(status, 503)
            self.assertNotIn("private", json.dumps(payload))

    def test_missing_configuration_fails_closed(self):
        with patch.dict(os.environ, {"HEALTH_UPLOAD_TOKEN_SHA256": ""}):
            self.assertEqual(request(create_app(self.db), batch())[0], 503)

    def test_complete_batch_required_and_no_path_traversal(self):
        for alteration in (
            "missing",
            "extra",
            "nonstring",
            "invalid_uuid",
            "invalid_date",
            "old",
            "future",
            "alerts",
        ):
            value = batch()
            if alteration == "missing":
                value["files"].pop("daily_metrics.csv")
            if alteration == "extra":
                value["files"]["../escape"] = "bad"
            if alteration == "nonstring":
                value["files"]["daily_metrics.csv"] = None
            if alteration == "invalid_uuid":
                value["batch_id"] = "bad"
            if alteration == "invalid_date":
                value["generated_at"] = "2026-01-01"
            if alteration == "old":
                value["generated_at"] = (
                    datetime.now(timezone.utc) - timedelta(days=3)
                ).isoformat()
            if alteration == "future":
                value["generated_at"] = (
                    datetime.now(timezone.utc) + timedelta(days=3)
                ).isoformat()
            if alteration == "alerts":
                value["files"]["health_alerts_and_safety.csv"] = "bad\n"
            with self.subTest(alteration=alteration), self.assertRaises(UploadError):
                validate_batch(json.dumps(value))
        with self.assertRaises(UploadError):
            validate_batch(b"\xff")

    def test_invalid_csv_never_opens_a_transaction(self):
        value = batch()
        value["files"]["daily_metrics.csv"] = "date,step_count\n2001-01-01,8000\n"
        with self.assertRaises(UploadError):
            import_batch(self.db, "upload-test", json.dumps(value))
        self.db.get_connection.assert_not_called()


@unittest.skipUnless(
    os.environ.get("HEALTH_UPLOAD_TEST_DATABASE_URL"),
    "requires an explicit isolated test database",
)
class UploadTransactionTests(unittest.TestCase):
    def setUp(self):
        from trainer.db import Database

        self.db = Database(os.environ["HEALTH_UPLOAD_TEST_DATABASE_URL"])
        self.athlete = "upload-test-" + uuid4().hex
        with self.db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO athlete (athlete_id,name) VALUES (%s,%s)",
                (self.athlete, "Synthetic upload test"),
            )
        self.addCleanup(self.cleanup)

    def cleanup(self):
        with self.db.get_cursor() as cur:
            cur.execute(
                "DELETE FROM health_upload_receipt WHERE athlete_id=%s", (self.athlete,)
            )
            cur.execute("DELETE FROM athlete WHERE athlete_id=%s", (self.athlete,))
        self.db.close()

    def count(self, table):
        self.assertIn(
            table,
            (
                "workout",
                "daily_metrics",
                "sync_run",
                "raw_payload",
                "health_upload_receipt",
            ),
        )
        with self.db.get_cursor() as cur:
            cur.execute(
                f"SELECT count(*) AS n FROM {table} WHERE athlete_id=%s",
                (self.athlete,),
            )
            return cur.fetchone()["n"]

    def test_full_import_retry_receipt_and_older_batch(self):
        value = batch()
        body = json.dumps(value)
        first = import_batch(self.db, self.athlete, body)
        second = import_batch(self.db, self.athlete, body)
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(self.count("workout"), 1)
        self.assertEqual(self.count("daily_metrics"), 1)
        self.assertEqual(self.count("sync_run"), 1)
        self.assertEqual(self.count("raw_payload"), 1)
        value["files"]["daily_metrics.csv"] = value["files"][
            "daily_metrics.csv"
        ].replace("8000", "9000")
        with self.assertRaises(UploadError) as error:
            import_batch(self.db, self.athlete, json.dumps(value))
        self.assertEqual(error.exception.code, "batch_id_reused")
        value["batch_id"] = str(uuid4())
        value["generated_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).isoformat()
        with self.assertRaises(UploadError) as error:
            import_batch(self.db, self.athlete, json.dumps(value))
        self.assertEqual(error.exception.code, "superseded_batch")

    def test_repository_failure_rolls_back_workouts_and_success_markers(self):
        from trainer.sync_service import SyncService

        def broken_service(db):
            service = SyncService(db)
            service.metrics_repo.upsert_daily_metrics = MagicMock(
                side_effect=RuntimeError("synthetic failure")
            )
            return service

        with (
            patch("trainer.server.SyncService", side_effect=broken_service),
            self.assertRaises(UploadError),
        ):
            import_batch(self.db, self.athlete, json.dumps(batch()))
        for table in (
            "workout",
            "daily_metrics",
            "sync_run",
            "raw_payload",
            "health_upload_receipt",
        ):
            self.assertEqual(self.count(table), 0)

    def test_advisory_lock_blocks_concurrent_import(self):
        with self.db.get_cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"trainer:ingestion:{self.athlete}",),
            )
            with self.assertRaises(UploadError) as error:
                import_batch(self.db, self.athlete, json.dumps(batch()))
            self.assertEqual(error.exception.code, "sync_busy")
        self.assertEqual(self.count("workout"), 0)


if __name__ == "__main__":
    unittest.main()
