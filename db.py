"""SQLite storage shared by the Telegram bot and the single polling worker."""
import argparse
import logging
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from api import Snapshot, normalize


@contextmanager
def connection(filename, *, write=False):
    with closing(sqlite3.connect(filename, timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def init_database(filename):
    # The lock also serializes first startup of bot and worker on the same volume.
    with connection(filename, write=True) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > 1:
            raise RuntimeError("Unsupported database version")
        if version == 1:
            return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trackings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                checkpoint_id TEXT NOT NULL,
                checkpoint_name TEXT NOT NULL,
                vehicle_regnum TEXT NOT NULL,
                vehicle_type TEXT,
                last_position INTEGER,
                last_notified_position INTEGER,
                last_status INTEGER,
                last_changed_date DATETIME,
                is_active BOOLEAN DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(trackings)")}
        if "last_notified_position" not in columns:
            conn.execute("ALTER TABLE trackings ADD COLUMN last_notified_position INTEGER")
            conn.execute("UPDATE trackings SET last_notified_position = last_position")
        conn.execute("ALTER TABLE trackings ADD COLUMN missing_count INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE trackings ADD COLUMN plate_key TEXT")
        # Retain duplicate rows as history, keeping the latest active subscription.
        seen = set()
        duplicates = 0
        for row in conn.execute("SELECT * FROM trackings ORDER BY last_changed_date DESC, id DESC"):
            plate = normalize(row["vehicle_regnum"])
            key = row["telegram_id"], row["checkpoint_id"], plate
            active = row["is_active"]
            if active and key in seen:
                active = 0
                duplicates += 1
            if active:
                seen.add(key)
            conn.execute("UPDATE trackings SET plate_key=?, is_active=? WHERE id=?",
                         (plate, active, row["id"]))
        if duplicates:
            logging.warning("Archived %d duplicate subscriptions", duplicates)
        conn.execute("""
            CREATE UNIQUE INDEX active_plate ON trackings(telegram_id, checkpoint_id, plate_key)
            WHERE is_active=1
        """)
        conn.execute("""
            CREATE TABLE notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tracking_id INTEGER NOT NULL UNIQUE REFERENCES trackings(id),
                event TEXT NOT NULL,
                position INTEGER
            )
        """)
        conn.execute("PRAGMA user_version=1")


def add_tracking_to_db(db_filename, telegram_id, checkpoint_id, checkpoint_name, regnum,
                       vehicle_type, initial_position, initial_status):
    plate = normalize(regnum)
    try:
        with connection(db_filename, write=True) as conn:
            row = conn.execute("""
                SELECT id FROM trackings WHERE telegram_id=? AND checkpoint_id=? AND plate_key=?
                ORDER BY is_active DESC, id DESC LIMIT 1
            """, (telegram_id, checkpoint_id, plate)).fetchone()
            values = (checkpoint_name, vehicle_type, initial_position, initial_position, initial_status)
            if row:
                conn.execute("""
                    UPDATE trackings SET checkpoint_name=?, vehicle_type=?, last_position=?,
                    last_notified_position=?, last_status=?, is_active=1, missing_count=0,
                    last_changed_date=CURRENT_TIMESTAMP WHERE id=?
                """, (*values, row["id"]))
                conn.execute("DELETE FROM notifications WHERE tracking_id=?", (row["id"],))
            else:
                conn.execute("""
                    INSERT INTO trackings (checkpoint_name, vehicle_type, last_position,
                        last_notified_position, last_status, telegram_id, checkpoint_id,
                        plate_key, vehicle_regnum, last_changed_date)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """, (*values, telegram_id, checkpoint_id, plate, regnum.upper()))
        return True
    except sqlite3.Error as exc:
        logging.error("Cannot save subscription: %s", type(exc).__name__)
        return False


def get_trackings_for_user(db_filename, telegram_id):
    with connection(db_filename) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT * FROM trackings WHERE telegram_id=? AND is_active=1 ORDER BY created_at DESC
        """, (telegram_id,))]


def deactivate_tracking_in_db(db_filename, tracking_id, telegram_id):
    with connection(db_filename, write=True) as conn:
        result = conn.execute("""
            UPDATE trackings SET is_active=0, last_changed_date=CURRENT_TIMESTAMP
            WHERE id=? AND telegram_id=? AND is_active=1
        """, (tracking_id, telegram_id))
        if result.rowcount:
            conn.execute("DELETE FROM notifications WHERE tracking_id=?", (tracking_id,))
            return True
        return False


def mark_viewed(filename, telegram_id, tracking_id, position):
    with connection(filename, write=True) as conn:
        updated = conn.execute("""
            UPDATE trackings SET last_notified_position=?
            WHERE id=? AND telegram_id=? AND is_active=1 AND last_status=2 AND last_position=?
        """, (position, tracking_id, telegram_id, position))
        if updated.rowcount:
            conn.execute("DELETE FROM notifications WHERE tracking_id=? AND event='position'",
                         (tracking_id,))


def active_checkpoints(filename):
    with connection(filename) as conn:
        return [row[0] for row in conn.execute(
            "SELECT DISTINCT checkpoint_id FROM trackings WHERE is_active=1")]


def apply_snapshot(filename, checkpoint_id, snapshot: Snapshot | None):
    """Update observed state and enqueue the latest relevant event atomically."""
    with connection(filename, write=True) as conn:
        rows = conn.execute("SELECT * FROM trackings WHERE checkpoint_id=? AND is_active=1",
                            (checkpoint_id,)).fetchall()
        for row in rows:
            key = row["id"]
            vehicle = snapshot.vehicles.get(row["plate_key"]) if snapshot else None
            if vehicle is None:
                if snapshot is None or row["vehicle_type"] not in snapshot.complete_types:
                    conn.execute("UPDATE trackings SET missing_count=0 WHERE id=?", (key,))
                    continue
                if row["missing_count"] == 0:
                    conn.execute("UPDATE trackings SET missing_count=1 WHERE id=?", (key,))
                    continue
                conn.execute("""
                    UPDATE trackings SET is_active=0, last_changed_date=CURRENT_TIMESTAMP WHERE id=?
                """, (key,))
                enqueue(conn, key, "left", None)
                continue

            status, position = vehicle.status, vehicle.position
            previous = row["last_notified_position"]
            changed = status != row["last_status"]
            if changed:
                # A newer state supersedes an undelivered, now stale notification.
                conn.execute("DELETE FROM notifications WHERE tracking_id=?", (key,))
                if status in (3, 9):
                    enqueue(conn, key, "called" if status == 3 else "cancelled", position)
                elif status == 2:
                    previous = position
            elif status == 2 and position is not None:
                threshold = 100 if position > 100 else 20 if position > 50 else 10
                if previous is None or abs(position - previous) >= threshold:
                    enqueue(conn, key, "position", position)
                else:
                    conn.execute("DELETE FROM notifications WHERE tracking_id=? AND event='position'",
                                 (key,))
            if changed or position != row["last_position"] or row["missing_count"]:
                conn.execute("""
                    UPDATE trackings SET last_status=?, last_position=?, last_notified_position=?,
                    missing_count=0, last_changed_date=CURRENT_TIMESTAMP WHERE id=?
                """, (status, position, previous, key))


def enqueue(conn, tracking_id, event, position):
    conn.execute("INSERT OR REPLACE INTO notifications(tracking_id,event,position) VALUES (?,?,?)",
                 (tracking_id, event, position))


def pending(filename):
    with connection(filename) as conn:
        return conn.execute("""
            SELECT n.*, t.telegram_id, t.vehicle_regnum FROM notifications n
            JOIN trackings t ON t.id=n.tracking_id ORDER BY n.id
        """).fetchall()


def acknowledge(filename, notification_id, *, blocked=False):
    with connection(filename, write=True) as conn:
        row = conn.execute("SELECT * FROM notifications WHERE id=?", (notification_id,)).fetchone()
        if row:
            if blocked:
                conn.execute("UPDATE trackings SET is_active=0 WHERE id=?", (row["tracking_id"],))
            else:
                conn.execute("UPDATE trackings SET last_notified_position=? WHERE id=?",
                             (row["position"], row["tracking_id"]))
            conn.execute("DELETE FROM notifications WHERE id=?", (notification_id,))


def backup_database(filename):
    """Take a consistent online backup and rehearse the migration on a disposable copy."""
    source = Path(filename)
    if not source.exists():
        return None
    directory = source.parent / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = directory / f"{source.name}.{timestamp}.bak"
    backup.touch(mode=0o600, exist_ok=False)
    with TemporaryDirectory() as temp:
        rehearsal = Path(temp) / "copy.db"
        with connection(source) as live, connection(backup) as copy, connection(rehearsal) as test:
            live.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")
            copy.backup(test)
        init_database(rehearsal)
    return backup


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--backup", action="store_true")
    filename = os.getenv("DB_FILENAME", "/sqlite_data/bot.db")
    if parser.parse_args().backup:
        print(backup_database(filename) or "No existing database")
    else:
        init_database(filename)
