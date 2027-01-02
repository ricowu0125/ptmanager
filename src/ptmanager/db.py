from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ptmanager.timeutil import utc_now


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(
            path,
            timeout=15,
            check_same_thread=False,
            isolation_level=None,
        )
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            # journal_mode 会自己提交事务，所以放在显式事务外面。
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=15000")
            self._create()

    def _create(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_id TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reseed_items (
                source_hash TEXT NOT NULL,
                remote_hash TEXT NOT NULL,
                site_id TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                save_path TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_hash, remote_hash)
            );
            CREATE TABLE IF NOT EXISTS search_log (
                site_id TEXT NOT NULL,
                source_hash TEXT NOT NULL,
                day TEXT NOT NULL,
                PRIMARY KEY (site_id, source_hash, day)
            );
            CREATE TABLE IF NOT EXISTS job_lock (
                kind TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                acquired_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS search_cache (
                idx INTEGER PRIMARY KEY,
                query TEXT NOT NULL,
                site_id TEXT NOT NULL,
                site_name TEXT NOT NULL,
                torrent_id TEXT NOT NULL,
                name TEXT NOT NULL,
                subtitle TEXT NOT NULL,
                size_text TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                seeders INTEGER,
                leechers INTEGER,
                discount TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS site_cookies (
                site_id TEXT PRIMARY KEY,
                cookie TEXT NOT NULL,
                source_hash TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

    def _tx(self, fn: Callable[[], object]) -> object:
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn()
                self.conn.execute("COMMIT")
                return result
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def _read(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(row) for row in rows]

    def add_event(self, kind: str, level: str, message: str, created_at: str) -> None:
        self.add_events([(kind, level, message, created_at)])

    def add_events(self, rows: list[tuple[str, str, str, str]]) -> None:
        if not rows:
            return

        def op() -> None:
            self.conn.executemany(
                "INSERT INTO events(kind, level, message, created_at) VALUES (?, ?, ?, ?)",
                rows,
            )
            self.conn.execute(
                """
                DELETE FROM events
                WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 500)
                """
            )

        self._tx(op)

    def recent_events(self, limit: int = 80) -> list[dict]:
        return self._read(
            "SELECT kind, level, message, created_at FROM events ORDER BY id DESC LIMIT ?",
            (limit,),
        )

    def add_checkin(self, site_id: str, status: str, message: str, created_at: str) -> None:
        self._tx(
            lambda: self.conn.execute(
                "INSERT INTO checkins(site_id, status, message, created_at) VALUES (?, ?, ?, ?)",
                (site_id, status, message, created_at),
            )
        )

    def latest_checkins(self) -> dict[str, dict]:
        rows = self._read(
            """
            SELECT site_id, status, message, created_at
            FROM checkins
            WHERE id IN (SELECT MAX(id) FROM checkins GROUP BY site_id)
            """
        )
        return {row["site_id"]: row for row in rows}

    def save_reseed(
        self,
        *,
        source_hash: str,
        remote_hash: str,
        site_id: str,
        name: str,
        status: str,
        message: str,
        save_path: str,
        now: str,
    ) -> None:
        self._tx(
            lambda: self.conn.execute(
                """
                INSERT INTO reseed_items(
                    source_hash, remote_hash, site_id, name, status, message,
                    save_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_hash, remote_hash) DO UPDATE SET
                    site_id=excluded.site_id,
                    name=excluded.name,
                    status=excluded.status,
                    message=excluded.message,
                    save_path=excluded.save_path,
                    updated_at=excluded.updated_at
                """,
                (source_hash, remote_hash, site_id, name, status, message, save_path, now, now),
            )
        )

    def update_reseed(
        self,
        source_hash: str,
        remote_hash: str,
        *,
        status: str,
        message: str,
        now: str,
    ) -> None:
        self._tx(
            lambda: self.conn.execute(
                """
                UPDATE reseed_items
                SET status=?, message=?, updated_at=?
                WHERE source_hash=? AND remote_hash=?
                """,
                (status, message, now, source_hash, remote_hash),
            )
        )

    def get_reseed(self, source_hash: str, remote_hash: str) -> dict | None:
        rows = self._read(
            "SELECT * FROM reseed_items WHERE source_hash=? AND remote_hash=?",
            (source_hash, remote_hash),
        )
        return rows[0] if rows else None

    def has_remote(self, remote_hash: str) -> bool:
        rows = self._read(
            "SELECT 1 AS ok FROM reseed_items WHERE remote_hash=? LIMIT 1",
            (remote_hash,),
        )
        return bool(rows)

    def reseed_by_status(self, statuses: tuple[str, ...]) -> list[dict]:
        if not statuses:
            return []
        marks = ",".join("?" for _ in statuses)
        return self._read(
            f"SELECT * FROM reseed_items WHERE status IN ({marks}) ORDER BY updated_at",
            statuses,
        )

    def recent_reseed(self, limit: int = 30) -> list[dict]:
        return self._read(
            """
            SELECT source_hash, remote_hash, site_id, name, status, message, save_path, updated_at
            FROM reseed_items
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (limit,),
        )

    def searched(self, site_id: str, source_hash: str, day: str) -> bool:
        rows = self._read(
            "SELECT 1 AS ok FROM search_log WHERE site_id=? AND source_hash=? AND day=?",
            (site_id, source_hash, day),
        )
        return bool(rows)

    def searched_within(self, site_id: str, source_hash: str, since_day: str) -> bool:
        rows = self._read(
            "SELECT 1 AS ok FROM search_log WHERE site_id=? AND source_hash=? AND day>=? LIMIT 1",
            (site_id, source_hash, since_day),
        )
        return bool(rows)

    def mark_searched(self, site_id: str, source_hash: str, day: str) -> None:
        self._tx(
            lambda: self.conn.execute(
                "INSERT OR IGNORE INTO search_log(site_id, source_hash, day) VALUES (?, ?, ?)",
                (site_id, source_hash, day),
            )
        )

    def get_site_cookie(self, site_id: str) -> dict | None:
        rows = self._read(
            "SELECT site_id, cookie, source_hash, updated_at FROM site_cookies WHERE site_id=?",
            (site_id,),
        )
        return rows[0] if rows else None

    def list_site_cookies(self) -> dict[str, dict]:
        rows = self._read("SELECT site_id, cookie, source_hash, updated_at FROM site_cookies")
        return {str(row["site_id"]): row for row in rows}

    def save_site_cookie(self, site_id: str, cookie: str, source_hash: str, now: str) -> None:
        self._tx(
            lambda: self.conn.execute(
                """
                INSERT INTO site_cookies(site_id, cookie, source_hash, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(site_id) DO UPDATE SET
                    cookie=excluded.cookie,
                    source_hash=excluded.source_hash,
                    updated_at=excluded.updated_at
                """,
                (site_id, cookie, source_hash, now),
            )
        )

    def delete_site_cookie(self, site_id: str) -> None:
        self._tx(
            lambda: self.conn.execute(
                "DELETE FROM site_cookies WHERE site_id=?",
                (site_id,),
            )
        )

    def try_lock(self, kind: str, owner: str, stale_minutes: int = 45) -> bool:
        def op() -> bool:
            row = self.conn.execute(
                "SELECT owner, acquired_at FROM job_lock WHERE kind=?",
                (kind,),
            ).fetchone()
            if row is not None:
                acquired = datetime.fromisoformat(row["acquired_at"])
                if acquired.tzinfo is None:
                    acquired = acquired.replace(tzinfo=timezone.utc)
                age = datetime.now(timezone.utc) - acquired
                if age < timedelta(minutes=stale_minutes):
                    return False
                self.conn.execute("DELETE FROM job_lock WHERE kind=?", (kind,))
            self.conn.execute(
                "INSERT INTO job_lock(kind, owner, acquired_at) VALUES (?, ?, ?)",
                (kind, owner, utc_now()),
            )
            return True

        return bool(self._tx(op))

    def active_locks(self, stale_minutes: int = 45) -> list[str]:
        now = datetime.now(timezone.utc)
        active: list[str] = []
        for row in self._read("SELECT kind, acquired_at FROM job_lock", ()):
            acquired = datetime.fromisoformat(row["acquired_at"])
            if acquired.tzinfo is None:
                acquired = acquired.replace(tzinfo=timezone.utc)
            if now - acquired < timedelta(minutes=stale_minutes):
                active.append(str(row["kind"]))
        return active

    def unlock(self, kind: str, owner: str) -> None:
        self._tx(
            lambda: self.conn.execute(
                "DELETE FROM job_lock WHERE kind=? AND owner=?",
                (kind, owner),
            )
        )

    def clear_locks_for_pid(self, pid: int) -> None:
        prefix = f"{pid}-%"
        self._tx(
            lambda: self.conn.execute(
                "DELETE FROM job_lock WHERE owner LIKE ?",
                (prefix,),
            )
        )

    def save_search_results(self, query: str, hits: list, now: str) -> None:
        def op() -> None:
            self.conn.execute("DELETE FROM search_cache")
            rows = [
                (
                    idx,
                    query,
                    hit.site_id,
                    hit.site_name or hit.site_id,
                    hit.torrent_id,
                    hit.name,
                    hit.subtitle,
                    hit.size_text,
                    int(hit.size_bytes or 0),
                    hit.seeders,
                    hit.leechers,
                    hit.discount,
                    now,
                )
                for idx, hit in enumerate(hits, start=1)
            ]
            if rows:
                self.conn.executemany(
                    """
                    INSERT INTO search_cache(
                        idx, query, site_id, site_name, torrent_id, name, subtitle,
                        size_text, size_bytes, seeders, leechers, discount, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )

        self._tx(op)

    def get_search_result(self, idx: int) -> dict | None:
        rows = self._read("SELECT * FROM search_cache WHERE idx=?", (idx,))
        return rows[0] if rows else None

    def list_search_results(self) -> list[dict]:
        return self._read("SELECT * FROM search_cache ORDER BY idx")
