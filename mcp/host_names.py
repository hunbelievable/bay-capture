"""Player 1's name from GSPro.db, for rounds nothing else names.

GSPro.db's Round table keeps one unencrypted name per round, the first player's. The round file
collector copies the few columns needed into raw_gspro_rounds; this projects them into
round_players. It is the weakest source: a name from the log or from currentRound.dat replaces
it. round_player_fallbacks marks the rows that came from here.

Its round IDs do not match the log's, so a round is matched by course and time: the latest row
GSPro created in the three hours before the round's first shot (or within a minute after it).
"""
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_gspro_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gspro_id INTEGER NOT NULL,     -- GSPro.db Round.ID
    course TEXT,                   -- Round.CourseName
    player_name TEXT,              -- Round.PlayerName
    date_created TEXT,             -- Round.DateCreated as stored: the PC's local time
    created_utc TEXT,              -- that time in UTC, converted where it was captured; NULL if unreadable
    created_at TEXT NOT NULL       -- when it was captured
);
CREATE INDEX IF NOT EXISTS raw_gspro_rounds_course ON raw_gspro_rounds (course COLLATE NOCASE, created_utc);

CREATE TABLE IF NOT EXISTS round_player_fallbacks (
    round_id INTEGER NOT NULL,
    player_index INTEGER NOT NULL,
    PRIMARY KEY (round_id, player_index)
);
"""

BEFORE = timedelta(hours=3)
AFTER = timedelta(seconds=60)

# round_players rows that came from a better source than this one
STRONG = ("SELECT 1 FROM round_players rp WHERE rp.round_id = %s AND rp.player_index = %s AND NOT EXISTS "
          "(SELECT 1 FROM round_player_fallbacks f WHERE f.round_id = rp.round_id "
          "AND f.player_index = rp.player_index)")


def name_player(cur, round_id, player_index, name):
    """Record a name from the log or GSPro's round file. It replaces a fallback; between those
    sources the first one wins."""
    marker = (round_id, player_index)
    if cur.execute("SELECT 1 FROM round_player_fallbacks WHERE round_id=? AND player_index=?", marker).fetchone():
        cur.execute("DELETE FROM round_players WHERE round_id=? AND player_index=?", marker)
        cur.execute("DELETE FROM round_player_fallbacks WHERE round_id=? AND player_index=?", marker)
    cur.execute("INSERT OR IGNORE INTO round_players (round_id, player_index, name) VALUES (?,?,?)",
                (round_id, player_index, name))


def fill(cur, conn) -> int:
    """Name player 1 in every round with shots that has no better name. Returns rows written."""
    if not cur.execute("SELECT 1 FROM raw_gspro_rounds LIMIT 1").fetchone():
        return 0
    rounds = cur.execute(
        "SELECT r.round_id, r.course, MIN(COALESCE(s.fired_at, s.created_at)) FROM rounds r "
        "JOIN shots s ON s.round_id = r.round_id WHERE r.course IS NOT NULL AND NOT EXISTS (" +
        STRONG % ("r.round_id", "0") + ") GROUP BY r.round_id").fetchall()
    written = 0
    for round_id, course, first in rounds:
        try:
            t = datetime.fromisoformat(first)
        except (TypeError, ValueError):
            continue
        row = cur.execute(
            "SELECT player_name FROM raw_gspro_rounds WHERE course = ? COLLATE NOCASE AND created_utc BETWEEN ? AND ? "
            "ORDER BY created_utc DESC, id DESC LIMIT 1",
            (course, (t - BEFORE).isoformat(), (t + AFTER).isoformat())).fetchone()
        if not row or not row[0]:
            continue
        have = cur.execute("SELECT name FROM round_players WHERE round_id=? AND player_index=0",
                           (round_id,)).fetchone()
        if have and have[0] == row[0]:
            continue
        cur.execute("INSERT OR REPLACE INTO round_players (round_id, player_index, name) VALUES (?,0,?)",
                    (round_id, row[0]))
        cur.execute("INSERT OR IGNORE INTO round_player_fallbacks (round_id, player_index) VALUES (?,0)",
                    (round_id,))
        written += 1
    if written:
        conn.commit()
    return written
