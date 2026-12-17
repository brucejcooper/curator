"""The reader API: sign-in required, onboarding first, each reader's own
timeline (merged in id order), position, votes, profile and feed."""

import json
import re
from datetime import datetime, timezone

import httpx
import pytest
from starlette.testclient import TestClient

from conftest import docs
from curator import people, reader, server
from curator.auth import User
from curator.publish import export


def write_feed(db, user, items):
    """Makes `items` the reader's feed, as publishing would."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.executemany("INSERT OR REPLACE INTO items (id, url, canonical, title, summary, source, published, fetched, story_id, via) "
                   "VALUES (:id, :url, :url, :id, '', :source, :now, :now, :story, :via)", [{**a, "now": now} for a in items])
    db.execute("UPDATE feed_history SET feed_lane = NULL WHERE user = ?", (user,))
    db.executemany("INSERT OR REPLACE INTO feed_history (user, story_id, item_id, lane, added, feed_lane, sort_id) "
                   "VALUES (?, ?, ?, 'main', ?, 'main', ?)", [(user, a["story"], a["id"], now, a["sort_id"]) for a in items])
    export(db, user)


def art(item_id, sort_id, source="rss:Sky News Feed", via=None):
    return {"id": item_id, "url": f"https://n/{item_id}", "source": source, "story": f"story-{item_id}", "sort_id": sort_id,
            "via": json.dumps(via) if via else None}


@pytest.fixture
def client(db, alex, monkeypatch):
    users = {"tok-alex": User("alex", "Alex"), "tok-sam": User("sam", "Sam")}
    monkeypatch.setattr(server, "user_from_token", lambda t: users.get(t))
    people.set_mastodon(db, "alex", "m.example", "masto-token", "me")
    write_feed(db, "alex", [art("art-a", "1001"), art("art-b", "1005"), art("art-home", "1003", "mastodon:home:alex"), art("art-new", "2000")])
    return TestClient(server.app)


def auth(who="alex"):
    return {"Authorization": f"Bearer tok-{who}"}


def test_sign_in_required_and_onboarding_first(client):
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me", headers={"Authorization": "Bearer forged"}).status_code == 401
    me = client.get("/api/me", headers=auth()).json()
    assert me["user"] == "alex" and me["onboarded"] and me["mastodon"] == "m.example"
    # Sam has signed in but not done the interview: only `me` answers.
    assert client.get("/api/me", headers=auth("sam")).json()["onboarded"] is False
    assert client.get("/api/timeline", headers=auth("sam")).json() == {"error": "onboarding"}


def test_the_timeline_is_the_curated_feed(client):
    # Alex's Mastodon home timeline is just another source: a post from it is
    # a story in the feed like any other, shown once.
    page = client.get("/api/timeline?after=999&limit=2", headers=auth()).json()
    assert [e["id"] for e in page["items"]] == ["1001", "1003"] and page["end"] is False
    rest = client.get(f"/api/timeline?after={page['cursor']}&limit=2", headers=auth()).json()
    assert [e["id"] for e in rest["items"]] == ["1005", "2000"] and rest["cursor"] == "2000"
    assert client.get("/api/timeline?after=2000", headers=auth()).json() == {"items": [], "cursor": "2000", "end": True}
    older = client.get("/api/timeline?before=1005", headers=auth()).json()
    assert [e["id"] for e in older["items"]] == ["1001", "1003"] and older["end"] is True


def test_position_only_moves_forward_and_is_per_reader(client, db):
    people.ensure_user(db, "sam", "Sam")
    people.add_version(db, "sam", "onboarding", "x", *docs())
    put = lambda body, who="alex": client.put("/api/position", json=body, headers=auth(who)).json()["position"]
    assert put({"position": "1004"}) == "1004"
    assert put({"position": "1002"}) == "1004"  # a device that read less can't move it back
    assert put({"position": "1001"}, "sam") == "1001"
    assert client.get("/api/me", headers=auth()).json()["position"] == "1004"


def test_votes_are_per_reader(client, db):
    people.ensure_user(db, "sam", "Sam")
    people.add_version(db, "sam", "onboarding", "x", *docs())
    write_feed(db, "sam", [art("art-a", "1001")])
    assert client.post("/api/vote", json={"item_id": "art-a", "vote": 1}, headers=auth()).json() == {"ok": True}
    client.post("/api/vote", json={"item_id": "art-a", "vote": -1}, headers=auth("sam"))
    mine = {e["id"]: e.get("vote") for e in client.get("/api/timeline?after=999", headers=auth()).json()["items"]}
    assert mine["1001"] == 1
    assert client.post("/api/vote", json={"item_id": "nope", "vote": 1}, headers=auth()).status_code == 404
    # A post's Mastodon id is no way to name an item (the app sends item ids only).
    assert client.post("/api/vote", json={"status_id": "113456789012345678", "vote": 1}, headers=auth()).status_code == 404


def test_profile_versions_and_hand_edits(client):
    p = client.get("/api/profile", headers=auth()).json()
    assert p["current"]["version"] == 1 and "Profile of Alex" in p["current"]["profile_md"]
    edited = {**p["current"], "profile_md": p["current"]["profile_md"] + "\n- Also: birds\n", "summary": "Added birds"}
    assert client.put("/api/profile", json=edited, headers=auth()).json() == {"version": 2}
    versions = client.get("/api/profile", headers=auth()).json()["versions"]
    assert [(v["version"], v["author"], v["summary"]) for v in versions] == [(2, "user", "Added birds"), (1, "import", "sample")]
    assert "birds" not in client.get("/api/profile/1", headers=auth()).json()["profile_md"]
    broken = {**edited, "questions_yaml": "relevant: [unclosed"}
    assert client.put("/api/profile", json=broken, headers=auth()).status_code == 422


def test_each_reader_has_their_own_feed_address(client, db):
    alex = people.user(db, "alex")
    assert client.get(f"/f/{alex['feed_path']}/feed.json").json()["items"][0]["id"] == "art-a"
    assert client.get("/f/guess/feed.json").status_code == 404


def test_agent_tokens_are_per_reader_and_rules_purge(client, db):
    token = client.post("/api/agent-token", headers=auth()).json()["token"]
    events = [{"source": "firefox", "time": "2026-10-02T00:00:00+00:00", "url": u, "title": "t"} for u in ("https://a.example/1", "https://bank.example/x")]
    assert client.post("/agent/events", json={"events": events}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/agent/events", json={"events": events, "rules": {"domains": [], "patterns": []}},
                       headers={"Authorization": f"Bearer {token}"}).json()["stored"] == 2
    assert db.execute("SELECT COUNT(*) FROM agent_events WHERE user = 'alex'").fetchone()[0] == 2
    purged = client.post("/agent/rules", json={"rules": {"domains": ["bank.example"], "patterns": []}},
                         headers={"Authorization": f"Bearer {token}"}).json()
    assert purged["purged_hosts"] == 1
    assert [r[0] for r in db.execute("SELECT host FROM agent_events")] == ["a.example"]


def test_admin_view_is_for_admins(client, db):
    assert client.get("/api/admin/users", headers=auth()).status_code == 403
    db.execute("UPDATE users SET admin = 1 WHERE id = 'alex'")
    db.commit()
    assert [u["user"] for u in client.get("/api/admin/users", headers=auth()).json()["users"]] == ["alex"]


def test_mastodon_connection_state_is_signed_and_expires(monkeypatch):
    from curator import mastodon_connect

    state = mastodon_connect.sign_state("alex", "m.example")
    assert mastodon_connect.check_state(state) == ("alex", "m.example")
    with pytest.raises(ValueError):
        mastodon_connect.check_state(state[:-1] + ("0" if state[-1] != "0" else "1"))
    monkeypatch.setattr(mastodon_connect, "STATE_TTL", -1)
    with pytest.raises(ValueError):
        mastodon_connect.check_state(mastodon_connect.sign_state("alex", "m.example"))
    assert mastodon_connect.normalise("@alex@Mastodon.Social") == "mastodon.social"
    assert mastodon_connect.normalise("https://m.example/home") == "m.example"


def test_the_app_is_served(client):
    page = client.get("/")
    assert page.status_code == 200 and "Sign in" in page.text
    assert client.get("/js/app.js").status_code == 200
    assert client.get("/status").status_code == 200  # Caddy puts this behind authentik


def test_the_app_shell_is_always_revalidated(client):
    js = client.get("/js/app.js")
    assert js.headers["cache-control"] == "no-cache"
    again = client.get("/js/app.js", headers={"If-None-Match": js.headers["etag"]})
    assert again.status_code == 304


def test_every_response_is_timed_and_logged_without_secrets(client, db, alex, caplog):
    caplog.set_level("INFO", logger="curator.http")
    secret = db.execute("SELECT feed_path FROM users WHERE id = 'alex'").fetchone()[0]
    assert client.get("/healthz").headers["server-timing"].startswith("app;dur=")
    assert "server-timing" in client.get("/api/me", headers=auth()).headers
    assert "server-timing" in client.get("/api/me").headers  # a 401 too
    client.get(f"/f/{secret}/feed.json?token=hush")
    client.get("/?code=the-code&state=s")
    etag = client.get("/styles.css").headers["etag"]
    client.get("/styles.css", headers={"If-None-Match": etag})
    lines = [r.getMessage() for r in caplog.records if r.name == "curator.http"]
    assert any(re.fullmatch(r"GET /api/me 200 \d+\.\dms", line) for line in lines), lines
    assert any(line.startswith("GET /api/me 401 ") for line in lines)
    assert any(line.startswith("GET /f/…/feed.json 200 ") for line in lines)
    assert any(line.startswith("GET / 200 ") for line in lines)
    assert any(line.startswith("GET /styles.css 304 ") and line.endswith(" cached") for line in lines)
    text = "\n".join(lines)
    assert secret not in text and "hush" not in text and "the-code" not in text and "?" not in text


def test_status_shows_each_feed_s_schedule(client, db):
    from curator import store

    store.put(db, "rss:https://sky.example/rss", {"interval": 14400, "next": "2026-11-08T10:00:00+00:00",
                                                  "last": "304", "reason": "adaptive", "errors": 0})
    db.commit()
    page = client.get("/status").text
    feeds = page.split("<h2>Feeds</h2>")[1]
    assert "Sky News Feed" in feeds and "<td>4 h</td>" in feeds and "<td>304</td><td>adaptive</td>" in feeds


def test_diagnostics_go_to_the_journal_a_line_each(client, caplog):
    # Settings → Send diagnostics: the app's log, into the journal under a short
    # id, for the majordomo to read; any reader, onboarded or not.
    caplog.set_level("INFO", logger="curator.diagnostics")
    send = lambda text, who="alex": client.post("/api/diagnostics", json={"text": text}, headers=auth(who) if who else {})
    assert send("x", None).status_code == 401
    assert send("x" * (128 * 1024 + 1)).status_code == 413
    assert send("  ").status_code == 422
    text = "Reader diagnostics\n12:00:00.000 api path=/api/me\nforged\rline\x1b[2J"
    res = send(text)
    assert res.status_code == 200
    id = res.json()["id"]
    assert re.fullmatch(r"[0-9a-f]{6}", id) and res.json()["time"]
    lines = [r.getMessage() for r in caplog.records if r.name == "curator.diagnostics"]
    assert lines == [f"diagnostics {id}: from alex, 3 lines, {len(text)} bytes",
                     f"diagnostics {id} 1/3 Reader diagnostics",
                     f"diagnostics {id} 2/3 12:00:00.000 api path=/api/me",
                     f"diagnostics {id} 3/3 forged line [2J"]
    assert send("before onboarding", "sam").status_code == 200


def test_wrappers_reach_the_app_and_the_cost_shows_on_status(client, db):
    from curator import follow, store

    via = [{"url": "https://bsky.app/profile/fan.example/post/3x", "name": "A Fan", "kind": "bluesky", "author": "@fan.example"},
           {"url": "https://hackaday.com/a", "name": "Hackaday", "kind": "article", "author": ""}]
    write_feed(db, "alex", [art("art-a", "1001"), art("art-toot", "3000", "bluesky:#plotters", via)])
    items = client.get("/api/timeline?after=999", headers=auth()).json()["items"]
    assert [e["via"] for e in items] == [[], via]
    store.put(db, follow.day_key(), {"considered": 10, "followed": 2, "hops": 3, "heuristic": 6, "jev": 2, "haiku": 1, "haiku_tokens": 900,
                                     "linked": 4, "kept_apart": 3, "original_leads": 1})
    db.commit()
    page = client.get("/status").text
    assert "2 of 10 new items followed, 3 hops down" in page and "1 Haiku (900 tokens; cap 300" in page and "0.30 model calls per new item" in page
    assert "4 put in a story by a link, 3 close ones Jev kept apart, 1 leads kept or given to an original" in page


def test_blocking_an_author_drops_their_items_and_can_be_undone(client, db):
    db.execute("UPDATE items SET author = 'Quinn Chum' WHERE id = 'art-a'")
    db.execute("UPDATE items SET author = 'Someone Else' WHERE id = 'art-b'")
    db.execute("INSERT OR IGNORE INTO sightings VALUES ('art-a', 'rss:Sky News Feed', 'https://n/art-a', '2026-01-01')")
    db.commit()
    assert client.post("/api/block", headers=auth(), json={"item_id": "nope"}).status_code == 422
    cards = {c["item"]: c for c in client.get("/api/timeline?after=0&limit=10", headers=auth()).json()["items"]}
    assert cards["art-a"]["writer"] == "Quinn Chum" and cards["art-b"]["writer"] == "Someone Else"
    assert cards["art-new"]["writer"] == "" and cards["art-new"]["author"]  # no author: no 🚫, though the card names the source
    r = client.post("/api/block", headers=auth(), json={"item_id": "art-a"}).json()
    assert r["author"] == "Quinn Chum" and r["authors"] == ["Quinn Chum"]
    assert client.get("/api/blocks", headers=auth()).json() == {"authors": ["Quinn Chum"]}
    rule = lambda i: (db.execute("SELECT rule FROM judgments WHERE user = 'alex' AND item_id = ?", (i,)).fetchone() or [None])[0]
    assert rule("art-a") == "blocked author Quinn Chum" and rule("art-b") is None
    client.post("/api/unblock", headers=auth(), json={"author": "quinn chum"})
    assert client.get("/api/blocks", headers=auth()).json() == {"authors": []} and rule("art-a") is None
