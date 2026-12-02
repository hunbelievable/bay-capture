"""Exports the shots table from gspro.sqlite to CSV. Pure DB query, no log
parsing of its own -- projector.py is the only place that parses the log."""
import csv
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # project root, for sim_config
import sim_config  # noqa: E402

DB_PATH = sim_config.path("paths.db")


def main():
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "shots.csv"

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    # The lie slope and wind at the strike (shot_conditions) ride along as extra columns.
    try:
        rows = conn.execute(
            "SELECT s.*, c.up_deg, c.right_deg, c.lie_status, c.lie_age_s, c.wind_speed, c.wind_unit, "
            "c.wind_dir_deg, c.wind_status, c.wind_age_s FROM shots s "
            "LEFT JOIN shot_conditions c ON c.shot_id = s.id ORDER BY s.id").fetchall()
    except sqlite3.OperationalError:  # a database from before the HUD readings
        rows = conn.execute("SELECT * FROM shots ORDER BY id").fetchall()

    if not rows:
        print("No shots in the database.")
        return

    with open(out_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row))

    print(f"Wrote {len(rows)} shots to {out_path}")


if __name__ == "__main__":
    main()
