"""HTTP. The reader app (web/) is served from here, and its API needs an
access token from your sign-in provider (OIDC): who you are decides whose timeline,
profile, votes, bookmarks and position you get. A reader's first visit
creates their record; until they've done the onboarding interview, the API
only answers `me` and `onboarding`. Separately: each reader's public feed at
an obscure path, the Mac agent's upload (each reader's own agent token), and
a status page that your reverse proxy should put behind single sign-on (admins)."""

import hmac
import html
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from curator import follow, instagram, judge, mastodon_connect, people, reader, shell, store
from curator.auth import AuthUnavailable, User, user_from_token
from curator.collect import shared_sources
from curator.feeds import DEAD_AFTER
from curator.config import PUBLIC_URL
from curator.people import Profile
from curator.publish import feed_folder
from curator.social import BLUESKY_EVERY

WEB = Path(__file__).resolve().parent.parent / "web"
VERSION = os.environ.get("CURATOR_VERSION", "")  # the deployed commit; the app reloads when it changes
SHELL = shell.build(WEB) if WEB.is_dir() else shell.Shell()  # the reader app's files, hashed (#20)

log = logging.getLogger("curator.http")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bearer(request: Request) -> str:
    return request.headers.get("authorization", "").removeprefix("Bearer ").strip()


@dataclass
class Who:
    user: User
    record: dict
    profile: Profile | None

    @property
    def id(self) -> str:
        return self.user.id


def api(handler, needs_profile: bool = True):
    """A reader API endpoint: needs a valid SSO token; runs the (blocking)
    handler in a thread with a database connection and who's asking."""
    async def endpoint(request: Request) -> Response:
        try:
            user = await run_in_threadpool(user_from_token, bearer(request))
        except AuthUnavailable:
            # The provider is down and we can't check the token: not a 401,
            # which the app takes as signed out (#37); it retries this.
            return JSONResponse({"error": "sign-in unavailable"}, status_code=503, headers={"Retry-After": "30"})
        if user is None:
            return JSONResponse({"error": "sign in"}, status_code=401)
        body = (await request.json() if await request.body() else {}) if request.method in ("POST", "PUT") else {}

        def work():
            conn = store.connect()
            try:
                record = people.ensure_user(conn, user.id, user.name)
                who = Who(user, record, people.profile(conn, user.id))
                if needs_profile and who.profile is None:
                    return JSONResponse({"error": "onboarding"}, status_code=409)
                return handler(conn, who, request, body)
            finally:
                conn.close()

        result = await run_in_threadpool(work)
        return result if isinstance(result, Response) else JSONResponse(result)
    return endpoint


def changed(request: Request, who: Who) -> None:
    """The reader's signals or profile changed: retrain and re-publish soon."""
    request.app.state.rescore.add(who.id)


# ── Reader API ───────────────────────────────────────────────────────────────

def me(conn, who: Who, request, body):
    r = who.record
    return {"user": who.id, "name": r["name"], "admin": bool(r["admin"]), "onboarded": who.profile is not None,
            "mastodon": r["mastodon_server"] if r["mastodon_token"] else None,
            "position": reader.position(conn, who.id),
            "feed_url": f"{PUBLIC_URL}/f/{r['feed_path']}/feed.json",
            "agent": bool(r["agent_token"]),
            "decider": people.decider(conn, who.id),
            "suggestions": conn.execute("SELECT COUNT(*) FROM suggestions WHERE user = ? AND status IN ('new', 'review')",
                                        (who.id,)).fetchone()[0],
            "problems": problems(conn, who)}


def problems(conn, who: Who) -> list[str]:
    """Sources the curator can't read right now, for the app to say so."""
    insta = who.profile and who.profile.sources["instagram_following"] and store.get(conn, instagram.PROBLEM)
    return [insta] if insta else []


def timeline(conn, who: Who, request, body):
    q = request.query_params
    limit = max(1, min(int(q.get("limit", 40)), 80))
    if q.get("before"):
        return reader.before(conn, who.profile, q["before"], limit)
    return reader.after(conn, who.profile, q.get("after") or None, limit)


def thread(conn, who: Who, request, body):
    try:
        return reader.thread(conn, who.id, request.path_params["status_id"])
    except LookupError as e:
        return JSONResponse({"error": str(e)}, status_code=404)


def position(conn, who: Who, request, body):
    """GET: where you're up to. PUT {position}: move it on (never back);
    PUT {latest: true}: everything read."""
    if request.method == "GET":
        return {"position": reader.position(conn, who.id)}
    if body.get("latest"):
        latest = reader.latest_id(conn, who.id)
        return {"position": reader.set_position(conn, who.id, latest) if latest else reader.position(conn, who.id)}
    return {"position": reader.set_position(conn, who.id, str(body.get("position", "")))}


def vote(conn, who: Who, request, body):
    """{item_id, vote: 1 | -1 | 0}. 0 clears a vote."""
    value = int(body.get("vote", 0))
    if value not in (-1, 0, 1):
        return JSONResponse({"error": "vote must be -1, 0 or 1"}, status_code=422)
    item = reader.resolve(conn, who.profile, body)
    if not item:
        return JSONResponse({"error": "unknown item"}, status_code=404)
    conn.execute("INSERT OR REPLACE INTO user_votes VALUES (?, ?, ?, ?)", (who.id, item, value, now()))
    conn.commit()
    changed(request, who)
    return {"ok": True}


def bookmark(conn, who: Who, request, body):
    """{item_id, on: true | false}. A bookmark is also a strong 👍."""
    item = reader.resolve(conn, who.profile, body)
    if not item:
        return JSONResponse({"error": "unknown item"}, status_code=404)
    if body.get("on", True):
        conn.execute("INSERT OR REPLACE INTO user_bookmarks VALUES (?, ?, ?)", (who.id, item, now()))
    else:
        conn.execute("DELETE FROM user_bookmarks WHERE user = ? AND item_id = ?", (who.id, item))
    conn.commit()
    changed(request, who)
    return {"ok": True}


def bookmarks(conn, who: Who, request, body):
    return reader.bookmarks(conn, who.id)


def block_list(conn, who: Who, request, body):
    return {"authors": judge.blocked_authors(conn, who.id)}


def block(conn, who: Who, request, body):
    """{item_id} (ban that item's author) or {author}: their items stop
    reaching you, now and from here on. `/api/unblock` takes the same."""
    author = str(body.get("author") or "").strip()
    if not author and (item := reader.resolve(conn, who.profile, body)):
        author = (conn.execute("SELECT author FROM items WHERE id = ?", (item,)).fetchone()["author"] or "").strip()
    if not author:
        return JSONResponse({"error": "no author to block"}, status_code=422)
    if request.url.path.endswith("/unblock"):
        conn.execute("DELETE FROM user_blocks WHERE user = ? AND kind = 'author' AND value = ? COLLATE NOCASE", (who.id, author))
        conn.execute("UPDATE judgments SET rule = NULL WHERE user = ? AND rule LIKE 'blocked author%' AND item_id IN "
                     "(SELECT id FROM items WHERE LOWER(TRIM(author)) = ?)", (who.id, author.lower()))
    else:
        conn.execute("INSERT OR IGNORE INTO user_blocks VALUES (?, 'author', ?, ?)", (who.id, author, now()))
    conn.commit()
    # Settle this author's items against the rules that now stand.
    ids = [r["id"] for r in conn.execute("SELECT id FROM items WHERE LOWER(TRIM(author)) = ?", (author.lower(),))]
    judge.apply_reader_rules(conn, who.id, judge.visible(conn, who.profile.sources["keys"], ids), judge.reader_rules(conn, who.profile))
    changed(request, who)
    return {"ok": True, "author": author, "authors": judge.blocked_authors(conn, who.id)}


def search(conn, who: Who, request, body):
    """?q=words&everything=1: matching articles, best (and most recent) first.
    Without `everything`, only what the curator picked for you."""
    from curator.search import search as find

    q = request.query_params
    return {"items": find(conn, who.id, who.profile.sources["keys"], q.get("q", ""), everything=q.get("everything") == "1")}


def event(conn, who: Who, request, body):
    """{item_id, kind}. "open" (following the link) counts for more than a 👍."""
    item = str(body.get("item_id") or "") or (reader.resolve(conn, who.profile, body) or "")
    conn.execute("INSERT INTO events (item_id, kind, time, user) VALUES (?, ?, ?, ?)", (item, str(body.get("kind", ""))[:20], now(), who.id))
    conn.commit()
    if body.get("kind") == "open":
        changed(request, who)
    return {"ok": True}


DIAGNOSTICS_MAX = 128 * 1024
diagnostics_log = logging.getLogger("curator.diagnostics")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def diagnostics(conn, who: Who, request, body):
    """{text}: the reader app's diagnostics (Settings → Send diagnostics), into
    the journal under a short id, a line per entry, for the majordomo to read
    from /srv/logs. The app's log holds ids, paths and timings only."""
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"error": "nothing to send"}, status_code=422)
    size = len(text.encode())
    if size > DIAGNOSTICS_MAX:
        return JSONResponse({"error": "too long"}, status_code=413)
    # Control characters out, so no line can pass for another journal entry.
    lines = [CONTROL.sub(" ", line) for line in text.split("\n")]
    id = os.urandom(3).hex()
    diagnostics_log.info("diagnostics %s: from %s, %d lines, %d bytes", id, who.id, len(lines), size)
    for i, line in enumerate(lines, 1):
        diagnostics_log.info("diagnostics %s %d/%d %s", id, i, len(lines), line)
    return {"id": id, "time": now()}


# ── Profile: how the curator sees you ────────────────────────────────────────

def as_dict(p: Profile) -> dict:
    return {"version": p.version, "created": p.created, "author": p.author, "summary": p.summary,
            "profile_md": p.profile_md, "sources_yaml": p.sources_yaml, "questions_yaml": p.questions_yaml}


def profile(conn, who: Who, request, body):
    """GET: the current profile and the list of versions. PUT {profile_md,
    sources_yaml, questions_yaml, summary?}: save your own edit as a new version."""
    if request.method == "PUT":
        try:
            version = people.add_version(conn, who.id, "user", (body.get("summary") or "Edited by hand")[:200],
                                         str(body["profile_md"]), str(body["sources_yaml"]), str(body["questions_yaml"]))
        except (KeyError, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=422)
        changed(request, who)
        return {"version": version}
    return {"current": as_dict(who.profile), "versions": people.versions(conn, who.id)}


def profile_version(conn, who: Who, request, body):
    p = people.profile(conn, who.id, int(request.path_params["version"]))
    return as_dict(p) if p else JSONResponse({"error": "no such version"}, status_code=404)


def onboarding(conn, who: Who, request, body):
    """The interview's answers → the reader's first profile (Claude writes it)."""
    if who.profile is not None:
        return JSONResponse({"error": "already set up"}, status_code=409)
    from curator.profile_refresh import onboard

    answers = {k: str(v)[:2000] for k, v in body.items() if k in
               ("about", "where", "interests", "dislikes", "news", "sites", "hashtags", "volume")}
    version = onboard(conn, who.id, answers)
    changed(request, who)
    return {"version": version}


def settings(conn, who: Who, request, body):
    """PUT {decider: "jev" | "local"}: which classifier picks your feed."""
    if body.get("decider") in ("jev", "local"):
        people.set_setting(conn, who.id, "decider", body["decider"])
        changed(request, who)
    return {"decider": people.decider(conn, who.id)}


def agent_token(conn, who: Who, request, body):
    """A new token for your Mac agent (replacing any old one). Shown once."""
    return {"token": people.new_agent_token(conn, who.id)}


# ── Suggested sources ────────────────────────────────────────────────────────

def suggestions(conn, who: Who, request, body):
    from curator import scout

    return scout.listing(conn, who.id)


def decide_suggestion(conn, who: Who, request, body):
    """{action: add | try | dismiss (a suggestion) | keep | drop (after a trial)}"""
    from curator import scout

    try:
        result = scout.decide(conn, who.id, int(request.path_params["id"]), str(body.get("action", "")))
    except LookupError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    changed(request, who)
    return result


# ── Connecting Mastodon ──────────────────────────────────────────────────────

def mastodon_start(conn, who: Who, request, body):
    try:
        return {"url": mastodon_connect.authorize_url(conn, who.id, body.get("server", ""))}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)
    except Exception as e:  # the server didn't answer like Mastodon
        return JSONResponse({"error": f"Couldn't reach that server ({e.__class__.__name__})"}, status_code=502)


def mastodon_stop(conn, who: Who, request, body):
    people.set_mastodon(conn, who.id, None, None, None)
    conn.commit()
    changed(request, who)
    return {"ok": True}


async def mastodon_callback(request: Request) -> Response:
    """Where the reader's Mastodon server sends them back after approving."""
    q = request.query_params

    def work():
        conn = store.connect()
        try:
            return mastodon_connect.finish(conn, q.get("code", ""), q.get("state", ""))
        finally:
            conn.close()

    if q.get("error"):
        return RedirectResponse("/?mastodon=declined", status_code=303)
    try:
        user = await run_in_threadpool(work)
    except Exception:
        return RedirectResponse("/?mastodon=failed", status_code=303)
    request.app.state.rescore.add(user)
    return RedirectResponse("/?mastodon=connected", status_code=303)


# ── Admin ────────────────────────────────────────────────────────────────────

def admin_users(conn, who: Who, request, body):
    if not who.record["admin"]:
        return JSONResponse({"error": "admins only"}, status_code=403)
    out = []
    for r in conn.execute("SELECT * FROM users ORDER BY created"):
        p = people.profile(conn, r["id"])
        out.append({
            "user": r["id"], "name": r["name"], "admin": bool(r["admin"]), "created": r["created"],
            "mastodon": r["mastodon_server"] if r["mastodon_token"] else None, "agent": bool(r["agent_token"]),
            "profile_version": p.version if p else None,
            "votes": conn.execute("SELECT COUNT(*) FROM user_votes WHERE user = ? AND vote != 0", (r["id"],)).fetchone()[0],
            "position": reader.position(conn, r["id"]),
        })
    return {"users": out}


# ── Feed, agent, status ──────────────────────────────────────────────────────

async def feed(request: Request) -> Response:
    conn = store.connect()
    try:
        user = people.user_for_feed_path(conn, request.path_params["secret"])
    finally:
        conn.close()
    name = request.path_params["name"]
    path = feed_folder(user) / name if user else None
    if not path or name not in ("feed.json", "feed.xml") or not path.exists():
        return Response(status_code=404)
    kind = "application/feed+json" if name == "feed.json" else "application/rss+xml"
    return FileResponse(path, media_type=kind, headers={"Cache-Control": "no-cache"})


def store_rules(conn, user: str, rules: dict) -> None:
    """The reader's never-collect domains and patterns, as their agent last sent them."""
    if not isinstance(rules, dict):
        return
    conn.execute("DELETE FROM never_collect WHERE user = ?", (user,))
    conn.executemany("INSERT OR IGNORE INTO never_collect VALUES (?, ?, ?)",
                     [(user, "domain", str(d)) for d in rules.get("domains", [])[:5000]]
                     + [(user, "pattern", str(p)) for p in rules.get("patterns", [])[:500]])


async def agent_events(request: Request) -> Response:
    """Batches from a reader's Mac agent, already filtered by their never-collect list."""
    body = await request.json()

    def work():
        conn = store.connect()
        try:
            user = people.user_for_agent_token(conn, bearer(request))
            if not user:
                return None
            events = body.get("events", [])
            conn.executemany(
                "INSERT INTO agent_events (source, time, host, body, user) VALUES (?, ?, ?, ?, ?)",
                [(e.get("source"), e.get("time"), urlsplit(e.get("url", "")).hostname, json.dumps(e), user) for e in events])
            if "rules" in body:
                store_rules(conn, user, body["rules"])
            conn.commit()
            return len(events)
        finally:
            conn.close()

    stored = await run_in_threadpool(work)
    return Response(status_code=401) if stored is None else JSONResponse({"ok": True, "stored": stored})


async def agent_rules(request: Request) -> Response:
    """The reader's agent sends its never-collect rules after `forget`; what
    they now forbid is purged straight away."""
    body = await request.json()

    def work():
        from curator_agent.never_collect import NeverCollect

        conn = store.connect()
        try:
            user = people.user_for_agent_token(conn, bearer(request))
            if not user:
                return None
            store_rules(conn, user, body.get("rules", {}))
            rules = NeverCollect.from_rules(body.get("rules", {}).get("domains", []), body.get("rules", {}).get("patterns", []))
            hosts = [h for (h,) in conn.execute("SELECT DISTINCT host FROM agent_events WHERE user = ? AND host IS NOT NULL", (user,))]
            doomed = [h for h in hosts if rules.blocks_host(h)]
            conn.executemany("DELETE FROM agent_events WHERE user = ? AND host = ?", [(user, h) for h in doomed])
            conn.commit()
            return len(doomed)
        finally:
            conn.close()

    purged = await run_in_threadpool(work)
    return Response(status_code=401) if purged is None else JSONResponse({"ok": True, "purged_hosts": purged})


async def status(request: Request) -> Response:
    conn = store.connect()
    try:
        last = store.get(conn, "last_cycle", {})
        last_social = store.get(conn, "last_social_cycle", {})
        day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        counts = conn.execute("SELECT COUNT(*), SUM(rule IS NOT NULL), SUM(traits IS NOT NULL) FROM items WHERE fetched >= ?",
                              (day_ago,)).fetchone()
        tokens = store.get(conn, f"jev_tokens:{date.today().isoformat()}", 0)
        following = [follow.describe(follow.counts(conn, day)) for day in (date.today(), date.today() - timedelta(days=1))]
        per = []
        for r in conn.execute("SELECT id, name, mastodon_token IS NOT NULL AS masto FROM users ORDER BY created").fetchall():
            v = conn.execute("SELECT SUM(vote > 0), SUM(vote < 0) FROM user_votes WHERE user = ?", (r["id"],)).fetchone()
            j = conn.execute("""SELECT COUNT(*) FROM judgments j JOIN items i ON i.id = j.item_id
                                WHERE j.user = ? AND i.fetched >= ?""", (r["id"], day_ago)).fetchone()[0]
            d = people.decider(conn, r["id"])
            other = "local" if d == "jev" else "jev"
            per.append(f"""<tr><th>{html.escape(r['name'])}</th><td>{j} judged (24 h); votes {v[0] or 0} up, {v[1] or 0} down;
                Mastodon {'connected' if r['masto'] else 'not connected'}; deciding: <b>{d}</b>
                <form method="post" action="/status/decider" style="display:inline"><input type="hidden" name="user" value="{html.escape(r['id'])}">
                <input type="hidden" name="decider" value="{other}"><button>Switch to {other}</button></form></td></tr>""")
        feeds = feed_rows(conn)
    finally:
        conn.close()
    rows = "".join(f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>" for k, v in [
        ("Last cycle", json.dumps(last)), ("Last social cycle", json.dumps(last_social)),
        ("Items (24 h)", counts[0]), ("Dropped for everyone", counts[1] or 0), ("With traits", counts[2] or 0),
        ("Jev input tokens today", f"{tokens:,} (≈ ${tokens * 0.042 / 1e6:.3f})"),
        ("Following wrappers today", following[0]), ("Following wrappers yesterday", following[1]),
    ])
    page = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Curator status</title>
<style>body{{font:15px system-ui;margin:16px;max-width:900px}}th{{text-align:left;padding-right:1em;vertical-align:top}}td{{word-break:break-word}}</style>
<h1>Curator</h1><table>{rows}</table><h2>Readers</h2><table>{''.join(per)}</table>
{social_tables(request.app.state.social)}
<h2>Feeds</h2><table><tr><th>Feed</th><th>Every</th><th>Next</th><th>Last</th><th>Why</th></tr>{feeds}</table>"""
    return HTMLResponse(page)


def span(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 120 else f"{minutes / 60:.3g} h"


def ago(stamp: str | None) -> str:
    if not stamp:
        return "never"
    at = datetime.fromisoformat(stamp)
    seconds = (datetime.now(timezone.utc) - at).total_seconds()
    return f"{at.astimezone():%a %H:%M:%S} ({round(seconds)} s ago)" if seconds < 120 else f"{at.astimezone():%a %H:%M} ({span(seconds)} ago)"


def social_tables(social) -> str:
    """The Mastodon streams and the Bluesky hashtags: up or not, the last
    event or poll, reconnects, the last error."""
    if social is None:
        return "<h2>Streams</h2><p>Not started.</p>"
    view = social.view()
    cell = lambda c: f"<td>{html.escape(str(c))}</td>"
    streams = "".join(
        f"<tr><th>{html.escape(s['source'])}</th>"
        + "".join(cell(c) for c in (("connected" if s["connected"] else "down") + f" since {ago(s['since'])}",
                                     ago(s["last_event"]), ago(s["last_heartbeat"]), s["reconnects"], s["last_error"]))
        + "</tr>" for s in view["streams"])
    tags = "".join(
        f"<tr><th>#{html.escape(t['tag'])}</th>"
        + "".join(cell(c) for c in (ago(t["last_poll"]), ago(t["last_success"]),
                                     f"{span(t['backoff'])} ({t['errors']} failed)" if t["backoff"] else "", t["last_error"]))
        + "</tr>" for t in view["bluesky"])
    return (f"<h2>Mastodon streams</h2><table><tr><th>Stream</th><th>State</th><th>Last event</th><th>Last heartbeat</th>"
            f"<th>Reconnects</th><th>Last error</th></tr>{streams}</table>"
            f"<h2>Bluesky hashtags</h2><p>Polled every {BLUESKY_EVERY} s; {view['queued']} item(s) waiting for the social cycle.</p>"
            f"<table><tr><th>Tag</th><th>Last poll</th><th>Last success</th><th>Backing off</th><th>Last error</th></tr>{tags}</table>")


def feed_rows(conn) -> str:
    """Everyone's feeds, soonest fetch first: how often each is fetched, when
    next, what it last answered, and what set the time. Feeds that look dead
    (404, 410 or not a feed for DEAD_AFTER) come first; moved ones say where."""
    everyone = [p for u in people.readers(conn) if (p := people.profile(conn, u))]
    now = datetime.now(timezone.utc)
    dead = lambda s: bool(s.get("failing_since")) and now - datetime.fromisoformat(s["failing_since"]) > DEAD_AFTER
    feeds = sorted(((f, store.get(conn, f"rss:{f['url']}", {})) for f in shared_sources(everyone)["rss"]),
                   key=lambda fs: (not dead(fs[1]), fs[1].get("next") or "", fs[0]["name"]))
    rows = []
    for f, s in feeds:
        nxt = datetime.fromisoformat(s["next"]) if s.get("next") else None
        when = (f"{nxt.astimezone():%a %H:%M} (in {span(max((nxt - now).total_seconds(), 0))})" if nxt else "next cycle")
        cells = [span(s["interval"]) if s.get("interval") else "", when,
                 s.get("last", "") + (f" ×{s['errors']}" if s.get("errors") else ""), s.get("reason", "new")]
        notes = ([f"dead? {s.get('failing', 'failing')} since {datetime.fromisoformat(s['failing_since']).astimezone():%-d %b}"]
                 if dead(s) else []) + ([f"moved → {s['moved_to']}"] if s.get("moved_to") else [])
        rows.append(f'<tr><th title="{html.escape(f["url"])}">{html.escape(f["name"])}'
                    + "".join(f"<br><small>{html.escape(n)}</small>" for n in notes) + "</th>"
                    + "".join(f"<td>{html.escape(c)}</td>" for c in cells) + "</tr>")
    return "".join(rows)


async def set_decider(request: Request) -> Response:
    form = await request.form()
    if form.get("decider") in ("jev", "local") and form.get("user"):
        conn = store.connect()
        try:
            people.set_setting(conn, form["user"], "decider", form["decider"])
        finally:
            conn.close()
        request.app.state.rescore.add(form["user"])
    return RedirectResponse("/status", status_code=303)


async def healthz(request: Request) -> Response:
    return Response("ok")


async def client_config(request: Request) -> Response:
    """What the reader app needs to sign in (public)."""
    from curator.config import OIDC_CLIENT_ID, OIDC_ISSUER, SIGN_IN_LABEL

    return JSONResponse({"authority": OIDC_ISSUER, "client_id": OIDC_CLIENT_ID, "sign_in": SIGN_IN_LABEL},
                        headers={"Cache-Control": "no-store"})


async def version(request: Request) -> Response:
    return JSONResponse({"version": VERSION or None, "built": os.environ.get("CURATOR_BUILT"), "shell": SHELL.version} if VERSION else {},
                        status_code=200 if VERSION else 404, headers={"Cache-Control": "no-store"})


FEED_SECRET = re.compile(r"^/f/[^/]+")


def logged_path(path: str) -> str:
    """The path as logged: never a feed's secret (the query string is never
    looked at at all)."""
    return FEED_SECRET.sub("/f/…", path)


class Timing:
    """Every response says how long the server took (Server-Timing, which
    the reader's resource timings pick up for its diagnostics log), and each
    request is one line in the journal, so a slow start can be matched up from
    both ends."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        status = 500

        async def timed(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).append("Server-Timing", f"app;dur={(time.perf_counter() - started) * 1000:.1f}")
            await send(message)

        try:
            await self.app(scope, receive, timed)
        finally:
            ms = (time.perf_counter() - started) * 1000
            log.info("%s %s %d %.1fms%s", scope["method"], logged_path(scope["path"]), status, ms, " cached" if status == 304 else "")


app = Starlette(
    middleware=[Middleware(Timing)],
    routes=[
        Route("/api/me", api(me, needs_profile=False)),
        Route("/api/onboarding", api(onboarding, needs_profile=False), methods=["POST"]),
        Route("/api/timeline", api(timeline)),
        Route("/api/thread/{status_id:str}", api(thread)),
        Route("/api/position", api(position), methods=["GET", "PUT"]),
        Route("/api/vote", api(vote), methods=["POST"]),
        Route("/api/bookmark", api(bookmark), methods=["POST"]),
        Route("/api/bookmarks", api(bookmarks)),
        Route("/api/blocks", api(block_list)),
        Route("/api/block", api(block), methods=["POST"]),
        Route("/api/unblock", api(block), methods=["POST"]),
        Route("/api/search", api(search)),
        Route("/api/event", api(event), methods=["POST"]),
        Route("/api/profile", api(profile), methods=["GET", "PUT"]),
        Route("/api/profile/{version:int}", api(profile_version)),
        Route("/api/settings", api(settings), methods=["PUT"]),
        Route("/api/suggestions", api(suggestions)),
        Route("/api/suggestions/{id:int}", api(decide_suggestion), methods=["POST"]),
        Route("/api/agent-token", api(agent_token, needs_profile=False), methods=["POST"]),
        Route("/api/mastodon", api(mastodon_start, needs_profile=False), methods=["POST"]),
        Route("/api/mastodon", api(mastodon_stop, needs_profile=False), methods=["DELETE"]),
        Route(mastodon_connect.CALLBACK, mastodon_callback),
        Route("/api/admin/users", api(admin_users, needs_profile=False)),
        Route("/api/diagnostics", api(diagnostics, needs_profile=False), methods=["POST"]),
        Route("/f/{secret}/{name}", feed),
        Route("/agent/events", agent_events, methods=["POST"]),
        Route("/agent/rules", agent_rules, methods=["POST"]),
        Route("/status", status),
        Route("/status/decider", set_decider, methods=["POST"]),
        Route("/healthz", healthz),
        Route("/version.json", version),
        Route("/config.json", client_config),
        Mount("/media", StaticFiles(directory=instagram.MEDIA, check_dir=False)),
        Mount("/", shell.App(SHELL)),
    ],
)
app.state.rescore = set()  # readers whose feed needs re-scoring and re-publishing
app.state.social = None  # social.Social, once the loop has started it
