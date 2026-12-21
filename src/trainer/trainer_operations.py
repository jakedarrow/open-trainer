"""Read-only external operational metadata; used only when requested."""

from datetime import datetime, timezone
import json
import subprocess
import requests

from trainer import settings
from trainer.trainer_metrics import fields

UTC = timezone.utc
WORKFLOWS = (
    "workout-reviews.yml",
    "ingestion.yml",
    "validate-ingestion.yml",
    "render-deploy-retry.yml",
)


def github_metadata(repo):
    def get(path):
        r = subprocess.run(
            ["gh", "api", f"repos/{repo}/" + path],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if r.returncode:
            raise RuntimeError("github_metadata_unavailable")
        return json.loads(r.stdout)

    result = {"status": "checked", "workflows": {}}
    for name in WORKFLOWS:
        try:
            response = get(f"actions/workflows/{name}/runs?branch=main&per_page=5")
            runs = [
                fields(
                    r,
                    (
                        "id",
                        "status",
                        "conclusion",
                        "created_at",
                        "updated_at",
                        "html_url",
                        "event",
                        "head_sha",
                    ),
                )
                for r in response["workflow_runs"]
            ]
            info = {
                "latest": runs[0] if runs else None,
                "last_success": next(
                    (r for r in runs if r["conclusion"] == "success"), None
                ),
                "last_scheduled": next(
                    (r for r in runs if r.get("event") == "schedule"), None
                ),
            }
            if name == "workout-reviews.yml":
                config = get("actions/variables/WORKOUT_REVIEWS_ENABLED")
                workflow = get("actions/workflows/" + name)
                info["enabled"] = (
                    config.get("value") == "true" and workflow.get("state") == "active"
                )
            result["workflows"][name] = info
        except (RuntimeError, ValueError, subprocess.SubprocessError, OSError):
            result["workflows"][name] = {"status": "unavailable"}
    if any(v.get("status") == "unavailable" for v in result["workflows"].values()):
        result["status"] = "partial"
    return result


def _ops_setting(key):
    try:
        return settings.get("ops", key)
    except settings.SettingsError:
        return None


def collect_ops(repo=None, enabled=True, upload_health_url=None):
    if not enabled:
        return {
            "github": {"status": "not_checked"},
            "upload_health": {"status": "not_checked"},
        }
    repo = repo if repo is not None else _ops_setting("github_repo")
    upload_health_url = (
        upload_health_url
        if upload_health_url is not None
        else _ops_setting("upload_health_url")
    )
    ops = {
        "github": (github_metadata(repo) if repo else {"status": "not_configured"}),
        "checked_at": datetime.now(UTC).isoformat(),
    }
    if not upload_health_url:
        ops["upload_health"] = {"status": "not_configured"}
        return ops
    try:
        r = requests.get(
            upload_health_url,
            timeout=25,
            allow_redirects=False,
        )
        ops["upload_health"] = {
            "status": (
                "healthy"
                if r.status_code == 200 and r.json().get("status") in ("ok", "healthy")
                else "unconfirmed"
            ),
            "http_status": r.status_code,
        }
    except (requests.RequestException, ValueError):
        ops["upload_health"] = {"status": "unavailable"}
    return ops
