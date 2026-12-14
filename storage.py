"""
storage.py
SQLite-backed state store.

Why not seen_jobs.json
------------------------
A single flat JSON file has three real problems at this pipeline's scale
(thousands of rows, growing daily, cron-driven):
  1. No atomicity -- a crash or overlapping cron run mid-write can truncate
     or corrupt the file, silently wiping dedup history.
  2. No indexing -- "which seen jobs are still open and closing within 48h"
     requires loading and scanning the entire file every run.
  3. No schema -- nothing stops a future field rename from silently breaking
     old entries.

SQLite (stdlib, zero extra infra, WAL mode for crash-safety) fixes all three
while still being a single portable file, which matters if you deploy this
via GitHub Actions and commit the DB file back to the repo (see README).
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import config

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    web_sifra       TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    employer        TEXT,
    location_raw    TEXT,
    deadline_date   TEXT,              -- ISO date, NULL = open-ended
    foreign_score   INTEGER NOT NULL,
    location_score  INTEGER NOT NULL,
    matched_keywords TEXT,             -- comma-joined, for debugging/audit
    detail_url      TEXT,
    first_seen_at   TEXT NOT NULL,     -- ISO datetime
    digest_day      INTEGER,           -- 1..6 for the initial bootstrap, else NULL
    notified_at     TEXT,              -- ISO datetime, NULL until dispatched
    shortage_match  INTEGER NOT NULL DEFAULT 0,
    shortage_occupations TEXT,         -- comma-joined UV occupation ids
    category_label  TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_deadline ON jobs (deadline_date);
CREATE INDEX IF NOT EXISTS idx_jobs_notified ON jobs (notified_at);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspected (
    web_sifra         TEXT PRIMARY KEY,
    title             TEXT,
    employer          TEXT,
    location_raw      TEXT,
    deadline_raw      TEXT,
    detail_url        TEXT,
    category_label    TEXT,
    listed_at         TEXT NOT NULL,
    detail_fetched    INTEGER NOT NULL DEFAULT 0,
    detail_fetched_at TEXT,
    matched           INTEGER,
    skip_reason       TEXT
);
CREATE INDEX IF NOT EXISTS idx_inspected_pending
    ON inspected (detail_fetched, listed_at, web_sifra);
CREATE TABLE IF NOT EXISTS scrape_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at           TEXT NOT NULL,
    list_completed_at    TEXT,
    details_completed_at TEXT,
    notify_completed_at  TEXT
);
CREATE TABLE IF NOT EXISTS scrape_categories (
    run_id        INTEGER NOT NULL,
    event_target  TEXT NOT NULL,
    label         TEXT,
    completed_at  TEXT NOT NULL,
    PRIMARY KEY (run_id, event_target),
    FOREIGN KEY (run_id) REFERENCES scrape_runs(id)
);
CREATE TABLE IF NOT EXISTS translations (
    source_text TEXT NOT NULL,
    langpair    TEXT NOT NULL,
    translated  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (source_text, langpair)
);
CREATE TABLE IF NOT EXISTS category_counts (
    occupation_key TEXT PRIMARY KEY,
    listed_count   INTEGER NOT NULL,
    label          TEXT,
    walked_on      TEXT NOT NULL
);
"""


def urgency_for_days(days: int | None) -> str:
    """Bucket a deadline into 48h / 7d / open / later / expired."""
    if days is None:
        return "open"
    if days < 0:
        return "expired"
    if days <= 2:
        return "48h"
    if days <= 7:
        return "7d"
    return "later"


def location_label_for(location_score: int) -> str:
    return "City centre" if location_score == 2 else "Zagreb"


def telegram_settlement_allowed(location_raw: str | None) -> bool:
    """True when the HZZ settlement label is inside the Telegram ride limit."""
    label = " ".join((location_raw or "").split()).casefold()
    return label in config.TELEGRAM_SETTLEMENTS


def _telegram_settlement_clause(column: str = "location_raw") -> tuple[str, tuple[str, ...]]:
    labels = tuple(sorted(config.TELEGRAM_SETTLEMENTS))
    placeholders = ", ".join("?" for _ in labels)
    return f"lower(trim({column})) IN ({placeholders})", labels


def _tracks_for(data: dict) -> list[str]:
    tracks: list[str] = []
    if int(data.get("foreign_score") or 0) >= config.FOREIGN_SCORE_THRESHOLD:
        tracks.append("foreigner_text")
    if int(data.get("shortage_match") or 0):
        tracks.append("shortage_occupation")
    return tracks


def job_row_to_view(row, today: date | None = None) -> dict:
    """Turn a jobs-table row into a JSON-ready dict with derived filter fields."""
    today = today or date.today()
    data = dict(row)
    raw = data.get("deadline_date")
    deadline: date | None = None
    if isinstance(raw, date):
        deadline = raw
    elif raw:
        try:
            deadline = date.fromisoformat(str(raw)[:10])
        except ValueError:
            deadline = None
    days = (deadline - today).days if deadline else None
    loc = int(data.get("location_score") or 0)
    notified_at = data.get("notified_at")
    return {
        "web_sifra": data.get("web_sifra") or "",
        "title": data.get("title") or "",
        "employer": data.get("employer") or "",
        "location_raw": data.get("location_raw") or "",
        "location_score": loc,
        "location_label": location_label_for(loc),
        "deadline_date": deadline.isoformat() if deadline else None,
        "days_until_deadline": days,
        "urgency": urgency_for_days(days),
        "foreign_score": int(data.get("foreign_score") or 0),
        "matched_keywords": data.get("matched_keywords") or "",
        "shortage_match": bool(int(data.get("shortage_match") or 0)),
        "shortage_occupations": data.get("shortage_occupations") or "",
        "tracks": _tracks_for(data),
        "detail_url": data.get("detail_url") or "",
        "first_seen_at": data.get("first_seen_at") or "",
        "digest_day": data.get("digest_day"),
        "notified_at": notified_at,
        "notified": bool(notified_at),
    }


class StateStore:
    def __init__(self, db_path: Path = config.DB_PATH):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.executescript(SCHEMA)
        self._ensure_columns()
        self._conn.commit()

    def _ensure_columns(self) -> None:
        """Add columns introduced after the first SCHEMA landed."""
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(jobs)")}
        extra = {
            "shortage_match": "INTEGER NOT NULL DEFAULT 0",
            "shortage_occupations": "TEXT",
            "category_label": "TEXT",
        }
        for name, decl in extra.items():
            if name not in cols:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")

    def close(self) -> None:
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            self._conn.commit()
        except sqlite3.Error:
            pass
        self._conn.close()

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def is_seen(self, web_sifra: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM jobs WHERE web_sifra = ? LIMIT 1", (web_sifra,)
        )
        return cur.fetchone() is not None

    def is_empty(self) -> bool:
        cur = self._conn.execute("SELECT 1 FROM jobs LIMIT 1")
        return cur.fetchone() is None

    def unnotified_new_matches(self) -> list[sqlite3.Row]:
        """Unsent plain-Zagreb jobs for the daily Telegram.

        Foreigner-text matches go out whenever they are still unsent.
        Shortage-title matches go out once their first_seen_at is on or after
        the include-after stamp. Older shortage-only ads are the one-time
        backfill, not this query.
        """
        where, params = self._telegram_new_match_filter()
        cur = self._conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE {where}
            ORDER BY deadline_date IS NULL, deadline_date
            """,
            params,
        )
        return cur.fetchall()

    def shortage_backfill_matches(self, deadline_after: str, seen_before: str) -> list[sqlite3.Row]:
        """Stored shortage-only Zagreb ads whose deadline is after `deadline_after`.

        One-time catch-up. Ads first seen on or after `seen_before` are new
        matches, not part of this batch. Keyword matches are not included.
        """
        settlement_sql, settlement_params = _telegram_settlement_clause()
        cur = self._conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE notified_at IS NULL
              AND digest_day IS NULL
              AND shortage_match = 1
              AND foreign_score < ?
              AND {settlement_sql}
              AND deadline_date > ?
              AND first_seen_at < ?
            ORDER BY deadline_date IS NULL, deadline_date
            """,
            (
                config.FOREIGN_SCORE_THRESHOLD,
                *settlement_params,
                deadline_after,
                seen_before,
            ),
        )
        return cur.fetchall()

    def _telegram_new_match_filter(self) -> tuple[str, tuple]:
        settlement_sql, settlement_params = _telegram_settlement_clause()
        cutoff = self.get_meta(config.TELEGRAM_SHORTAGE_INCLUDE_AFTER_KEY)
        clauses = [
            "notified_at IS NULL",
            "digest_day IS NULL",
            settlement_sql,
        ]
        params: list = list(settlement_params)
        if cutoff:
            clauses.append(
                "(foreign_score >= ? OR (shortage_match = 1 AND first_seen_at >= ?))"
            )
            params.extend((config.FOREIGN_SCORE_THRESHOLD, cutoff))
        else:
            clauses.append("foreign_score >= ?")
            params.append(config.FOREIGN_SCORE_THRESHOLD)
        return " AND ".join(clauses), tuple(params)

    @contextmanager
    def transaction(self):
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def upsert_job(self, listing, digest_day: int | None = None) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    web_sifra, title, employer, location_raw, deadline_date,
                    foreign_score, location_score, matched_keywords,
                    detail_url, first_seen_at, digest_day,
                    shortage_match, shortage_occupations, category_label
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(web_sifra) DO UPDATE SET
                    title=excluded.title,
                    employer=excluded.employer,
                    location_raw=excluded.location_raw,
                    deadline_date=excluded.deadline_date,
                    foreign_score=MAX(jobs.foreign_score, excluded.foreign_score),
                    location_score=MAX(jobs.location_score, excluded.location_score),
                    matched_keywords=CASE
                        WHEN excluded.matched_keywords != '' THEN excluded.matched_keywords
                        ELSE jobs.matched_keywords
                    END,
                    detail_url=COALESCE(NULLIF(excluded.detail_url, ''), jobs.detail_url),
                    digest_day=COALESCE(excluded.digest_day, jobs.digest_day),
                    shortage_match=MAX(jobs.shortage_match, excluded.shortage_match),
                    shortage_occupations=CASE
                        WHEN excluded.shortage_occupations != '' THEN excluded.shortage_occupations
                        ELSE jobs.shortage_occupations
                    END,
                    category_label=COALESCE(NULLIF(excluded.category_label, ''), jobs.category_label)
                """,
                (
                    listing.web_sifra,
                    listing.title,
                    listing.employer,
                    listing.location_raw,
                    listing.deadline_date.isoformat() if listing.deadline_date else None,
                    listing.foreign_score,
                    listing.location_score,
                    ",".join(listing.matched_keywords),
                    listing.detail_url,
                    datetime.utcnow().isoformat(timespec="seconds"),
                    digest_day,
                    1 if getattr(listing, "shortage_match", False) else 0,
                    ",".join(getattr(listing, "shortage_occupations", None) or []),
                    getattr(listing, "category_label", "") or "",
                ),
            )

    def mark_notified(self, web_sifra: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET notified_at = ? WHERE web_sifra = ?",
                (datetime.utcnow().isoformat(timespec="seconds"), web_sifra),
            )

    def jobs_for_digest_day(self, day: int) -> list[sqlite3.Row]:
        cur = self._conn.execute(
            "SELECT * FROM jobs WHERE digest_day = ? ORDER BY deadline_date IS NULL, deadline_date",
            (day,),
        )
        return cur.fetchall()

    def unnotified_expiring_within(self, hours: int = config.URGENT_WITHIN_HOURS) -> list[sqlite3.Row]:
        cutoff = (datetime.utcnow() + timedelta(hours=hours)).date().isoformat()
        cur = self._conn.execute(
            """
            SELECT * FROM jobs
            WHERE notified_at IS NULL
              AND deadline_date IS NOT NULL
              AND deadline_date <= ?
            ORDER BY deadline_date
            """,
            (cutoff,),
        )
        return cur.fetchall()

    def prune_expired(self, before: date | None = None) -> int:
        """Delete stale jobs and inspected rows.

        Dated ads: gone EXPIRED_JOB_RETENTION_DAYS after deadline_date (inclusive).
        Open-ended ads: gone OPEN_ENDED_JOB_RETENTION_DAYS after first_seen / listed.
        """
        from scraper import parse_hr_date

        today = before or date.today()
        dated_cutoff = today - timedelta(days=config.EXPIRED_JOB_RETENTION_DAYS)
        open_cutoff = today - timedelta(days=config.OPEN_ENDED_JOB_RETENTION_DAYS)
        dated_iso = dated_cutoff.isoformat()
        open_iso = open_cutoff.isoformat()
        with self.transaction() as conn:
            jobs_cur = conn.execute(
                """
                DELETE FROM jobs
                WHERE (
                    deadline_date IS NOT NULL
                    AND deadline_date <= ?
                ) OR (
                    deadline_date IS NULL
                    AND date(first_seen_at) <= ?
                )
                """,
                (dated_iso, open_iso),
            )
            jobs_n = jobs_cur.rowcount

        stale_inspected: list[str] = []
        for row in self._conn.execute(
            "SELECT web_sifra, deadline_raw, listed_at FROM inspected"
        ):
            parsed = parse_hr_date(row["deadline_raw"] or "")
            if parsed is not None:
                if parsed <= dated_cutoff:
                    stale_inspected.append(row["web_sifra"])
                continue
            listed = (row["listed_at"] or "")[:10]
            if listed and listed <= open_iso:
                stale_inspected.append(row["web_sifra"])
        inspected_n = 0
        if stale_inspected:
            with self.transaction() as conn:
                conn.executemany(
                    "DELETE FROM inspected WHERE web_sifra = ?",
                    [(sifra,) for sifra in stale_inspected],
                )
            inspected_n = len(stale_inspected)

        removed = jobs_n + inspected_n
        if removed:
            self._conn.execute("VACUUM")
            log.info(
                "Pruned %d jobs and %d inspected rows "
                "(dated on or before %s; open-ended first seen on or before %s).",
                jobs_n,
                inspected_n,
                dated_iso,
                open_iso,
            )
        return removed

    def get_meta(self, key: str) -> str | None:
        cur = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def get_translation(self, source_text: str, langpair: str = "hr|en") -> tuple[bool, str]:
        """Return (cache_hit, translated). Empty translated means a remembered miss."""
        cur = self._conn.execute(
            """
            SELECT translated FROM translations
            WHERE source_text = ? AND langpair = ?
            """,
            (source_text, langpair),
        )
        row = cur.fetchone()
        if row is None:
            return False, ""
        return True, row["translated"] or ""

    def set_translation(
        self, source_text: str, langpair: str, translated: str
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO translations (source_text, langpair, translated, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source_text, langpair) DO UPDATE SET
                    translated=excluded.translated,
                    updated_at=excluded.updated_at
                """,
                (
                    source_text,
                    langpair,
                    translated,
                    datetime.utcnow().isoformat(timespec="seconds"),
                ),
            )

    def days_since_last_success(self, today: date | None = None) -> int | None:
        """Calendar days since last successful collect, or None if never succeeded."""
        raw = self.get_meta("last_successful_collect_on")
        if not raw:
            return None
        last = date.fromisoformat(raw)
        today = today or date.today()
        return (today - last).days

    def mark_collect_success(self, today: date | None = None) -> None:
        self.set_meta("last_successful_collect_on", (today or date.today()).isoformat())

    def mark_full_scrape_success(self, today: date | None = None) -> None:
        self.set_meta("last_full_scrape_on", (today or date.today()).isoformat())

    def count_jobs(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) AS n FROM jobs")
        return int(cur.fetchone()["n"])

    def list_jobs(self, today: date | None = None) -> list[dict]:
        """Matching jobs (the `jobs` table) as dicts, with derived deadline fields.

        Empty table → empty list. Inspected-but-unmatched rows are not included.
        Default order: soonest deadline first, open-ended last.
        """
        today = today or date.today()
        cur = self._conn.execute(
            """
            SELECT * FROM jobs
            ORDER BY deadline_date IS NULL, deadline_date, web_sifra
            """
        )
        return [job_row_to_view(row, today) for row in cur.fetchall()]

    def count_unnotified(self) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE notified_at IS NULL"
        )
        return int(cur.fetchone()["n"])

    def count_inspected(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) AS n FROM inspected")
        return int(cur.fetchone()["n"])

    def iter_inspected(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM inspected ORDER BY listed_at, web_sifra"
        ).fetchall()

    def count_details_fetched(self) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS n FROM inspected WHERE detail_fetched = 1"
        )
        return int(cur.fetchone()["n"])

    def count_pending_details(self) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS n FROM inspected WHERE detail_fetched = 0"
        )
        return int(cur.fetchone()["n"])

    def is_detail_fetched(self, web_sifra: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM inspected WHERE web_sifra = ? AND detail_fetched = 1 LIMIT 1",
            (web_sifra,),
        )
        return cur.fetchone() is not None

    def record_listing(self, listing, category_label: str | None = None) -> None:
        label = category_label or getattr(listing, "category_label", "") or ""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO inspected (
                    web_sifra, title, employer, location_raw, deadline_raw,
                    detail_url, category_label, listed_at, detail_fetched
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(web_sifra) DO UPDATE SET
                    title=excluded.title,
                    employer=excluded.employer,
                    location_raw=excluded.location_raw,
                    deadline_raw=excluded.deadline_raw,
                    detail_url=excluded.detail_url,
                    category_label=COALESCE(excluded.category_label, inspected.category_label)
                """,
                (
                    listing.web_sifra,
                    listing.title,
                    listing.employer,
                    listing.location_raw,
                    listing.deadline_raw,
                    listing.detail_url,
                    label,
                    datetime.utcnow().isoformat(timespec="seconds"),
                ),
            )

    def mark_detail_fetched(
        self,
        web_sifra: str,
        matched: bool,
        skip_reason: str | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE inspected
                SET detail_fetched = 1,
                    detail_fetched_at = ?,
                    matched = ?,
                    skip_reason = ?
                WHERE web_sifra = ?
                """,
                (
                    datetime.utcnow().isoformat(timespec="seconds"),
                    1 if matched else 0,
                    skip_reason,
                    web_sifra,
                ),
            )

    def pending_inspected(self, limit: int | None = None) -> list[sqlite3.Row]:
        sql = """
            SELECT * FROM inspected
            WHERE detail_fetched = 0
            ORDER BY listed_at, web_sifra
        """
        params: tuple = ()
        if limit and limit > 0:
            sql += " LIMIT ?"
            params = (limit,)
        return self._conn.execute(sql, params).fetchall()

    def all_unnotified_jobs(self) -> list[sqlite3.Row]:
        cur = self._conn.execute(
            """
            SELECT * FROM jobs
            WHERE notified_at IS NULL
            ORDER BY deadline_date IS NULL, deadline_date
            """
        )
        return cur.fetchall()

    def latest_scrape_run(self) -> sqlite3.Row | None:
        cur = self._conn.execute(
            "SELECT * FROM scrape_runs ORDER BY id DESC LIMIT 1"
        )
        return cur.fetchone()

    def get_scrape_run(self, run_id: int) -> sqlite3.Row | None:
        cur = self._conn.execute(
            "SELECT * FROM scrape_runs WHERE id = ?", (run_id,)
        )
        return cur.fetchone()

    def start_scrape_run(self) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO scrape_runs (started_at) VALUES (?)",
                (datetime.utcnow().isoformat(timespec="seconds"),),
            )
            return int(cur.lastrowid)

    def mark_run_list_complete(self, run_id: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE scrape_runs
                SET list_completed_at = ?
                WHERE id = ? AND list_completed_at IS NULL
                """,
                (datetime.utcnow().isoformat(timespec="seconds"), run_id),
            )

    def mark_run_details_complete(self, run_id: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE scrape_runs
                SET details_completed_at = ?
                WHERE id = ? AND details_completed_at IS NULL
                """,
                (datetime.utcnow().isoformat(timespec="seconds"), run_id),
            )

    def mark_run_notify_complete(self, run_id: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE scrape_runs
                SET notify_completed_at = ?
                WHERE id = ? AND notify_completed_at IS NULL
                """,
                (datetime.utcnow().isoformat(timespec="seconds"), run_id),
            )

    def is_category_complete(self, run_id: int, event_target: str) -> bool:
        cur = self._conn.execute(
            """
            SELECT 1 FROM scrape_categories
            WHERE run_id = ? AND event_target = ?
            LIMIT 1
            """,
            (run_id, event_target),
        )
        return cur.fetchone() is not None

    def mark_category_complete(
        self, run_id: int, event_target: str, label: str = ""
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scrape_categories (run_id, event_target, label, completed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id, event_target) DO UPDATE SET
                    label=excluded.label,
                    completed_at=excluded.completed_at
                """,
                (
                    run_id,
                    event_target,
                    label,
                    datetime.utcnow().isoformat(timespec="seconds"),
                ),
            )

    def get_category_count(self, occupation_key: str) -> sqlite3.Row | None:
        cur = self._conn.execute(
            """
            SELECT occupation_key, listed_count, label, walked_on
            FROM category_counts
            WHERE occupation_key = ?
            """,
            (occupation_key,),
        )
        return cur.fetchone()

    def save_category_count(
        self,
        occupation_key: str,
        listed_count: int,
        label: str,
        walked_on: str,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO category_counts (occupation_key, listed_count, label, walked_on)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(occupation_key) DO UPDATE SET
                    listed_count=excluded.listed_count,
                    label=excluded.label,
                    walked_on=excluded.walked_on
                """,
                (occupation_key, int(listed_count), label, walked_on),
            )

    def count_completed_categories(self, run_id: int) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS n FROM scrape_categories WHERE run_id = ?",
            (run_id,),
        )
        return int(cur.fetchone()["n"])
