"""Audit of actual search runs. Never used to suppress future matches."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from vacancy_hunter.database import SeenStore

# Every run re-logs every rejected post still visible at its source (~280 rows per run,
# ~5 runs a day, ~250 bytes each), while new rejected texts are ~30 a day at ~1 KB.
# 30 days of texts is ~1 MB; 90 days of rows is ~30 MB.
TEXT_RETENTION_DAYS = 30
META_RETENTION_DAYS = 90
PURGED_TEXT_ID = 0


def ensure_tables(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rejection_texts (
            id INTEGER PRIMARY KEY,
            description TEXT NOT NULL UNIQUE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vacancy_rejections (
            id INTEGER PRIMARY KEY,
            run_id INTEGER NOT NULL, rejected_at TEXT NOT NULL, reason TEXT NOT NULL,
            source TEXT NOT NULL, channel_name TEXT, url TEXT, company TEXT, title TEXT,
            salary TEXT, published_at TEXT, text_id INTEGER NOT NULL REFERENCES rejection_texts(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS rejection_run ON vacancy_rejections(run_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS rejection_time ON vacancy_rejections(rejected_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS rejection_text ON vacancy_rejections(text_id)")


def record_rejections(
    store: SeenStore, run_id: int, collected: dict[str, list[dict]], *, now: datetime | None = None
) -> None:
    """Keep each decision, but share unchanged descriptions across scans."""
    moment = now or datetime.now(timezone.utc)
    stamp = moment.isoformat()
    with store._connect() as conn:
        ensure_tables(conn)
        for source, items in collected.items():
            for item in items:
                if not item.get("rejection_reason"):
                    continue
                description = item.get("description") or ""
                conn.execute("INSERT OR IGNORE INTO rejection_texts(description) VALUES (?)", (description,))
                conn.execute("""
                    INSERT INTO vacancy_rejections
                        (run_id, rejected_at, reason, source, channel_name, url, company,
                         title, salary, published_at, text_id)
                    SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, id FROM rejection_texts WHERE description = ?
                """, (
                    run_id, stamp, item["rejection_reason"], source, item.get("channel_name"),
                    item.get("url"), item.get("company"), item.get("title"), item.get("salary"),
                    str(item.get("published_at") or ""), description,
                ))
        purge_rejections(conn, moment)


def purge_rejections(conn, now: datetime) -> tuple[int, int]:
    """Drop rows past the metadata window and texts no row has used within the text window."""
    meta_cutoff = (now - timedelta(days=META_RETENTION_DAYS)).isoformat()
    text_cutoff = (now - timedelta(days=TEXT_RETENTION_DAYS)).isoformat()
    rows = conn.execute("DELETE FROM vacancy_rejections WHERE rejected_at < ?", (meta_cutoff,)).rowcount
    stale = """
        SELECT t.id FROM rejection_texts t WHERE NOT EXISTS (
            SELECT 1 FROM vacancy_rejections r WHERE r.text_id = t.id AND r.rejected_at >= ?
        )
    """
    # Repoint first: a freed id may be reused by a new text and must not inherit old rows.
    conn.execute(f"UPDATE vacancy_rejections SET text_id = ? WHERE text_id IN ({stale})", (PURGED_TEXT_ID, text_cutoff))
    texts = conn.execute(f"DELETE FROM rejection_texts WHERE id IN ({stale})", (text_cutoff,)).rowcount
    return rows, texts
