"""SQLite persistence for missions, findings, evidence and named artifacts.

The database lives at ``<repo>/.endurance/endurance.db``. Every record is stored
as the model's JSON and validated again on read, so what comes back is equal to
what was saved, and a record that no longer matches its contract fails loudly.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar, overload

from pydantic import BaseModel

from endurance.core.contracts import Evidence, Finding
from endurance.missions.state import Mission

__all__ = ["DB_RELATIVE_PATH", "MissionNotFound", "MissionStore"]

DB_RELATIVE_PATH = Path(".endurance") / "endurance.db"

_ARTIFACT_NAME = re.compile(r"^[a-z][a-z0-9_\-]{0,63}$")

M = TypeVar("M", bound=BaseModel)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS missions (
    id          TEXT PRIMARY KEY,
    project     TEXT NOT NULL,
    state       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    data        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS findings (
    mission_id  TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    id          TEXT NOT NULL,
    data        TEXT NOT NULL,
    PRIMARY KEY (mission_id, id)
);
CREATE TABLE IF NOT EXISTS evidence (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id  TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    metric      TEXT NOT NULL,
    data        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_by_mission ON evidence(mission_id, metric);
CREATE TABLE IF NOT EXISTS artifacts (
    mission_id  TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    data        TEXT NOT NULL,
    PRIMARY KEY (mission_id, name)
);
"""


class MissionNotFound(KeyError):
    pass


class MissionStore:
    """Thread-safe SQLite store.

    One connection is shared between threads and every operation holds a lock,
    so concurrent writes are serialised.
    """

    def __init__(self, repo: str | Path) -> None:
        self.path = Path(repo) / DB_RELATIVE_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        with self._lock:
            self._conn.executescript(_SCHEMA)

    # ------------------------------------------------------------ plumbing

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            else:
                cur.execute("COMMIT")
            finally:
                cur.close()

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> MissionStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _require_mission(self, mission_id: str) -> None:
        if not self._query("SELECT 1 FROM missions WHERE id = ?", (mission_id,)):
            raise MissionNotFound(mission_id)

    # ------------------------------------------------------------ missions

    def save_mission(self, mission: Mission) -> None:
        data = mission.model_dump_json()
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO missions (id, project, state, created_at, updated_at, data)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    project = excluded.project, state = excluded.state,
                    updated_at = excluded.updated_at, data = excluded.data
                """,
                (
                    mission.id,
                    mission.project,
                    mission.state.value,
                    mission.created_at.isoformat(),
                    mission.updated_at.isoformat(),
                    data,
                ),
            )

    def get_mission(self, mission_id: str) -> Mission:
        rows = self._query("SELECT data FROM missions WHERE id = ?", (mission_id,))
        if not rows:
            raise MissionNotFound(mission_id)
        return Mission.model_validate_json(rows[0][0])

    def list_missions(self) -> list[Mission]:
        rows = self._query("SELECT data FROM missions ORDER BY created_at, id")
        return [Mission.model_validate_json(r[0]) for r in rows]

    # ------------------------------------------------------------ findings

    def save_finding(self, finding: Finding) -> None:
        """Insert or replace a finding (keyed by mission and finding id)."""
        self._require_mission(finding.mission_id)
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO findings (mission_id, id, data) VALUES (?, ?, ?)
                ON CONFLICT(mission_id, id) DO UPDATE SET data = excluded.data
                """,
                (finding.mission_id, finding.id, finding.model_dump_json()),
            )

    def get_findings(self, mission_id: str) -> list[Finding]:
        rows = self._query(
            "SELECT data FROM findings WHERE mission_id = ? ORDER BY rowid", (mission_id,)
        )
        return [Finding.model_validate_json(r[0]) for r in rows]

    # ------------------------------------------------------------ evidence

    def add_evidence(self, evidence: Evidence) -> int:
        """Append an evidence record. Evidence is never overwritten. Returns its sequence number."""
        self._require_mission(evidence.mission_id)
        with self._tx() as cur:
            cur.execute(
                "INSERT INTO evidence (mission_id, metric, data) VALUES (?, ?, ?)",
                (evidence.mission_id, evidence.metric, evidence.model_dump_json()),
            )
            return int(cur.lastrowid)

    def get_evidence(self, mission_id: str, metric: str | None = None) -> list[Evidence]:
        if metric is None:
            rows = self._query(
                "SELECT data FROM evidence WHERE mission_id = ? ORDER BY seq", (mission_id,)
            )
        else:
            rows = self._query(
                "SELECT data FROM evidence WHERE mission_id = ? AND metric = ? ORDER BY seq",
                (mission_id, metric),
            )
        return [Evidence.model_validate_json(r[0]) for r in rows]

    # ------------------------------------------------------------ artifacts

    def save_artifact(self, mission_id: str, name: str, value: BaseModel | Any) -> None:
        """Store a named JSON artifact (e.g. "discovery", "baseline", "launch_decision").

        ``value`` is a Pydantic model or plain JSON data (dicts, lists, strings,
        finite numbers, booleans, None). Anything else is rejected.
        """
        if not _ARTIFACT_NAME.match(name):
            raise ValueError(
                f"invalid artifact name {name!r}: use lowercase letters, digits, '_' or '-'"
            )
        if isinstance(value, BaseModel):
            data = value.model_dump_json()
        else:
            try:
                data = json.dumps(value, allow_nan=False, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise TypeError(f"artifact {name!r} is not valid JSON data: {exc}") from exc
        self._require_mission(mission_id)
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO artifacts (mission_id, name, updated_at, data) VALUES (?, ?, ?, ?)
                ON CONFLICT(mission_id, name) DO UPDATE SET
                    updated_at = excluded.updated_at, data = excluded.data
                """,
                (mission_id, name, datetime.now(timezone.utc).isoformat(), data),
            )

    @overload
    def get_artifact(self, mission_id: str, name: str) -> Any: ...
    @overload
    def get_artifact(self, mission_id: str, name: str, model: type[M]) -> M: ...

    def get_artifact(self, mission_id: str, name: str, model: type[M] | None = None) -> Any:
        """Read an artifact. With ``model``, validate it into that type. Raises KeyError if missing."""
        rows = self._query(
            "SELECT data FROM artifacts WHERE mission_id = ? AND name = ?", (mission_id, name)
        )
        if not rows:
            raise KeyError(f"no artifact {name!r} for mission {mission_id!r}")
        raw = rows[0][0]
        return model.model_validate_json(raw) if model is not None else json.loads(raw)

    def list_artifacts(self, mission_id: str) -> list[str]:
        rows = self._query(
            "SELECT name FROM artifacts WHERE mission_id = ? ORDER BY name", (mission_id,)
        )
        return [r[0] for r in rows]
