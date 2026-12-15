"""A run's record, and the two ways to keep it.

The pipeline is written against a small interface: ``step`` runs a function once and
remembers its result, and ``wait_for`` waits for a named signal from outside (a person's
approval). Run it again with the same record and every finished step returns what it
returned before, so the run continues at the first step that has no result.

``FileContext`` keeps the record in one JSON file and needs nothing else. For several
workers, leases and crash recovery, the same pipeline runs on steadfast, whose
``Context`` has the same two methods (see ``relay.durable``).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol


class Context(Protocol):
    def step(self, name: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any: ...

    def wait_for(self, name: str, timeout_s: float | None = None) -> Any: ...


class Paused(Exception):
    """The run is waiting for a signal. Send it, then run again."""

    def __init__(self, waiting_for: str) -> None:
        super().__init__(f"waiting for {waiting_for}")
        self.waiting_for = waiting_for


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"steps": [], "signals": {}, "waiting_for": None}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _save(path: Path, data: dict[str, Any]) -> None:
    """Write to a temporary file and rename, so a crash never leaves half a record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(path.suffix + ".tmp")
    scratch.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    os.replace(scratch, path)


class FileContext:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._data = _load(path)
        self.replayed = 0
        self.executed = 0

    def _find(self, name: str) -> dict[str, Any] | None:
        return next((s for s in self._data["steps"] if s["name"] == name), None)

    def step(self, name: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        recorded = self._find(name)
        if recorded is not None:
            self.replayed += 1
            return recorded["result"]
        started = time.time()
        result = fn(*args, **kwargs)
        # Round-trip through JSON now, so a replay returns exactly what the first run saw.
        result = json.loads(json.dumps(result))
        self._data["steps"].append(
            {"name": name, "result": result, "seconds": round(time.time() - started, 1)}
        )
        self._data["waiting_for"] = None
        _save(self.path, self._data)
        self.executed += 1
        return result

    def wait_for(self, name: str, timeout_s: float | None = None) -> Any:
        self._data = {**_load(self.path), "steps": self._data["steps"]}
        if name in self._data["signals"]:
            return self._data["signals"][name]
        self._data["waiting_for"] = name
        _save(self.path, self._data)
        raise Paused(name)

    def finish(self, result: dict[str, Any]) -> None:
        self._data["result"] = result
        self._data["waiting_for"] = None
        _save(self.path, self._data)


def signal(path: Path, name: str, payload: Any) -> None:
    """Record a signal for a run kept in a file."""
    data = _load(path)
    data["signals"][name] = payload
    _save(path, data)


def read(path: Path) -> dict[str, Any]:
    return _load(path)
