"""
JSON file storage utility.

Replaces the duplicated load_state / save_state / load_*_state / save_*_state
patterns scattered across collectors, digest scripts, and bot scripts.

Usage:
    store = JsonFileStore("data/foo_state.json")
    state = store.load()       # returns {} if missing or unreadable
    state["bar"] = 42
    store.save(state)

For typed dict-of-dict state (the common case in this project):
    store = JsonFileStore("data/foo_state.json", default_factory=dict)
"""
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional, Union

logger = logging.getLogger(__name__)


class JsonFileStore:
    """
    Thin wrapper around a JSON file with safe load/save semantics.

    - load() returns the parsed JSON, or the default value if the file
      doesn't exist / is unreadable / is malformed.
    - save(data) writes atomically-ish (via str path), creating the parent
      directory if needed.
    - All filesystem / parse errors are logged, never raised.
    """

    def __init__(
        self,
        path: Union[str, os.PathLike],
        default_factory: Optional[Callable[[], Any]] = None,
        name: Optional[str] = None,
    ):
        self.path = Path(path)
        self._default_factory = default_factory or (lambda: {})
        # Human-readable name for log messages; falls back to filename.
        self.name = name or self.path.name

    def default(self) -> Any:
        return self._default_factory()

    def load(self) -> Any:
        if not self.path.exists():
            logger.debug(f"JsonFileStore[{self.name}]: file not found, using default")
            return self.default()
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            logger.debug(f"JsonFileStore[{self.name}]: loaded {self.path}")
            return data
        except json.JSONDecodeError as e:
            logger.error(f"JsonFileStore[{self.name}]: invalid JSON in {self.path}: {e}")
            return self.default()
        except Exception as e:
            logger.error(f"JsonFileStore[{self.name}]: error loading {self.path}: {e}")
            return self.default()

    def save(self, data: Any) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            logger.debug(f"JsonFileStore[{self.name}]: saved {self.path}")
            return True
        except Exception as e:
            logger.error(f"JsonFileStore[{self.name}]: error saving {self.path}: {e}")
            return False

    def exists(self) -> bool:
        return self.path.exists()


def load_json(path: Union[str, os.PathLike], default: Any = None) -> Any:
    """Functional convenience wrapper for one-off loads."""
    store = JsonFileStore(path, default_factory=lambda: default)
    return store.load()


def save_json(path: Union[str, os.PathLike], data: Any) -> bool:
    """Functional convenience wrapper for one-off saves."""
    return JsonFileStore(path).save(data)
