"""SQLite storage layer. Raw sqlite3 with parameterised queries -- no ORM, so the
schema below is the whole truth about the data model.

Two levels matter and a spreadsheet can represent neither:

  artist -> wish list items     one artist, nothing or fifteen things you want
  artist <-> profile            one artist, several people who collected them

The second is why the per-person columns live on profile_artists rather than on
artists. You and your partner can hold the same card and still disagree about
how badly you want something from them, where you met them, and what you wrote
down about them -- while the card photo, the links and the handle are facts
about the artist and are stored once.
"""
import json
import os
import re
import sqlite3
import secrets
from contextlib import contextmanager

DATA_DIR = os.environ.get("CARDCATALOG_DATA", "/data")
DB_PATH = os.path.join(DATA_DIR, "cardcatalog.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    slug        TEXT NOT NULL UNIQUE,
    share_token TEXT NOT NULL,     -- this person's own read-only link
    sort        INTEGER DEFAULT 0,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Facts about the artist. Shared by everyone on the server.
CREATE TABLE IF NOT EXISTS artists (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    shop_name     TEXT DEFAULT '',
    handle        TEXT DEFAULT '',
    card_front    TEXT DEFAULT '',   -- cropped card, filename under uploads/
    card_back     TEXT DEFAULT '',
    front_full    TEXT DEFAULT '',   -- the original photo, kept so the crop
    back_full     TEXT DEFAULT '',   -- can be redone later without a reshoot
    front_crop    TEXT DEFAULT '',   -- JSON {quad, rotate} the crop came from
    back_crop     TEXT DEFAULT '',
    ocr_text      TEXT DEFAULT '',
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
);

-- What one person thinks of one artist, and that they hold the card at all.
CREATE TABLE IF NOT EXISTS profile_artists (
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    artist_id  INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    interest   INTEGER DEFAULT 2, -- 1 = must buy, 2 = like, 3 = maybe
    notes      TEXT DEFAULT '',
    met_at     TEXT DEFAULT '',   -- convention where you picked up the card
    met_on     TEXT DEFAULT '',   -- ISO date, free text ok
    booth      TEXT DEFAULT '',
    added_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (profile_id, artist_id)
);

CREATE TABLE IF NOT EXISTS tags (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL UNIQUE,
    kind  TEXT DEFAULT 'general'  -- general | medium | fandom | vibe | status
);

CREATE TABLE IF NOT EXISTS artist_tags (
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    tag_id    INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (artist_id, tag_id)
);

CREATE TABLE IF NOT EXISTS links (
    id        INTEGER PRIMARY KEY,
    artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    label     TEXT DEFAULT '',
    url       TEXT NOT NULL,
    sort      INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS wishlist_items (
    id         INTEGER PRIMARY KEY,
    profile_id INTEGER REFERENCES profiles(id) ON DELETE CASCADE,
    artist_id  INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
    title      TEXT NOT NULL,
    url        TEXT DEFAULT '',
    price      REAL,
    priority   INTEGER DEFAULT 2,      -- 1 = grail, 2 = want, 3 = someday
    status     TEXT DEFAULT 'want',    -- want | bought | sold_out | passed
    target_con TEXT DEFAULT '',
    notes      TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

"""

# Indexes are applied after the columns are brought up to date: CREATE TABLE
# IF NOT EXISTS leaves an older table alone, so a column an index needs may
# not exist until _add_missing_columns has run.
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_items_artist  ON wishlist_items(artist_id);
CREATE INDEX IF NOT EXISTS idx_items_profile ON wishlist_items(profile_id);
CREATE INDEX IF NOT EXISTS idx_items_status  ON wishlist_items(status);
CREATE INDEX IF NOT EXISTS idx_links_artist  ON links(artist_id);
CREATE INDEX IF NOT EXISTS idx_pa_profile    ON profile_artists(profile_id);
CREATE INDEX IF NOT EXISTS idx_pa_artist     ON profile_artists(artist_id);
"""

STATUSES = ["want", "bought", "sold_out", "passed"]
STATUS_LABELS = {
    "want": "Want", "bought": "Bought",
    "sold_out": "Sold out", "passed": "Passed",
}
INTEREST_LABELS = {1: "Must buy", 2: "Like", 3: "Maybe"}
PRIORITY_LABELS = {1: "Grail", 2: "Want", 3: "Someday"}

# Columns that moved from artists to profile_artists when profiles arrived.
_PERSONAL = ("interest", "notes", "met_at", "met_on", "booth")


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _columns(conn, table):
    return {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def init_db():
    # Autocommit: the migration below has to toggle PRAGMA foreign_keys, which
    # SQLite silently ignores inside a transaction, and manages its own.
    conn = connect()
    conn.isolation_level = None
    try:
        had_artists = _table_exists(conn, "artists")
        legacy = had_artists and "interest" in _columns(conn, "artists")
        conn.executescript(SCHEMA)
        _add_missing_columns(conn)
        if legacy:
            _migrate_to_profiles(conn)
        conn.executescript(INDEXES)
    finally:
        conn.close()


def _add_missing_columns(conn):
    """Bring an older database up to the current column list, in place."""
    wanted = {
        "artists": [("front_full", "TEXT DEFAULT ''"),
                    ("back_full", "TEXT DEFAULT ''"),
                    ("front_crop", "TEXT DEFAULT ''"),
                    ("back_crop", "TEXT DEFAULT ''")],
        "wishlist_items": [("profile_id", "INTEGER REFERENCES profiles(id)")],
    }
    for table, cols in wanted.items():
        if not _table_exists(conn, table):
            continue
        have = _columns(conn, table)
        for name, decl in cols:
            if name not in have:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))


def _migrate_to_profiles(conn):
    """Move a single-user database onto the shared-pool model, keeping everything.

    The old artists table carried one person's opinion of each artist in its
    own columns. Those values become that person's row in profile_artists, the
    artist keeps only the facts, and every wish list item is handed to the same
    profile. Nothing is deleted and no photo is touched.
    """
    name = get_setting(conn, "owner_name", "") or "Me"
    conn.execute("BEGIN")
    profile_id = _ensure_profile(conn, name)

    old = _columns(conn, "artists")
    personal = [c for c in _PERSONAL if c in old]
    if personal:
        cols = ", ".join(personal)
        for row in conn.execute("SELECT id, %s FROM artists" % cols):
            conn.execute(
                "INSERT OR IGNORE INTO profile_artists "
                "(profile_id, artist_id, interest, notes, met_at, met_on, booth) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (profile_id, row["id"],
                 row["interest"] if "interest" in personal else 2,
                 row["notes"] if "notes" in personal else "",
                 row["met_at"] if "met_at" in personal else "",
                 row["met_on"] if "met_on" in personal else "",
                 row["booth"] if "booth" in personal else ""))
    else:
        conn.execute(
            "INSERT OR IGNORE INTO profile_artists (profile_id, artist_id) "
            "SELECT ?, id FROM artists", (profile_id,))

    conn.execute("UPDATE wishlist_items SET profile_id=? WHERE profile_id IS NULL",
                 (profile_id,))
    # Carry the old single-user share link over to this profile, so a link
    # already handed out keeps working.
    token = get_setting(conn, "share_token", "")
    if token:
        conn.execute("UPDATE profiles SET share_token=? WHERE id=?",
                     (token, profile_id))
    conn.execute("COMMIT")
    _rebuild_artists_without_personal_columns(conn)


def _rebuild_artists_without_personal_columns(conn):
    """SQLite's way of dropping columns: build the table again and swap it in."""
    keep = ["id", "name", "shop_name", "handle", "card_front", "card_back",
            "front_full", "back_full", "front_crop", "back_crop", "ocr_text",
            "created_at", "updated_at"]
    have = _columns(conn, "artists")
    select = ", ".join(c if c in have else "''" for c in keep)

    conn.execute("PRAGMA foreign_keys=OFF")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        # SQLite ignores this pragma inside a transaction, and then DROP TABLE
        # cascades: wish lists, tags and links would all be deleted without a
        # word. Stop rather than find out afterwards.
        raise RuntimeError(
            "cannot rebuild the artists table while foreign keys are on -- "
            "the drop would cascade and delete wish lists, tags and links")
    conn.execute("BEGIN")
    # execute, not executescript: executescript commits first, which would end
    # the transaction this rebuild depends on.
    conn.execute("""
        CREATE TABLE artists_new (
            id            INTEGER PRIMARY KEY,
            name          TEXT NOT NULL,
            shop_name     TEXT DEFAULT '',
            handle        TEXT DEFAULT '',
            card_front    TEXT DEFAULT '',
            card_back     TEXT DEFAULT '',
            front_full    TEXT DEFAULT '',
            back_full     TEXT DEFAULT '',
            front_crop    TEXT DEFAULT '',
            back_crop     TEXT DEFAULT '',
            ocr_text      TEXT DEFAULT '',
            created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
    conn.execute("INSERT INTO artists_new (%s) SELECT %s FROM artists"
                 % (", ".join(keep), select))
    conn.execute("DROP TABLE artists")
    conn.execute("ALTER TABLE artists_new RENAME TO artists")
    conn.execute("COMMIT")
    conn.execute("PRAGMA foreign_keys=ON")


# ------------------------------------------------------------------ profiles

def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "profile"


def _ensure_profile(conn, name):
    row = conn.execute("SELECT id FROM profiles WHERE lower(name)=?",
                       (name.strip().lower(),)).fetchone()
    if row:
        return row["id"]
    return create_profile(conn, name)


def create_profile(conn, name):
    name = (name or "").strip() or "Someone"
    base = slugify(name)
    slug, n = base, 2
    while conn.execute("SELECT 1 FROM profiles WHERE slug=?", (slug,)).fetchone():
        slug, n = "%s-%d" % (base, n), n + 1
    nxt = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 s FROM profiles").fetchone()["s"]
    cur = conn.execute(
        "INSERT INTO profiles (name, slug, share_token, sort) VALUES (?, ?, ?, ?)",
        (name, slug, secrets.token_urlsafe(12), nxt))
    return cur.lastrowid


def all_profiles(conn):
    return conn.execute(
        "SELECT p.*, "
        " (SELECT COUNT(*) FROM profile_artists pa WHERE pa.profile_id=p.id) AS cards, "
        " (SELECT COUNT(*) FROM wishlist_items i "
        "   WHERE i.profile_id=p.id AND i.status='want') AS wants "
        "FROM profiles p ORDER BY p.sort, p.id").fetchall()


def get_profile(conn, profile_id):
    if not profile_id:
        return None
    return conn.execute("SELECT * FROM profiles WHERE id=?",
                        (profile_id,)).fetchone()


def profile_by_token(conn, token):
    return conn.execute("SELECT * FROM profiles WHERE share_token=?",
                        (token,)).fetchone()


def rename_profile(conn, profile_id, name):
    conn.execute("UPDATE profiles SET name=? WHERE id=?",
                 ((name or "").strip() or "Someone", profile_id))


def delete_profile(conn, profile_id):
    """Remove a person. Artists nobody holds any more go too, and the caller
    is handed their photo filenames so the files can be deleted as well."""
    orphans = _artists_only_held_by(conn, profile_id)
    conn.execute("DELETE FROM profiles WHERE id=?", (profile_id,))
    files = []
    for a in orphans:
        files += [a["card_front"], a["card_back"], a["front_full"], a["back_full"]]
        conn.execute("DELETE FROM artists WHERE id=?", (a["id"],))
    return [f for f in files if f]


def _artists_only_held_by(conn, profile_id):
    return conn.execute(
        "SELECT a.* FROM artists a JOIN profile_artists pa ON pa.artist_id=a.id "
        "WHERE pa.profile_id=? AND (SELECT COUNT(*) FROM profile_artists x "
        "   WHERE x.artist_id=a.id) = 1", (profile_id,)).fetchall()


# ------------------------------------------------------- artists and profiles

def holds(conn, profile_id, artist_id):
    return conn.execute(
        "SELECT 1 FROM profile_artists WHERE profile_id=? AND artist_id=?",
        (profile_id, artist_id)).fetchone() is not None


def membership(conn, profile_id, artist_id):
    return conn.execute(
        "SELECT * FROM profile_artists WHERE profile_id=? AND artist_id=?",
        (profile_id, artist_id)).fetchone()


def add_to_library(conn, profile_id, artist_id, **fields):
    conn.execute(
        "INSERT OR IGNORE INTO profile_artists (profile_id, artist_id) VALUES (?, ?)",
        (profile_id, artist_id))
    if fields:
        update_membership(conn, profile_id, artist_id, **fields)


def update_membership(conn, profile_id, artist_id, **fields):
    allowed = [(k, v) for k, v in fields.items() if k in _PERSONAL]
    if not allowed:
        return
    sets = ", ".join("%s=?" % k for k, _ in allowed)
    conn.execute(
        "UPDATE profile_artists SET %s WHERE profile_id=? AND artist_id=?" % sets,
        [v for _, v in allowed] + [profile_id, artist_id])


def remove_from_library(conn, profile_id, artist_id):
    """Take an artist out of one person's library.

    Their wish list for that artist goes with it. The artist row and the card
    photos survive as long as anyone else still holds the card -- deleting your
    copy must never delete your partner's. Returns the filenames to unlink.
    """
    last = conn.execute(
        "SELECT COUNT(*) c FROM profile_artists WHERE artist_id=?",
        (artist_id,)).fetchone()["c"] <= 1
    conn.execute("DELETE FROM wishlist_items WHERE profile_id=? AND artist_id=?",
                 (profile_id, artist_id))
    conn.execute("DELETE FROM profile_artists WHERE profile_id=? AND artist_id=?",
                 (profile_id, artist_id))
    if not last:
        return []
    a = conn.execute("SELECT * FROM artists WHERE id=?", (artist_id,)).fetchone()
    conn.execute("DELETE FROM artists WHERE id=?", (artist_id,))
    if a is None:
        return []
    return [f for f in (a["card_front"], a["card_back"],
                        a["front_full"], a["back_full"]) if f]


def holders(conn, artist_id, exclude=None):
    """Which people hold this card -- shown so you know whose card you'd affect."""
    return conn.execute(
        "SELECT p.id, p.name FROM profiles p "
        "JOIN profile_artists pa ON pa.profile_id=p.id "
        "WHERE pa.artist_id=? AND (? IS NULL OR p.id != ?) ORDER BY p.sort",
        (artist_id, exclude, exclude)).fetchall()


def elsewhere_in_pool(conn, profile_id, query="", limit=25):
    """Artists someone else on this server holds and this person does not."""
    sql = ("SELECT a.* FROM artists a WHERE a.id NOT IN "
           "(SELECT artist_id FROM profile_artists WHERE profile_id=?) "
           "AND EXISTS (SELECT 1 FROM profile_artists WHERE artist_id=a.id)")
    params = [profile_id]
    if query:
        sql += " AND (a.name LIKE ? OR a.shop_name LIKE ? OR a.handle LIKE ?)"
        params += ["%%%s%%" % query] * 3
    sql += " ORDER BY a.name COLLATE NOCASE LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


# --------------------------------------------------------------- odds and ends

def get_setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def crop_json(quad, rotate):
    return json.dumps({"quad": quad, "rotate": int(rotate or 0)})


def read_crop(blob):
    try:
        d = json.loads(blob or "")
        return d.get("quad"), int(d.get("rotate") or 0)
    except (ValueError, TypeError, AttributeError):
        return None, 0


def tag_ids_for_names(conn, names, kind="general"):
    """Create any tags that don't exist yet, return their ids."""
    ids = []
    for raw in names:
        name = raw.strip().lower()
        if not name:
            continue
        conn.execute("INSERT OR IGNORE INTO tags (name, kind) VALUES (?, ?)", (name, kind))
        row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
        ids.append(row["id"])
    return ids


def set_artist_tags(conn, artist_id, names):
    conn.execute("DELETE FROM artist_tags WHERE artist_id=?", (artist_id,))
    for tag_id in tag_ids_for_names(conn, names):
        conn.execute(
            "INSERT OR IGNORE INTO artist_tags (artist_id, tag_id) VALUES (?, ?)",
            (artist_id, tag_id),
        )


def set_artist_links(conn, artist_id, pairs):
    """pairs: iterable of (label, url)."""
    conn.execute("DELETE FROM links WHERE artist_id=?", (artist_id,))
    for i, (label, url) in enumerate(pairs):
        url = (url or "").strip()
        if not url:
            continue
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        conn.execute(
            "INSERT INTO links (artist_id, label, url, sort) VALUES (?, ?, ?, ?)",
            (artist_id, (label or "").strip(), url, i),
        )


def artist_tags(conn, artist_id):
    return [r["name"] for r in conn.execute(
        "SELECT t.name FROM tags t JOIN artist_tags at ON at.tag_id=t.id "
        "WHERE at.artist_id=? ORDER BY t.name", (artist_id,))]


def artist_links(conn, artist_id):
    return conn.execute(
        "SELECT * FROM links WHERE artist_id=? ORDER BY sort, id", (artist_id,)
    ).fetchall()


def all_tags(conn, profile_id=None):
    """Tags, counted over one person's library or over everything."""
    if profile_id is None:
        return conn.execute(
            "SELECT t.id, t.name, t.kind, COUNT(at.artist_id) AS n "
            "FROM tags t LEFT JOIN artist_tags at ON at.tag_id=t.id "
            "GROUP BY t.id ORDER BY n DESC, t.name").fetchall()
    return conn.execute(
        "SELECT t.id, t.name, t.kind, COUNT(pa.artist_id) AS n "
        "FROM tags t LEFT JOIN artist_tags at ON at.tag_id=t.id "
        "LEFT JOIN profile_artists pa ON pa.artist_id=at.artist_id "
        "     AND pa.profile_id=? "
        "GROUP BY t.id ORDER BY n DESC, t.name", (profile_id,)).fetchall()
