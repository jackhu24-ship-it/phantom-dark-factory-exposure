import sqlite3
import threading
import json
from contextlib import contextmanager

DB_PATH = "/data/service.db"
_db_lock = threading.RLock()

@contextmanager
def get_connection():
    with _db_lock:
        conn = sqlite3.connect(DB_PATH, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

def init_db():
    with get_connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS state_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE IF NOT EXISTS tokens (
            token TEXT PRIMARY KEY,
            caller_id TEXT NOT NULL,
            role TEXT NOT NULL,
            team_id TEXT
        );

        CREATE TABLE IF NOT EXISTS token_history (
            token TEXT PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS teams (
            team_id TEXT PRIMARY KEY,
            token TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS deployments (
            deployment_id TEXT PRIMARY KEY,
            team_id TEXT NOT NULL,
            criticality INTEGER NOT NULL,
            windows TEXT NOT NULL,
            last_scan_day INTEGER,
            FOREIGN KEY(team_id) REFERENCES teams(team_id)
        );

        CREATE TABLE IF NOT EXISTS deployment_changes (
            deployment_id TEXT,
            day INTEGER,
            criticality INTEGER NOT NULL,
            windows TEXT NOT NULL,
            PRIMARY KEY(deployment_id, day)
        );

        CREATE TABLE IF NOT EXISTS releases (
            ecosystem TEXT NOT NULL DEFAULT 'plain',
            package TEXT,
            version TEXT,
            day INTEGER,
            PRIMARY KEY(ecosystem, package, version)
        );

        CREATE TABLE IF NOT EXISTS advisories (
            advisory_id TEXT PRIMARY KEY,
            ecosystem TEXT NOT NULL DEFAULT 'plain',
            package TEXT NOT NULL,
            ranges TEXT NOT NULL,
            severity INTEGER NOT NULL,
            likelihood INTEGER NOT NULL,
            published_day INTEGER NOT NULL,
            exploited_day INTEGER
        );

        CREATE TABLE IF NOT EXISTS scans (
            deployment_id TEXT,
            day INTEGER,
            packages TEXT NOT NULL,
            PRIMARY KEY(deployment_id, day)
        );

        CREATE TABLE IF NOT EXISTS exposures (
            deployment_id TEXT,
            advisory_id TEXT,
            ecosystem TEXT,
            package TEXT,
            version TEXT,
            opened_day INTEGER,
            closed_day INTEGER,
            fix_by INTEGER,
            exploited INTEGER,
            PRIMARY KEY(deployment_id, advisory_id, opened_day)
        );

        CREATE TABLE IF NOT EXISTS plans (
            day INTEGER PRIMARY KEY,
            slots INTEGER NOT NULL,
            upgrades TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS yanked_releases (
            ecosystem TEXT NOT NULL DEFAULT 'plain',
            package TEXT NOT NULL,
            version TEXT NOT NULL,
            day INTEGER NOT NULL,
            PRIMARY KEY(ecosystem, package, version)
        );

        CREATE TABLE IF NOT EXISTS freezes (
            deployment_id TEXT NOT NULL,
            from_day INTEGER NOT NULL,
            until_day INTEGER NOT NULL,
            day INTEGER NOT NULL,
            PRIMARY KEY(deployment_id, from_day, until_day),
            FOREIGN KEY(deployment_id) REFERENCES deployments(deployment_id)
        );

        CREATE TABLE IF NOT EXISTS idempotency_store (
            caller_id TEXT,
            idempotency_key TEXT,
            method_path TEXT,
            request_body_hash TEXT,
            response_status INTEGER,
            response_body TEXT,
            PRIMARY KEY(caller_id, idempotency_key)
        );
        """)
        conn.commit()

def get_highest_accepted_day(conn) -> int:
    cur = conn.execute("SELECT value FROM state_meta WHERE key = 'highest_day'")
    row = cur.fetchone()
    if row is None:
        return 0
    return int(row["value"])

def set_highest_accepted_day(conn, day: int):
    conn.execute(
        "INSERT INTO state_meta (key, value) VALUES ('highest_day', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = ?;",
        (str(day), str(day))
    )
