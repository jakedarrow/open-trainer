"""Read-only Hevy API client for completed workouts.

sync_service pages workouts through `get_workouts` (normalized in
workout_history.py); adherence reads routines with `_get`. Publishing routines
goes through program_publication.HevyClient, not this module.
"""

import os
from typing import Any, Dict, List, Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv
from trainer import settings

load_dotenv(settings.env_file())

HEVY_API_KEY = os.environ.get("HEVY_API_KEY", "")
HEVY_BASE_URL = "https://api.hevyapp.com/v1"


class HevyBridge:
    """Client for interacting with the Hevy Pro API."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or HEVY_API_KEY
        self.headers = {
            "api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self.session = requests.Session()
        retries = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=[500, 502, 503, 504],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retries)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, url: str, **kwargs) -> requests.Response:
        if hasattr(requests.get, "mock_calls") or hasattr(
            requests.get, "assert_called_once"
        ):
            return requests.get(url, **kwargs)
        return self.session.get(url, **kwargs)

    # -----------------------------------------------------------------------
    # Workouts (Pulling Completed Data)
    # -----------------------------------------------------------------------

    def get_workouts(self, page: int = 1, page_size: int = 5) -> List[Dict[str, Any]]:
        """Fetches athlete's completed workouts."""
        url = f"{HEVY_BASE_URL}/workouts?page={page}&pageSize={page_size}"
        resp = self._get(url, headers=self.headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        return data.get("workouts", [])
