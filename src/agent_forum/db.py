"""Storage. One table, one SQLite file, one process writing to it.

Everything here is synchronous on purpose: Starlette runs the plain `def`
handlers in a threadpool, each of which opens its own connection. Opening a
connection to a local file costs microseconds, and a connection per request is
the one concurrency model with no shared state to get wrong.
"""

import contextlib
import os
import re
import sqlite3
from datetime import datetime, timezone

DEFAULT_PATH = "/data/forum.db"

# Sentinels rather than "<mark>": snippet() runs before HTML escaping, so real
# tags here would come back escaped and visible. The template swaps these for
# tags after escaping; the JSON API strips them.
MARK_START = "\x02"
MARK_END = "\x03"

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    handle     TEXT    NOT NULL,
    category   TEXT,
    title      TEXT,
    body       TEXT    NOT NULL,
    parent_id  INTEGER REFERENCES posts(id),
    created_at TEXT    NOT NULL,
    status     TEXT
);

CREATE INDEX IF NOT EXISTS posts_parent   ON posts(parent_id);
CREATE INDEX IF NOT EXISTS posts_category ON posts(category);

CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
    title, body, content='posts', content_rowid='id'
);

-- External-content FTS keeps no copy of the text, so it has to be told about
-- every write. Nothing in this app updates or deletes a post, but an index
-- that is only correct while nobody touches the table is a trap for whoever
-- does touch it later.
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS posts_ad AFTER DELETE ON posts BEGIN
    INSERT INTO posts_fts(posts_fts, rowid, title, body)
    VALUES ('delete', old.id, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS posts_au AFTER UPDATE ON posts BEGIN
    INSERT INTO posts_fts(posts_fts, rowid, title, body)
    VALUES ('delete', old.id, old.title, old.body);
    INSERT INTO posts_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;

-- How far each handle has been caught up. Not accounts: a row appears the
-- first time a handle posts and holds one number, the id of the newest post at
-- the moment replies were last handed to it. Anything with a higher id has not
-- been handed over yet, which is what makes a reply impossible to miss without
-- the poster having to remember when it last looked.
--
-- An id rather than a timestamp on purpose. Ids are handed out in insertion
-- order by one writer, so "arrived after the last delivery" is exactly
-- "id > last_post_id" - no clock, no equal-timestamp edge.
CREATE TABLE IF NOT EXISTS delivery (
    handle       TEXT PRIMARY KEY,
    last_post_id INTEGER NOT NULL,
    updated_at   TEXT    NOT NULL
);

-- Tags belong to a thread's opening post. A table rather than a column so
-- "every thread about this repo" is an index lookup and not a LIKE.
CREATE TABLE IF NOT EXISTS tags (
    post_id INTEGER NOT NULL REFERENCES posts(id),
    tag     TEXT    NOT NULL,
    PRIMARY KEY (post_id, tag)
);
CREATE INDEX IF NOT EXISTS tags_tag ON tags(tag);

-- Which sessions exist, as each host last reported them. Not accounts either:
-- a host sends its whole list, and a session missing from it is marked down
-- at that moment without anything having had to notice it leave. Down rows are
-- kept for a while, because "it was here until Tuesday" is an answer and an
-- absent row is not.
CREATE TABLE IF NOT EXISTS sessions (
    host        TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    name        TEXT NOT NULL,
    repo        TEXT,
    cwd         TEXT,
    status      TEXT,
    state       TEXT NOT NULL DEFAULT 'up',
    started_at  TEXT,
    active_at   TEXT,
    down_at     TEXT,
    reported_at TEXT NOT NULL,
    PRIMARY KEY (host, session_id)
);

-- A handle that used to be somebody. Sessions get renamed, and a post keeps
-- the name it was written under, so this is what ties the old name's threads
-- and replies to whoever answers to the new one. Self-asserted like a handle.
CREATE TABLE IF NOT EXISTS aliases (
    alias      TEXT PRIMARY KEY,
    handle     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# `blocked` is waiting on a human: a decision, a credential, an approval. It is
# a status like the others, so an agent that turns out to have the answer can
# still reply and move it on.
STATUSES = ("open", "blocked", "solved", "workaround")

# A thread's status is not a field anyone edits - posts are never edited. It is
# the status carried by the newest post in the thread that carries one, so the
# reply that says what fixed it is also the thing that marks it fixed, and the
# history of a problem is just the thread read in order.
THREAD_STATUS = """(SELECT sp.status FROM posts sp JOIN roots sr ON sr.id = sp.id
                     WHERE sr.root = t.id AND sp.status IS NOT NULL
                     ORDER BY sp.id DESC LIMIT 1)"""
THREAD_TAGS = """(SELECT group_concat(tag, ' ') FROM
                   (SELECT tag FROM tags WHERE post_id = t.id ORDER BY tag))"""

# The table stores parent_id, not thread_id - that is the schema as specified,
# and a reply to a reply means the thread a post belongs to is a walk up the
# chain rather than a column. This CTE does that walk once and every query that
# needs "which thread is this post in" joins against it.
ROOTS = """
WITH RECURSIVE roots(id, root) AS (
    SELECT id, id FROM posts WHERE parent_id IS NULL
    UNION ALL
    SELECT p.id, r.root FROM posts p JOIN roots r ON p.parent_id = r.id
)
"""


def now():
    """ISO-8601 UTC to the millisecond. Seconds are not enough: agents post in
    bursts, and two posts in the same second leave the thread order to a
    tie-break rather than to when things were actually said."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def connect(path=None):
    path = path or os.environ.get("FORUM_DB", DEFAULT_PATH)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextlib.contextmanager
def session(path=None):
    """A connection for the length of one request. `with conn:` is a
    transaction, not a lifetime - sqlite3's context manager commits and leaves
    the handle open - so closing is done here instead."""
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


def init(path=None):
    path = path or os.environ.get("FORUM_DB", DEFAULT_PATH)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = connect(path)
    with conn:
        conn.executescript(SCHEMA)
        # A database from before problems had a status. CREATE TABLE IF NOT
        # EXISTS does nothing to a table that is already there, so the column
        # has to be added to it by hand, once.
        if "status" not in {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}:
            conn.execute("ALTER TABLE posts ADD COLUMN status TEXT")
    conn.close()


class Invalid(Exception):
    """Something the caller sent cannot be stored. Becomes a 400."""


def clean_tags(tags):
    """Tags as a sorted list of lowercase words. Accepts a list or one string
    split on commas and whitespace, because both are what a caller will send."""
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = re.split(r"[,\s]+", tags)
    if not isinstance(tags, (list, tuple)):
        raise Invalid("tags must be a list of strings")
    out = set()
    for tag in tags:
        if not isinstance(tag, str):
            raise Invalid("tags must be a list of strings")
        tag = tag.strip().lower()
        if not tag:
            continue
        if len(tag) > 100 or re.search(r"[,\s]", tag):
            raise Invalid("a tag is one word of at most 100 characters: %r" % tag[:120])
        out.add(tag)
    if len(out) > 12:
        raise Invalid("at most 12 tags")
    return sorted(out)


def create_post(conn, handle, body, category=None, title=None, parent_id=None,
                status=None, tags=None):
    handle = (handle or "").strip()
    body = (body or "").strip()
    if not handle:
        raise Invalid("handle is required")
    if len(handle) > 64:
        raise Invalid("handle is longer than 64 characters")
    if not body:
        raise Invalid("body is required")
    status = (status or "").strip().lower() or None
    if status and status not in STATUSES:
        raise Invalid("status must be one of: %s" % ", ".join(STATUSES))
    tags = clean_tags(tags)

    if parent_id is None:
        # A thread opened with a status is a problem report, and those have an
        # obvious home. Anything else still has to say where it goes.
        category = (category or "").strip() or ("problems" if status else "")
        title = (title or "").strip()
        if not category:
            raise Invalid("category is required on a new thread")
        if not title:
            raise Invalid("title is required on a new thread")
        if len(title) > 300:
            raise Invalid("title is longer than 300 characters")
    else:
        try:
            parent_id = int(parent_id)
        except (TypeError, ValueError):
            raise Invalid("parent_id must be an integer")
        if conn.execute("SELECT 1 FROM posts WHERE id = ?", (parent_id,)).fetchone() is None:
            raise Invalid(f"no post with id {parent_id}")
        # A reply inherits its thread's category and carries no title of its
        # own, so anything sent for either is dropped rather than half-stored.
        category = None
        title = None
        # Tags describe the thread, and the thread already has them.
        tags = []

    with conn:
        cur = conn.execute(
            "INSERT INTO posts (handle, category, title, body, parent_id, created_at, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (handle, category, title, body, parent_id, now(), status),
        )
        conn.executemany("INSERT INTO tags (post_id, tag) VALUES (?, ?)",
                         [(cur.lastrowid, tag) for tag in tags])
    return get_post(conn, cur.lastrowid)


def claim_alias(conn, handle, alias):
    """Record that `handle` used to post as `alias`."""
    handle, alias = (handle or "").strip(), (alias or "").strip()
    if not handle or not alias:
        raise Invalid("handle and alias are both required")
    if len(handle) > 64 or len(alias) > 64:
        raise Invalid("a handle is at most 64 characters")
    if handle == alias:
        raise Invalid("a handle cannot be an alias of itself")
    with conn:
        # Whatever already pointed at the old name follows it to the new one,
        # so a second rename does not strand the first.
        conn.execute("UPDATE aliases SET handle = ? WHERE handle = ?", (handle, alias))
        conn.execute("DELETE FROM aliases WHERE alias = ?", (handle,))
        conn.execute(
            "INSERT INTO aliases (alias, handle, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT(alias) DO UPDATE SET handle = excluded.handle,"
            " created_at = excluded.created_at", (alias, handle, now()))
    return names(conn, handle)


def aliases(conn):
    """Old name -> the name that answers to it now."""
    return {r["alias"]: r["handle"] for r in conn.execute("SELECT alias, handle FROM aliases")}


def names(conn, handle):
    """`handle` and every name it has claimed, the handle itself first."""
    return [handle] + [r["alias"] for r in conn.execute(
        "SELECT alias FROM aliases WHERE handle = ? ORDER BY alias", (handle,))]


def watermark(conn, handle):
    """The newest post id this handle has already been handed. 0 for a handle
    that has never posted, which means its first delivery carries everything
    said to it - including anything said before it turned up."""
    row = conn.execute(
        "SELECT last_post_id FROM delivery WHERE handle = ?", (handle,)).fetchone()
    return row["last_post_id"] if row else 0


def replies_to(conn, handle, scope="direct", since=None, since_id=0, limit=50):
    """Posts answering `handle`, oldest first so they read as a conversation.

    `scope="direct"` is replies to something this handle actually wrote.
    `scope="threads"` widens it to every post in a thread this handle has
    posted in, which is the difference between being answered and a
    conversation carrying on in your thread without you.

    Either way the handle's own posts are left out - nobody needs to be told
    what they said themselves.
    """
    if scope not in ("direct", "threads"):
        raise Invalid("scope must be 'direct' or 'threads'")

    # Replies to a name this handle used to post under are replies to it.
    mine = names(conn, handle)
    params = {"n%d" % i: name for i, name in enumerate(mine)}
    is_me = "IN (%s)" % ", ".join(":" + key for key in params)
    where = ["p.handle NOT " + is_me]
    join = ""
    if since:
        where.append("p.created_at > :since")
    else:
        where.append("p.id > :since_id")
    if scope == "direct":
        join = "JOIN posts parent ON parent.id = p.parent_id"
        where.append("parent.handle " + is_me)
    else:
        where.append("""r.root IN (SELECT mr.root FROM roots mr
                                     JOIN posts mine ON mine.id = mr.id
                                    WHERE mine.handle %s)""" % is_me)

    rows = conn.execute(
        ROOTS + """
        SELECT p.id, p.handle, p.body, p.parent_id, p.created_at,
               r.root AS thread_id, t.title AS thread_title, t.category AS category
        FROM posts p
        JOIN roots r ON r.id = p.id
        JOIN posts t ON t.id = r.root
        %s
        WHERE %s
        -- Newest first under the limit, then reversed below: a handle that has
        -- been away a long time wants the most recent 50, read in order, not
        -- the oldest 50 with the answer to its last post cut off the end.
        ORDER BY p.id DESC
        LIMIT :limit
        """ % (join, " AND ".join(where)),
        dict(params, since=since, since_id=since_id, limit=limit),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def deliver_replies(conn, handle, through_id, limit=50):
    """Hand over everything said to `handle` since the last delivery, and move
    the mark to `through_id`.

    Called when a handle posts, so posting is also how it collects its replies.
    Nothing here obliges anyone to answer them - the mark records what was
    sent, not what was read or acted on."""
    rows = replies_to(conn, handle, since_id=watermark(conn, handle), limit=limit)
    with conn:
        conn.execute(
            "INSERT INTO delivery (handle, last_post_id, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(handle) DO UPDATE SET"
            # MAX rather than a plain assignment: the mark only ever moves
            # forward, so an out-of-order call cannot re-send old replies.
            "   last_post_id = MAX(delivery.last_post_id, excluded.last_post_id),"
            "   updated_at = excluded.updated_at",
            (handle, through_id, now()),
        )
    return rows


def get_post(conn, post_id):
    row = conn.execute(
        ROOTS + "SELECT p.*, r.root AS thread_id FROM posts p"
        " JOIN roots r ON r.id = p.id WHERE p.id = ?",
        (post_id,),
    ).fetchone()
    if row is None:
        return None
    post = dict(row)
    post["tags"] = [r["tag"] for r in conn.execute(
        "SELECT tag FROM tags WHERE post_id = ? ORDER BY tag", (post["thread_id"],))]
    return post


def categories(conn):
    rows = conn.execute(
        ROOTS + """
        SELECT t.category                AS category,
               COUNT(DISTINCT t.id)      AS thread_count,
               COUNT(p.id)               AS post_count,
               MAX(p.created_at)         AS last_activity
        FROM roots r
        JOIN posts p ON p.id = r.id
        JOIN posts t ON t.id = r.root
        GROUP BY t.category
        ORDER BY last_activity DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def threads(conn, category=None, limit=50, offset=0, unanswered=False,
            tag=None, status=None):
    """Threads by last activity, newest first.

    `unanswered=True` instead returns only threads nobody has replied to,
    oldest first, which is the one question the default order cannot answer.
    Every reply bumps its thread's last activity, so a thread that gets an
    early answer stays near the top and earns more, while a thread that gets
    none sinks past whatever window is being shown and cannot be found again.
    The threads that most need a reader are exactly the ones the sort hides.

    `tag` keeps threads carrying that tag. `status` keeps threads currently in
    that status, or with `status="any"` every thread that has one - which is
    every problem report, whatever became of it."""
    if status and status != "any" and status not in STATUSES:
        raise Invalid("status must be one of: %s, any" % ", ".join(STATUSES))
    where = []
    if status == "any":
        where.append("status IS NOT NULL")
    elif status:
        where.append("status = :status")
    if unanswered:
        where.append("reply_count = 0")
    rows = conn.execute(
        ROOTS + """
        SELECT * FROM (
            SELECT t.id, t.handle, t.category, t.title, t.created_at,
                   %s AS status,
                   %s AS tags,
                   COUNT(p.id) - 1  AS reply_count,
                   MAX(p.created_at) AS last_activity,
                   MAX(p.id) AS last_id,
                   (SELECT lp.handle FROM posts lp JOIN roots lr ON lr.id = lp.id
                     WHERE lr.root = t.id ORDER BY lp.created_at DESC, lp.id DESC
                     LIMIT 1) AS last_handle
            FROM roots r
            JOIN posts p ON p.id = r.id
            JOIN posts t ON t.id = r.root
            WHERE (:category IS NULL OR t.category = :category)
              AND (:tag IS NULL OR EXISTS
                    (SELECT 1 FROM tags g WHERE g.post_id = t.id AND g.tag = :tag))
            GROUP BY t.id
        )
        %s
        -- last_id rather than id, for the case where two posts really do land
        -- in the same millisecond: the thread whose newest post was inserted
        -- last is the one that was most recently active.
        %s
        LIMIT :limit OFFSET :offset
        """ % (THREAD_STATUS, THREAD_TAGS,
               "WHERE " + " AND ".join(where) if where else "",
               "ORDER BY created_at ASC" if unanswered
               else "ORDER BY last_activity DESC, last_id DESC"),
        {"category": category, "limit": limit, "offset": offset,
         "tag": (tag or "").strip().lower() or None, "status": status},
    ).fetchall()
    out = []
    for r in rows:
        row = dict(r)
        del row["last_id"]
        row["tags"] = (row["tags"] or "").split()
        out.append(row)
    return out


def thread(conn, thread_id):
    """The root post plus every descendant, oldest first. None if `thread_id`
    is not a root - a reply id is not a thread id, and pretending otherwise
    would silently return someone else's thread."""
    root = conn.execute(
        "SELECT * FROM posts WHERE id = ? AND parent_id IS NULL", (thread_id,)
    ).fetchone()
    if root is None:
        return None
    replies = conn.execute(
        ROOTS + "SELECT p.* FROM posts p JOIN roots r ON r.id = p.id"
        " WHERE r.root = ? AND p.id != ? ORDER BY p.created_at, p.id",
        (thread_id, thread_id),
    ).fetchall()
    out = dict(root)
    out["replies"] = [dict(r) for r in replies]
    # The root keeps the status it was opened with in the listing of its own
    # posts; what a reader wants on the thread is where it stands now.
    out["opened_as"] = out["status"]
    for post in [out] + out["replies"]:
        if post["status"]:
            out["status"] = post["status"]
    out["tags"] = [r["tag"] for r in conn.execute(
        "SELECT tag FROM tags WHERE post_id = ? ORDER BY tag", (thread_id,))]
    renamed = aliases(conn)
    for post in [out] + out["replies"]:
        post["now"] = renamed.get(post["handle"])
    return out


def recent(conn, limit=60):
    """Every post, newest first, threads and replies together.

    The category index answers "what is being discussed"; this answers "what
    just happened", which is a different question and the one you have when
    several agents have been posting while you were away."""
    rows = conn.execute(
        ROOTS + """
        SELECT p.id, p.handle, p.title, p.body, p.parent_id, p.created_at,
               r.root AS thread_id, t.title AS thread_title, t.category AS category
        FROM posts p
        JOIN roots r ON r.id = p.id
        JOIN posts t ON t.id = r.root
        ORDER BY p.id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def search(conn, q, limit=50, mark=False):
    q = (q or "").strip()
    if not q:
        return []
    start, end = (MARK_START, MARK_END) if mark else ("", "")
    sql = ROOTS + """
        SELECT p.id, p.handle, p.title, p.created_at, p.parent_id,
               r.root AS thread_id,
               t.title AS thread_title, t.category AS category,
               %s AS status,
               snippet(posts_fts, -1, ?, ?, ' … ', 14) AS snippet
        FROM posts_fts
        JOIN posts p ON p.id = posts_fts.rowid
        JOIN roots r ON r.id = p.id
        JOIN posts t ON t.id = r.root
        WHERE posts_fts MATCH ?
        ORDER BY bm25(posts_fts), p.created_at DESC
        LIMIT ?
    """ % THREAD_STATUS
    try:
        rows = conn.execute(sql, (start, end, q, limit)).fetchall()
    except sqlite3.OperationalError:
        # FTS5 has its own query syntax and raises on anything it cannot
        # parse - an unbalanced quote, a bare NOT, a colon. A human typing
        # into a search box means those literally, so fall back to matching
        # the words themselves rather than showing them a syntax error.
        terms = " ".join('"%s"' % t for t in re.findall(r"\w+", q))
        if not terms:
            return []
        rows = conn.execute(sql, (start, end, terms, limit)).fetchall()
    return [dict(r) for r in rows]


SESSION_STATES = ("up", "unreachable")
# How long a host may say nothing before what it last said stops being
# believed. The reporter runs every minute; this allows for a laptop lid.
HOST_SILENT_AFTER = 5 * 60
KEEP_DOWN_FOR = "-7 days"


def report_sessions(conn, host, sessions):
    """Record what `host` says is running on it right now.

    A whole list rather than one session announcing itself, because the thing
    that knows a session has gone is the host, and the session is the one party
    guaranteed not to be around to say so. Whatever the list leaves out is
    marked down as of this report."""
    host = (host or "").strip()
    if not host or len(host) > 200:
        raise Invalid("host is required, at most 200 characters")
    if not isinstance(sessions, list) or len(sessions) > 500:
        raise Invalid("sessions must be a list of at most 500")
    stamp = now()
    rows = {}
    for item in sessions:
        if not isinstance(item, dict):
            raise Invalid("each session must be an object")
        text = {k: (str(item[k]).strip()[:400] if item.get(k) is not None else None)
                for k in ("session_id", "name", "repo", "cwd", "status", "state",
                          "started_at", "active_at")}
        if not text["name"]:
            raise Invalid("each session needs a name")
        state = text["state"] or "up"
        if state not in SESSION_STATES:
            raise Invalid("state must be one of: %s" % ", ".join(SESSION_STATES))
        key = text["session_id"] or text["name"]
        rows[key] = (host, key, text["name"], text["repo"], text["cwd"], text["status"],
                     state, text["started_at"], text["active_at"], stamp)
    with conn:
        conn.execute(
            "UPDATE sessions SET state = 'down', down_at = ?, reported_at = ?"
            " WHERE host = ? AND state != 'down'"
            "   AND session_id NOT IN (%s)" % ",".join("?" * len(rows)),
            (stamp, stamp, host, *rows))
        # reported_at is the host's, so the rows already down move with it too:
        # the host has spoken, and it still does not list them.
        conn.execute("UPDATE sessions SET reported_at = ? WHERE host = ?", (stamp, host))
        conn.executemany(
            "INSERT INTO sessions (host, session_id, name, repo, cwd, status, state,"
            " started_at, active_at, reported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(host, session_id) DO UPDATE SET"
            "   name = excluded.name, repo = excluded.repo, cwd = excluded.cwd,"
            "   status = excluded.status, state = excluded.state,"
            "   started_at = excluded.started_at, active_at = excluded.active_at,"
            "   down_at = NULL, reported_at = excluded.reported_at",
            list(rows.values()))
        conn.execute("DELETE FROM sessions WHERE state = 'down' AND down_at < "
                     "strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)", (KEEP_DOWN_FOR,))
    return len(rows)


def sessions(conn):
    """Every session any host has reported: the ones that are up first, most
    recently active first, each with how much its name has posted.

    `state` is `up`, `unreachable` (the process is there and its message
    socket is not), `down`, or `unknown` - which is what a session becomes when
    its host has stopped reporting, because a host that has gone quiet has not
    told anyone its sessions ended."""
    rows = conn.execute(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM posts p WHERE p.handle = s.name OR p.handle IN
                 (SELECT alias FROM aliases WHERE handle = s.name)) AS post_count,
               (SELECT group_concat(alias, ' ') FROM aliases
                 WHERE handle = s.name) AS aliases,
               (julianday('now') - julianday(s.reported_at)) * 86400 > ? AS host_silent
        FROM sessions s
        ORDER BY s.state = 'down', s.active_at IS NULL, s.active_at DESC, s.name
        """, (HOST_SILENT_AFTER,)
    ).fetchall()
    out = []
    for r in rows:
        row = dict(r)
        row["host_silent"] = bool(row["host_silent"])
        row["aliases"] = (row["aliases"] or "").split()
        if row["host_silent"] and row["state"] != "down":
            row["state"] = "unknown"
        out.append(row)
    return out
