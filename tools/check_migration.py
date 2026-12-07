"""Prove that upgrading an older database loses nothing.

Profiles moved the per-person columns off the artists table, which means a
real table rebuild -- the one operation in this codebase that can silently
destroy someone's library. (It did, once, during development: SQLite ignores
PRAGMA foreign_keys inside a transaction, so DROP TABLE cascaded and took the
wish lists, tags and links with it.) This builds a database in the old shape,
fills it, migrates it with the current code, and checks every row survived.

    python tools/check_migration.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

OLD_SCHEMA = """
CREATE TABLE artists (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, shop_name TEXT DEFAULT '',
    handle TEXT DEFAULT '', met_at TEXT DEFAULT '', met_on TEXT DEFAULT '',
    booth TEXT DEFAULT '', interest INTEGER DEFAULT 2, notes TEXT DEFAULT '',
    card_front TEXT DEFAULT '', card_back TEXT DEFAULT '',
    ocr_text TEXT DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    kind TEXT DEFAULT 'general');
CREATE TABLE artist_tags (
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (artist_id, tag_id));
CREATE TABLE links (id INTEGER PRIMARY KEY,
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    label TEXT DEFAULT '', url TEXT NOT NULL, sort INTEGER DEFAULT 0);
CREATE TABLE wishlist_items (id INTEGER PRIMARY KEY,
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    title TEXT NOT NULL, url TEXT DEFAULT '', price REAL,
    priority INTEGER DEFAULT 2, status TEXT DEFAULT 'want',
    target_con TEXT DEFAULT '', notes TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

CARDS = [
    ("Marisol Vega", 1, "Anime Expo 2026", "fox prints, lovely", "AA-11",
     ["prints", "fandom"], 2),
    ("Kitsune Studio", 2, "Sakura Con 2026", "", "B-04", ["charms"], 1),
    ("Blue Cat Booth", 3, "", "cheap stickers", "", [], 0),
]


def build_old(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(OLD_SCHEMA)
    conn.execute("INSERT INTO settings VALUES ('share_token', 'keepthistoken')")
    conn.execute("INSERT INTO settings VALUES ('owner_name', 'Michael')")
    for name, interest, met, notes, booth, tags, items in CARDS:
        cur = conn.execute(
            "INSERT INTO artists (name, interest, met_at, notes, booth, card_front)"
            " VALUES (?,?,?,?,?,?)", (name, interest, met, notes, booth, "x.jpg"))
        aid = cur.lastrowid
        for t in tags:
            conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (t,))
            tid = conn.execute("SELECT id FROM tags WHERE name=?", (t,)).fetchone()[0]
            conn.execute("INSERT INTO artist_tags VALUES (?,?)", (aid, tid))
        conn.execute("INSERT INTO links (artist_id, url) VALUES (?,?)",
                     (aid, "https://example.com/%d" % aid))
        for i in range(items):
            conn.execute("INSERT INTO wishlist_items (artist_id, title, price) "
                         "VALUES (?,?,?)", (aid, "item %d-%d" % (aid, i), 20.0 + i))
    conn.commit()
    counts = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
              for t in ("artists", "artist_tags", "links", "wishlist_items")}
    conn.close()
    return counts


def main():
    tmp = tempfile.mkdtemp(prefix="cc-migrate-")
    try:
        os.environ["CARDCATALOG_DATA"] = tmp
        before = build_old(os.path.join(tmp, "cardcatalog.db"))

        from app import db
        db.DATA_DIR = tmp
        db.DB_PATH = os.path.join(tmp, "cardcatalog.db")
        db.UPLOAD_DIR = os.path.join(tmp, "uploads")
        for _ in range(3):           # must be safe to run on every boot
            db.init_db()

        bad = []
        with db.db() as conn:
            after = {t: conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
                     for t in before}
            for table, n in before.items():
                if after[table] != n:
                    bad.append("%s: %d rows before, %d after" % (table, n, after[table]))

            people = db.all_profiles(conn)
            if len(people) != 1 or people[0]["name"] != "Michael":
                bad.append("expected one profile named Michael, got %r"
                           % [p["name"] for p in people])
            elif people[0]["share_token"] != "keepthistoken":
                bad.append("the existing share link was not carried over")
            elif people[0]["cards"] != len(CARDS):
                bad.append("profile holds %d cards, expected %d"
                           % (people[0]["cards"], len(CARDS)))

            orphans = conn.execute(
                "SELECT COUNT(*) FROM wishlist_items WHERE profile_id IS NULL"
            ).fetchone()[0]
            if orphans:
                bad.append("%d wish list items belong to nobody" % orphans)

            for name, interest, met, notes, booth, _tags, _n in CARDS:
                row = conn.execute(
                    "SELECT pa.interest, pa.met_at, pa.notes, pa.booth "
                    "FROM profile_artists pa JOIN artists a ON a.id=pa.artist_id "
                    "WHERE a.name=?", (name,)).fetchone()
                if row is None:
                    bad.append("%s lost its membership row" % name)
                elif tuple(row) != (interest, met, notes, booth):
                    bad.append("%s: %r became %r"
                               % (name, (interest, met, notes, booth), tuple(row)))

            cols = db._columns(conn, "artists")
            leftover = {"interest", "notes", "met_at", "met_on", "booth"} & cols
            if leftover:
                bad.append("artists still carries personal columns: %s"
                           % ", ".join(sorted(leftover)))
            for needed in ("front_full", "back_full", "front_crop", "back_crop"):
                if needed not in cols:
                    bad.append("artists is missing %s" % needed)

        if bad:
            print("FAIL: upgrading an old database lost or mangled data")
            for b in bad:
                print("  -", b)
            return 1
        print("PASS: an old database upgrades with nothing lost.")
        print("  %d artists, %d wish list items, %d tag links, %d links carried over"
              % (before["artists"], before["wishlist_items"],
                 before["artist_tags"], before["links"]))
        print("  personal columns moved to profile_artists, share link preserved,")
        print("  and init_db ran three times without changing the result.")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
