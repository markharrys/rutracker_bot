"""
Last-run-time persistence helper.

Replaces the get_last_run_time / save_last_run_time pattern duplicated across
send_daily_digest.py, send_homebrew_digest.py and send_swuk_digest.py.

The file format is unchanged so existing data is read transparently:
    {"last_digest_time": "2024-05-28T08:35:12.123456"}
"""
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Union

from utils.json_store import JsonFileStore

logger = logging.getLogger(__name__)


class LastRunTimestamp:
    """
    Tracks the last execution time of a periodic task in a JSON file.

    Format (compatible with existing files):
        {"last_digest_time": "<iso8601>"}
    """

    KEY = "last_digest_time"

    def __init__(self, path: Union[str, Path], default_fallback: timedelta = timedelta(hours=24)):
        self._store = JsonFileStore(path, default_factory=dict, name=str(path))
        self._default_fallback = default_fallback

    def get(self) -> datetime:
        """Return the saved timestamp, or now() - default_fallback if unavailable."""
        if not self._store.exists():
            return datetime.now() - self._default_fallback
        data = self._store.load()
        raw = data.get(self.KEY) if isinstance(data, dict) else None
        if not raw:
            return datetime.now() - self._default_fallback
        try:
            return datetime.fromisoformat(raw)
        except Exception as e:
            logger.error(f"Invalid timestamp in {self._store.path}: {raw} ({e})")
            return datetime.now() - self._default_fallback

    def save(self, ts: Union[datetime, None] = None) -> bool:
        ts = ts or datetime.now()
        return self._store.save({self.KEY: ts.isoformat()})
