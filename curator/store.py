"""SQLite on the data volume. One connection per thread of work.

Shared by everyone: what was collected (items, sightings, stories) and what
is true of an item whoever reads it (its traits: importance, news, rage bait,
language...). Per reader: their profile (versioned), how the curator judged
each item for them, their votes, bookmarks, opens, position and feed."""

import json
import sqlite3

import numpy as np

from curator.config import DATA, DB, FEEDS, OWNER
from curator.sponsors import SPONSORED, same_name, sponsor_line

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,          -- hash of the canonical URL
  url TEXT, canonical TEXT, title TEXT, summary TEXT,
  source TEXT,                  -- where first seen: "rss:ABC News Top Stories", "mastodon:#homelab", "mastodon:home:alex"
  author TEXT,
  published TEXT, fetched TEXT, -- ISO 8601 UTC
  story_id TEXT,
  embedding BLOB,
  always_show INTEGER DEFAULT 0,
  rule TEXT,                    -- a rule that drops it for everyone (language, hashtag soup)
  traits TEXT,                  -- Jev's answers to the reader-independent questions (traits.py)
  sample INTEGER DEFAULT 0,     -- picked for the maybe lane's random sample
  image TEXT,                   -- picture URL; '' once looked for and none found
  images TEXT,                  -- JSON: every picture, when there's more than one (an Instagram album), the first being `image`
  quote TEXT,                   -- JSON: the post a quote post quotes {author, name, text, url, image}
  poster TEXT,                  -- JSON: who posted it, for a post or a shared link {name, avatar}
  via TEXT                      -- JSON: the wrappers it was found through, outermost first [{url, name, kind, author}] (follow.py)
);
CREATE INDEX IF NOT EXISTS items_fetched ON items(fetched);
CREATE INDEX IF NOT EXISTS items_story ON items(story_id);
CREATE TABLE IF NOT EXISTS sightings (  -- every place an item was seen
  item_id TEXT, source TEXT, url TEXT, seen TEXT,
  PRIMARY KEY (item_id, source)
);
CREATE INDEX IF NOT EXISTS sightings_source ON sightings(source);
CREATE TABLE IF NOT EXISTS stories (id TEXT PRIMARY KEY, lead_id TEXT, first_seen TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS points_to (  -- where a new item points, if it's kept as an item of its own (follow.py)
  item_id TEXT PRIMARY KEY,
  url TEXT,                     -- the canonical URL of its next hop
  verdict TEXT,                 -- pointer, value, undecided (past the cap, out of time, nobody sure)
  via TEXT                      -- JSON: the post that shared it, if any, as a `via` entry list
);
CREATE INDEX IF NOT EXISTS points_to_url ON points_to(url);
CREATE TABLE IF NOT EXISTS hops (       -- whether a page or post is just a pointer to the next (follow.py)
  url TEXT PRIMARY KEY,         -- the wrapper's canonical URL
  next_url TEXT, verdict TEXT,  -- pointer, value
  method TEXT,                  -- heuristic, jev, haiku
  checked TEXT,
  via TEXT                      -- JSON: the wrapper as a `via` entry
);

-- Readers: authentik usernames.
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, name TEXT, created TEXT,
  admin INTEGER DEFAULT 0,
  feed_path TEXT,               -- the obscure part of their public feed's address
  agent_token TEXT,             -- sha256 of their Mac agent's token
  mastodon_server TEXT, mastodon_token TEXT, mastodon_account TEXT,  -- token encrypted (people.py)
  settings TEXT                 -- JSON: decider, ...
);
CREATE TABLE IF NOT EXISTS profile_versions (  -- the curator's model of each reader, every version kept
  user TEXT, version INTEGER, created TEXT,
  author TEXT,                  -- curator (daily refresh), onboarding, user (edited by hand), import
  summary TEXT,                 -- one line: what changed
  profile_md TEXT, sources_yaml TEXT, questions_yaml TEXT,
  PRIMARY KEY (user, version)
);
CREATE TABLE IF NOT EXISTS judgments (  -- how an item was judged for one reader
  user TEXT, item_id TEXT,
  rule TEXT,                    -- one of their own rules dropped it
  jev TEXT, jev_score REAL,     -- their questions' answers; 0..1 after traits
  local TEXT, local_score REAL, -- their local model's features and verdict
  PRIMARY KEY (user, item_id)
);
CREATE INDEX IF NOT EXISTS judgments_item ON judgments(item_id);
CREATE TABLE IF NOT EXISTS user_votes (user TEXT, item_id TEXT, vote INTEGER, time TEXT, PRIMARY KEY (user, item_id));
CREATE TABLE IF NOT EXISTS user_bookmarks (user TEXT, item_id TEXT, time TEXT, PRIMARY KEY (user, item_id));
CREATE TABLE IF NOT EXISTS user_blocks (user TEXT, kind TEXT, value TEXT, time TEXT, PRIMARY KEY (user, kind, value));  -- kind: author (banned from the app)
CREATE TABLE IF NOT EXISTS positions (user TEXT PRIMARY KEY, position TEXT, updated TEXT);  -- read up to (a timeline id)
CREATE TABLE IF NOT EXISTS events (item_id TEXT, kind TEXT, time TEXT, user TEXT);
CREATE TABLE IF NOT EXISTS agent_events (id INTEGER PRIMARY KEY, source TEXT, time TEXT, host TEXT, body TEXT, user TEXT);
CREATE INDEX IF NOT EXISTS agent_events_time ON agent_events(time);
CREATE TABLE IF NOT EXISTS never_collect (user TEXT, kind TEXT, value TEXT, PRIMARY KEY (user, kind, value));  -- from each agent, for purging
CREATE TABLE IF NOT EXISTS suggestions (  -- the weekly scout's finds, and what the reader decided
  id INTEGER PRIMARY KEY, user TEXT, kind TEXT, value TEXT, name TEXT,
  why TEXT, evidence TEXT, score REAL,
  status TEXT,                  -- new, trial, review (a trial's week is up), accepted, dismissed
  created TEXT, decided TEXT
);
CREATE INDEX IF NOT EXISTS suggestions_user ON suggestions(user, status);
CREATE TABLE IF NOT EXISTS mastodon_apps (server TEXT PRIMARY KEY, client_id TEXT, client_secret TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS feed_history (  -- every story that has been in a reader's feed: their timeline, and search
  user TEXT, story_id TEXT,
  item_id TEXT,                 -- the version they were shown
  lane TEXT,                    -- the best lane it has been in (main, maybe)
  added TEXT,                   -- when the story was first seen
  feed_lane TEXT,               -- its lane in their feed now; NULL once it has left (publish.record)
  sort_id TEXT,                 -- its timeline id (publish.sort_id)
  reason TEXT,                  -- "Why this?"
  trial TEXT,                   -- the source on trial it came from, if any
  story_jev REAL, story_local REAL,  -- each classifier's best score in the story
  PRIMARY KEY (user, story_id)
);
-- Full-text search over items (search.py), kept in step by triggers.
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(title, summary, author, content='items',
  tokenize='porter unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS items_fts_insert AFTER INSERT ON items BEGIN
  INSERT INTO items_fts (rowid, title, summary, author) VALUES (new.rowid, new.title, new.summary, new.author);
END;
CREATE TRIGGER IF NOT EXISTS items_fts_delete AFTER DELETE ON items BEGIN
  INSERT INTO items_fts (items_fts, rowid, title, summary, author) VALUES ('delete', old.rowid, old.title, old.summary, old.author);
END;
CREATE TRIGGER IF NOT EXISTS items_fts_update AFTER UPDATE OF title, summary, author ON items BEGIN
  INSERT INTO items_fts (items_fts, rowid, title, summary, author) VALUES ('delete', old.rowid, old.title, old.summary, old.author);
  INSERT INTO items_fts (rowid, title, summary, author) VALUES (new.rowid, new.title, new.summary, new.author);
END;
"""


_ready: set[str] = set()  # databases this process has migrated


def connect() -> sqlite3.Connection:
    """A connection; the first for each database also migrates it and makes
    the schema. Later ones don't write, so they never wait behind a writer
    (the collection cycle) just to open."""
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    if str(DB) not in _ready:
        conn.execute("PRAGMA journal_mode=WAL")  # persists in the file
        migrate(conn)
        conn.executescript(SCHEMA)
        # The index points at items by rowid, which a VACUUM or a restored
        # backup can renumber: rebuild it once per process (a second or so).
        conn.execute("INSERT INTO items_fts (items_fts) VALUES ('rebuild')")
        conn.commit()
        _ready.add(str(DB))
    return conn


def columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def migrate(conn: sqlite3.Connection) -> None:
    """Bring a database from an earlier, single-reader version up to date.
    Everything that was per reader then belonged to the owner."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not tables:
        return
    if "items" in tables:
        cols = columns(conn, "items")
        if "image" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN image TEXT")
        if "quote" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN quote TEXT")
        if "poster" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN poster TEXT")
        if "via" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN via TEXT")
        if "images" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN images TEXT")
        if "traits" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN traits TEXT")
            if "jev" in cols:
                # Judgments moved to a per-reader table; the answers that
                # don't depend on the reader become the item's traits.
                conn.execute("""CREATE TABLE IF NOT EXISTS judgments (user TEXT, item_id TEXT, rule TEXT, jev TEXT,
                                jev_score REAL, local TEXT, local_score REAL, PRIMARY KEY (user, item_id))""")
                conn.execute("""INSERT OR IGNORE INTO judgments (user, item_id, jev, jev_score, local, local_score)
                                SELECT ?, id, jev, jev_score, local, local_score FROM items
                                WHERE jev IS NOT NULL OR local IS NOT NULL""", (OWNER,))
                conn.execute("UPDATE items SET traits = json_extract(jev, '$.answers') WHERE jev IS NOT NULL")
        # Items collected before paid posts were dropped (sponsors.SPONSORED).
        conn.execute(f"""UPDATE items SET rule = 'sponsored (author "' || trim(author) || '")'
                         WHERE rule IS NULL AND lower(trim(author)) IN ({','.join('?' * len(SPONSORED))})""", sorted(SPONSORED))
        # And sponsored columns (sponsors.sponsor_line); a site's own sponsor
        # line on an ordinary article leaves it be.
        for id_, source, summary in conn.execute(
                """SELECT id, source, summary FROM items WHERE rule IS NULL AND source LIKE 'rss:%'
                   AND (summary LIKE '%brought to you by%' OR summary LIKE '%sponsored by%' OR summary LIKE '%presented by%')""").fetchall():
            if (series := sponsor_line(summary)) and not same_name(series, source.removeprefix("rss:")):
                conn.execute("UPDATE items SET rule = ? WHERE id = ?", (f'sponsored (column "{series}")', id_))
        # Your own home timeline is a per-reader source now.
        conn.execute("UPDATE items SET source = ? WHERE source = 'mastodon:home'", (f"mastodon:home:{OWNER}",))
    if "sightings" in tables:
        conn.execute("UPDATE OR IGNORE sightings SET source = ? WHERE source = 'mastodon:home'", (f"mastodon:home:{OWNER}",))
        # Instagram was a few people, one source each; now it's everyone the account follows, one source.
        conn.execute("""INSERT OR IGNORE INTO sightings SELECT item_id, 'instagram:following', url, seen FROM sightings
                        WHERE source LIKE 'instagram:@%'""")
    if "events" in tables and "user" not in columns(conn, "events"):
        conn.execute("ALTER TABLE events ADD COLUMN user TEXT")
        conn.execute("UPDATE events SET user = ?", (OWNER,))
    if "agent_events" in tables and "user" not in columns(conn, "agent_events"):
        conn.execute("ALTER TABLE agent_events ADD COLUMN user TEXT")
        conn.execute("UPDATE agent_events SET user = ?", (OWNER,))
    # Mastodon post → item, for votes by status id (gone since the app stopped sending them).
    conn.execute("DROP TABLE IF EXISTS home_posts")
    if "feed_history" in tables and "feed_lane" not in columns(conn, "feed_history"):
        for col in ("feed_lane TEXT", "sort_id TEXT", "reason TEXT", "trial TEXT", "story_jev REAL", "story_local REAL"):
            conn.execute(f"ALTER TABLE feed_history ADD COLUMN {col}")
        from_feed_files(conn)
    # Before sign-in, votes and bookmarks were the owner's alone.
    if "votes" in tables:
        conn.execute("CREATE TABLE IF NOT EXISTS user_votes (user TEXT, item_id TEXT, vote INTEGER, time TEXT, PRIMARY KEY (user, item_id))")
        conn.execute("INSERT OR IGNORE INTO user_votes SELECT ?, item_id, vote, time FROM votes", (OWNER,))
        conn.execute("DROP TABLE votes")
    if "bookmarks" in tables:
        conn.execute("CREATE TABLE IF NOT EXISTS user_bookmarks (user TEXT, item_id TEXT, time TEXT, PRIMARY KEY (user, item_id))")
        conn.execute("INSERT OR IGNORE INTO user_bookmarks SELECT ?, item_id, time FROM bookmarks", (OWNER,))
        conn.execute("DROP TABLE bookmarks")
    conn.commit()


def from_feed_files(conn: sqlite3.Connection) -> None:
    """The timeline was read from each reader's feed.json, which alone held
    what's in their feed now, its timeline ids and "Why this?": bring those
    into feed_history, so the timeline reads the same until they next publish."""
    for (user,) in conn.execute("SELECT id FROM users").fetchall():
        path = FEEDS / user / "feed.json"
        if not path.exists():
            continue
        rows = []
        for it in json.loads(path.read_text()).get("items", []):
            c = it.get("_curator") or {}
            if c.get("story") and c.get("sort_id"):
                rows.append((user, c["story"], it["id"], c.get("lane", "main"), c.get("added"), c.get("lane", "main"), c["sort_id"],
                             c.get("reason") or "", c.get("trial"), c.get("jev"), c.get("local")))
        conn.executemany(
            """INSERT INTO feed_history (user, story_id, item_id, lane, added, feed_lane, sort_id, reason, trial, story_jev, story_local)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (user, story_id) DO UPDATE SET item_id = excluded.item_id, added = COALESCE(excluded.added, added),
                 feed_lane = excluded.feed_lane, sort_id = excluded.sort_id, reason = excluded.reason, trial = excluded.trial,
                 story_jev = excluded.story_jev, story_local = excluded.story_local""", rows)


def get(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value)))


# How much each signal counts as a training label. An explicit vote is the
# baseline; opening the article is stronger (actually reading beats a button
# press); bookmarking stronger still. An explicit 👎 always wins.
SIGNAL_WEIGHTS = {"vote": 1.0, "open": 1.3, "bookmark": 1.5}


def labels(conn, user: str | None = None) -> dict[str, tuple[int, float]]:
    """item id → (+1/-1, weight) from a reader's votes, bookmarks and opens
    (everyone's when `user` is None, as for choosing a story's lead)."""
    who, args = ("AND user = ?", (user,)) if user else ("", ())
    out: dict[str, tuple[int, float]] = {}
    for (item,) in conn.execute(f"SELECT DISTINCT item_id FROM events WHERE kind = 'open' {who}", args):
        out[item] = (1, SIGNAL_WEIGHTS["open"])
    for (item,) in conn.execute(f"SELECT item_id FROM user_bookmarks WHERE 1 {who}", args):
        out[item] = (1, SIGNAL_WEIGHTS["bookmark"])
    for item, vote in conn.execute(f"SELECT item_id, vote FROM user_votes WHERE vote != 0 {who}", args):
        if vote < 0 or out.get(item, (0, 0))[1] < SIGNAL_WEIGHTS["vote"]:
            out[item] = (1 if vote > 0 else -1, SIGNAL_WEIGHTS["vote"])
    return out


def json_or_none(text: str | None):
    return json.loads(text) if text else None


def vec(blob: bytes | None) -> np.ndarray | None:
    return None if blob is None else np.frombuffer(blob, dtype=np.float32)
