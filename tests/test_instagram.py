"""Instagram: every post from everyone the account follows, read from its home
timeline and each followed profile like a person would (waking hours, at
random, a page, one profile at a time, a daily ceiling); trouble shows in the
app."""

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import random
from collections import Counter

import pytest
from instagrapi import Client
from instagrapi.exceptions import BadPassword, ChallengeRequired, LoginRequired, PleaseWaitFewMinutes, PrivateAccount

from curator import instagram, people, store
from curator.judge import apply_shared_rules
from curator.stories import ingest

from conftest import FIXTURES

PAGE = json.loads((FIXTURES / "instagram-timeline.json").read_text())  # a feed/timeline/ response, trimmed
WRAPPED = json.loads((FIXTURES / "instagram-timeline-wrapped.json").read_text())  # posts inside other entries
FOLLOWED = {"1111": "jeweller", "2222": "potter"}
NOW = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)  # 10:00 in Perth


def perth(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone(timedelta(hours=8))).astimezone(timezone.utc)


def post(code, hours_ago, caption="A new ring, cast in recycled silver and set with a sapphire"):
    """A timeline entry: the fixture's first post, by the jeweller, as another post."""
    media = copy.deepcopy(PAGE["feed_items"][0]["media_or_ad"])
    taken = int((NOW - timedelta(hours=hours_ago)).timestamp())
    media.update(code=code, pk=code, id=f"{code}_1111", taken_at=taken, caption={"text": caption})
    return {"media_or_ad": media}


def pages(*entries):
    """Timeline pages, each pointing to the next."""
    return [{"feed_items": list(e), "more_available": n + 1 < len(entries), "next_max_id": str(n + 1) if n + 1 < len(entries) else None}
            for n, e in enumerate(entries)]


class Fake:
    """Instagram as instagrapi's client sees it: timeline pages, who the
    account follows, each profile's posts (or why it can't be read), and
    every request made, and when."""

    def __init__(self, clock=None):
        self.pages, self.following, self.fail, self.requests, self.seen, self.reasons = [PAGE], dict(FOLLOWED), None, [], [], []
        self.private_requests_count, self.user_id, self.rank_token = 0, 99, "rank"
        self.profiles, self.clock, self.times = {}, clock, []

    def private_request(self, endpoint, **kwargs):
        self.private_requests_count += 1
        self.requests.append(endpoint)
        self.times.append(self.clock.at if self.clock else None)
        if self.fail:
            raise self.fail
        if endpoint.startswith("feed/user/"):
            posts = self.profiles.get(endpoint.split("/")[2], [])
            if isinstance(posts, Exception):
                raise posts
            return {"items": [p["media_or_ad"] for p in posts], "more_available": True, "next_max_id": "x"}

    def get_timeline_feed(self, reason, max_id=None, seen_posts=None):
        self.private_request("feed/timeline/")
        self.seen.append(seen_posts)
        self.reasons.append(reason)
        return self.pages[int(max_id or 0)]

    def user_following_v1(self, user_id):
        self.private_request(f"friendships/{user_id}/following/")
        return [SimpleNamespace(pk=pk, username=h) for pk, h in self.following.items()]

    def dump_settings(self, path):
        pass


@pytest.fixture
def clock(monkeypatch):
    """Perth, at a frozen time (`clock.at`), the process long since started."""
    monkeypatch.setenv("TZ", "Australia/Perth")
    monkeypatch.setenv("INSTAGRAM_USER", "throwaway")
    monkeypatch.setattr(instagram, "started", True)
    at = SimpleNamespace(at=NOW)
    monkeypatch.setattr(instagram, "now", lambda: at.at)
    return at


@pytest.fixture
def insta(db, clock, tmp_path, monkeypatch):
    """A fake Instagram, its client a fresh one on each read, as the real one."""
    monkeypatch.setattr(instagram, "PICTURES", tmp_path / "media" / "instagram")
    monkeypatch.setattr(instagram, "SESSION", tmp_path / "session")
    monkeypatch.setattr(instagram, "save", lambda http, url, name, max_age=None: f"https://curator.example/media/instagram/{name}.jpg")
    fake = Fake(clock)

    def client(conn):
        fake.__dict__.pop("private_request", None)
        fake.private_requests_count = 0
        instagram.ration(conn, fake)
        return fake
    monkeypatch.setattr(instagram, "client", client)
    return fake


def read(db, clock):
    """A read, whenever the next one is due."""
    clock.at = max(clock.at, datetime.fromisoformat(store.get(db, instagram.NEXT_READ, "") or clock.at.isoformat()))
    return instagram.collect(db)


def codes(found):
    return [it["url"].split("/")[-2] for it in found]


# ── What it takes from the timeline ─────────────────────────────────────────

def test_posts_by_followed_accounts_become_items_and_ads_and_suggestions_dont(db, insta):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    found = instagram.collect(db)
    assert codes(found) == ["POST1", "ALBUM1"]  # not the ad, the suggested post, nor anything past "all caught up"
    ring, bowls = found
    assert ring["source"] == "instagram:following" and ring["author"] == "@jeweller" and ring["always_show"] == 1
    assert ring["poster"] == {"name": "A Jeweller", "avatar": "https://curator.example/media/instagram/@jeweller.jpg"}
    assert ring["image"].endswith("/POST1.jpg") and ring["images"] is None
    assert bowls["author"] == "@potter" and bowls["title"].startswith("Kiln day")
    assert [u.rsplit("/", 1)[-1] for u in bowls["images"]] == ["ALBUM1.jpg", "ALBUM1-2.jpg", "ALBUM1-3.jpg"]  # a video as its still
    assert insta.requests == ["feed/timeline/"]  # caught up on the first page; the following list isn't due


def test_someone_it_no_longer_follows_isnt_taken(db, insta):
    store.put(db, instagram.FOLLOWING, {"users": {"2222": "potter"}, "next": "9999"})
    assert codes(instagram.collect(db)) == ["ALBUM1"]


def test_before_the_following_list_the_posts_own_follow_marker_decides_then_the_list_is_fetched_daily(db, insta, clock):
    assert codes(instagram.collect(db)) == ["POST1", "ALBUM1"]
    assert insta.requests == ["feed/timeline/", "friendships/99/following/"]
    assert store.get(db, instagram.FOLLOWING)["users"] == FOLLOWED
    for _ in range(5):  # the rest of the day: the timeline only
        read(db, clock)
    assert insta.requests.count("friendships/99/following/") == 1


def test_posts_inside_other_entries_are_found_and_a_nested_end_stops_the_read(db, insta, caplog):
    """Reels, suggested-post carousels: a followed post in one is taken, a
    stranger's beside it isn't; "all caught up" under another key ends it."""
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = [WRAPPED, PAGE]
    caplog.set_level("INFO", logger="curator.instagram")
    found = instagram.collect(db)
    assert codes(found) == ["REEL1", "POST2"] and insta.requests == ["feed/timeline/"]
    assert found[0]["author"] == "@jeweller" and found[1]["author"] == "@potter"
    assert ("instagram page 1: more, next, clips_netego/clips_netego×1 explore_story/suggested_posts×1 "
            "feed_end/end_of_feed_demarcator×1 stories_netego×1") in caplog.text
    assert "instagram page keys: client_feed_changelist_applied more_available next_max_id num_results pagination_info status" in caplog.text
    assert "instagram timeline: 1 pages, 3 posts shown, 2 followed, 2 new, all caught up" in caplog.text
    assert store.get(db, instagram.SEEN) == ["3101_1111", "3102_4444", "3103_2222"]  # the stranger's was shown too


def test_scrolling_on_is_pagination_and_costs_no_more_requests(db, insta, monkeypatch):
    monkeypatch.setattr(instagram, "PAGES", 4)
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages([post("a", 1)], [post("b", 2)], [post("c", 3)])
    instagram.collect(db)
    assert insta.reasons == ["pull_to_refresh", "pagination", "pagination"] and len(insta.requests) == 3


def test_paging_goes_past_posts_already_taken_to_all_caught_up(db, insta, clock, monkeypatch):
    """Ranked: what it took last time can head the timeline, the new posts below."""
    monkeypatch.setattr(instagram, "PAGES", 4)
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages([post("old", 30)])
    ingest(db, instagram.collect(db))
    marker = next(e for e in PAGE["feed_items"] if "end_of_feed_demarcator" in e)
    insta.pages = pages([post("old", 30)], [post("a", 1)], [post("b", 2), marker, post("suggested", 3)], [post("c", 4)])
    assert codes(read(db, clock)) == ["a", "b"] and len(insta.requests) == 4  # 1, then 3: the marker ends it


def test_each_page_tells_instagram_the_posts_already_shown(db, insta, clock, monkeypatch):
    monkeypatch.setattr(instagram, "PAGES", 4)
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages([post("a", 1)], [post("b", 2)])
    instagram.collect(db)
    assert insta.seen == [None, ["a_1111"]]  # nothing shown yet, then the first page's
    insta.pages = pages([post("c", 1)])
    read(db, clock)
    assert insta.seen[-1] == ["a_1111", "b_1111"]  # remembered between reads
    assert store.get(db, instagram.SEEN) == ["a_1111", "b_1111", "c_1111"]


def test_a_read_is_one_page(db, insta):
    """The next pages only repeat the first (8–9 Dec 2026)."""
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages(*[[post(f"p{n}", n)] for n in range(6)])
    assert codes(instagram.collect(db)) == ["p0"] and insta.requests == ["feed/timeline/"]


def test_a_post_older_than_a_fortnight_isnt_taken(db, insta):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages([post("new", 1), post("old", 24 * 20)])
    assert codes(instagram.collect(db)) == ["new"]


def test_a_post_served_again_isnt_taken_twice_even_if_older_than_the_newest(db, insta, clock):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages([post("newest", 1)])
    ingest(db, instagram.collect(db))
    insta.pages = pages([post("newest", 1), post("late", 5)])  # ranked: an older post shows up later
    assert codes(read(db, clock)) == ["late"]


# ── Pacing ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("hour, minute, day", [(23, 30, 7), (3, 0, 6), (6, 50, 6)])
def test_nothing_is_read_at_night_and_the_next_read_is_early_morning(db, insta, clock, hour, minute, day):
    clock.at = perth(6, hour, minute)
    assert instagram.collect(db) == [] and insta.requests == []
    at = datetime.fromisoformat(store.get(db, instagram.NEXT_READ))
    assert perth(day, 7) <= at <= perth(day, 7, 45)


def test_the_next_read_is_60_to_120_minutes_later_and_pushed_to_morning_at_night(db, insta, clock):
    for start in (perth(6, 10), perth(6, 22, 30)):
        for _ in range(20):
            store.put(db, instagram.NEXT_READ, "")
            clock.at = start
            instagram.collect(db)
            at = datetime.fromisoformat(store.get(db, instagram.NEXT_READ))
            if start.astimezone(timezone(timedelta(hours=8))).hour == 10:
                assert start + timedelta(minutes=60) <= at <= start + timedelta(minutes=120)
            else:
                assert perth(7, 7) <= at <= perth(7, 7, 45)


def test_after_a_start_up_the_first_read_waits_5_to_30_minutes(db, insta, clock, monkeypatch):
    monkeypatch.setattr(instagram, "started", False)
    assert instagram.collect(db) == [] and insta.requests == []
    at = datetime.fromisoformat(store.get(db, instagram.NEXT_READ))
    assert NOW + timedelta(minutes=5) <= at <= NOW + timedelta(minutes=30)


def test_the_61st_request_of_a_day_isnt_made(db, insta, clock, monkeypatch):
    monkeypatch.setattr(instagram, "PAGES", 4)
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    store.put(db, instagram.REQUESTS, {"day": "2026-12-06", "n": 59})
    insta.pages = pages([post("a", 1)], [post("b", 2)])
    found = instagram.collect(db)
    assert codes(found) == ["a"]  # what it read before the ceiling still counts
    ingest(db, found)
    assert insta.requests == ["feed/timeline/"] and instagram.spent(db) == 60
    assert "60 Instagram requests are used up" in store.get(db, instagram.PROBLEM)
    store.put(db, instagram.NEXT_READ, "")
    assert instagram.collect(db) == [] and len(insta.requests) == 1
    clock.at = perth(7, 7, 50)  # a new day
    insta.pages = pages([post("c", 0)])
    assert codes(read(db, clock)) == ["c"] and store.get(db, instagram.PROBLEM) is None


# ── Each followed profile, once a day ────────────────────────────────────────

MANY = {str(1000 + n): f"follow{n}" for n in range(19)}  # digitalbrewery's 19


def every_tick(db, clock, until, step=timedelta(minutes=15)):
    """collect, as the pipeline calls it: every 15 minutes."""
    while clock.at < until:
        ingest(db, instagram.collect(db))
        clock.at += step


@pytest.mark.parametrize("seed", range(20))
def test_19_follows_are_each_read_about_daily_within_40_requests_a_day_and_none_at_night(db, insta, clock, seed):
    """From a deploy at midnight, a few days of collect every 15 minutes."""
    random.seed(seed)
    insta.following = dict(MANY)
    clock.at = perth(6, 0)
    every_tick(db, clock, perth(10, 0))
    times = [instagram.local(t) for t in insta.times]
    assert max(Counter(t.day for t in times).values()) <= 40
    assert all(7 <= t.hour < 23 for t in times)  # nothing at night
    reads = [(t, r) for t, r in zip(times, insta.requests) if r.startswith("feed/user/")]
    assert {r for t, r in reads if t < perth(7, 9)} == {f"feed/user/{pk}/" for pk in MANY}  # all by the next morning
    last = {}
    for t, r in reads:  # each about daily: one pushed to a morning waits longest
        assert t - last.get(r, t) < timedelta(days=2)
        last[r] = t
    assert min(b - a for (a, _), (b, _) in zip(reads, reads[1:])) >= instagram.PROFILE_GAP
    timeline = {t for t, r in zip(times, insta.requests) if r == "feed/timeline/"}
    assert not timeline & {t for t, _ in reads}  # never a profile in the same tick as the timeline


def test_a_profiles_new_posts_become_items_and_one_the_timeline_took_isnt_taken_twice(db, insta, clock, caplog):
    caplog.set_level("INFO", logger="curator.instagram")
    store.put(db, instagram.FOLLOWING, {"users": {"1111": "jeweller"}, "next": "9999"})
    insta.pages = pages([post("seen", 2)])
    ingest(db, instagram.collect(db))  # the timeline took "seen"
    insta.profiles["1111"] = [post("seen", 2), post("fresh", 5), post("ancient", 24 * 30)]
    store.put(db, instagram.PROFILES, {"1111": instagram.iso(clock.at)})
    clock.at += timedelta(minutes=15)
    found = instagram.collect(db)
    assert codes(found) == ["fresh"] and found[0]["source"] == "instagram:following" and found[0]["author"] == "@jeweller"
    assert insta.requests[-1] == "feed/user/1111/" and len(insta.requests) == 2
    assert "instagram profile @jeweller: 3 posts, 1 new" in caplog.text
    at = datetime.fromisoformat(store.get(db, instagram.PROFILES)["1111"])
    assert perth(7, 7) <= at <= perth(7, 22)  # tomorrow, while awake


def test_a_new_follow_is_due_later_today_and_a_dropped_one_is_forgotten(db, insta, clock):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    store.put(db, instagram.NEXT_READ, "9999")
    store.put(db, instagram.PROFILES, {"1111": "9999", "3333": "9999"})
    instagram.collect(db)
    times = store.get(db, instagram.PROFILES)
    assert set(times) == {"1111", "2222"} and times["1111"] == "9999"
    assert NOW <= datetime.fromisoformat(times["2222"]) <= perth(6, 22)
    clock.at = perth(6, 22, 30)  # too late today: tomorrow
    store.put(db, instagram.PROFILES, {})
    instagram.profile_due(db)
    assert perth(7, 7) <= datetime.fromisoformat(store.get(db, instagram.PROFILES)["2222"]) <= perth(7, 22)


def test_a_profile_it_may_not_read_is_noted_once_and_tried_again_in_a_week(db, insta, clock, caplog):
    caplog.set_level("INFO", logger="curator.instagram")
    store.put(db, instagram.FOLLOWING, {"users": {"1111": "jeweller"}, "next": "9999"})
    store.put(db, instagram.NEXT_READ, "9999")
    store.put(db, instagram.PROFILES, {"1111": instagram.iso(NOW)})
    insta.profiles["1111"] = PrivateAccount("Not authorized to view user")
    assert instagram.collect(db) == []
    assert insta.requests == ["feed/user/1111/"] and caplog.text.count("@jeweller: no access") == 1
    assert store.get(db, instagram.PROBLEM) is None and not store.get(db, "instagram_paused_until")
    assert set(store.get(db, instagram.NO_ACCESS)) == {"1111"}
    every_tick(db, clock, NOW + timedelta(days=7) - timedelta(minutes=1))
    assert insta.requests == ["feed/user/1111/"]
    every_tick(db, clock, NOW + timedelta(days=7, hours=1))
    assert insta.requests == ["feed/user/1111/"] * 2 and caplog.text.count("@jeweller: no access") == 1
    insta.profiles["1111"] = []  # let in at last
    store.put(db, instagram.PROFILES, {"1111": instagram.iso(clock.at)})
    instagram.collect(db)
    assert store.get(db, instagram.NO_ACCESS) == {}


def test_profiles_wait_for_the_gap_and_the_ceiling_stops_them_too(db, insta, clock):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    store.put(db, instagram.NEXT_READ, "9999")
    store.put(db, instagram.PROFILES, {"1111": instagram.iso(NOW), "2222": instagram.iso(NOW)})
    instagram.collect(db)
    clock.at += timedelta(minutes=15)
    instagram.collect(db)
    assert insta.requests == ["feed/user/1111/"]  # the next only PROFILE_GAP later
    store.put(db, instagram.REQUESTS, {"day": "2026-12-06", "n": 60})
    clock.at += timedelta(minutes=15)
    assert instagram.collect(db) == [] and insta.requests == ["feed/user/1111/"]
    assert "60 Instagram requests are used up" in store.get(db, instagram.PROBLEM)


def test_a_refusal_on_a_profile_pauses_everything(db, insta, clock):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    store.put(db, instagram.NEXT_READ, "9999")
    store.put(db, instagram.PROFILES, {"1111": instagram.iso(NOW)})
    insta.profiles["1111"] = PleaseWaitFewMinutes("Please wait a few minutes before you try again.")
    instagram.collect(db)
    assert "trying again in 1 h" in store.get(db, instagram.PROBLEM) and store.get(db, "instagram_paused_until")
    assert store.get(db, instagram.PROFILES)["1111"] == instagram.iso(NOW)  # still due once it may read again


# ── The session, and trouble ─────────────────────────────────────────────────

@pytest.fixture
def session(db, clock, tmp_path, monkeypatch):
    """The real client, with a saved login, and Instagram's side faked: what
    was called, in order."""
    monkeypatch.setenv("INSTAGRAM_PASSWORD", "sekrit")
    monkeypatch.setattr(instagram, "SESSION", tmp_path / "session")
    monkeypatch.setattr(instagram, "save", lambda http, url, name, max_age=None: None)
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    settings = Client().get_settings()
    settings["authorization_data"] = {"ds_user_id": "99", "sessionid": "99%3Aabc"}
    instagram.SESSION.write_text(json.dumps(settings))
    calls, timeline = [], [PAGE]

    def feed(self, reason, max_id=None, seen_posts=None):
        calls.append("timeline")
        answer = timeline.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(Client, "get_timeline_feed", feed)
    monkeypatch.setattr(Client, "login", lambda self, user, password, relogin=False: calls.append(f"login relogin={relogin}") or True)
    monkeypatch.setattr(Client, "account_info", lambda self: calls.append("account_info"))
    return SimpleNamespace(calls=calls, timeline=timeline)


def test_a_saved_login_is_used_as_it_is(db, session):
    assert codes(instagram.collect(db)) == ["POST1", "ALBUM1"]
    assert session.calls == ["timeline"]  # no login, no "who am I?"


def test_a_challenge_is_not_answered_by_the_library(db, session):
    assert instagram.client(db).with_challenge_flow is False


def test_being_logged_out_logs_in_once_and_reads_on(db, session):
    session.timeline[:] = [LoginRequired("login_required"), PAGE]
    assert codes(instagram.collect(db)) == ["POST1", "ALBUM1"]
    assert session.calls == ["timeline", "login relogin=True", "timeline"]
    assert store.get(db, instagram.PROBLEM) is None


def test_logged_out_again_straight_after_logging_in_waits_hours_not_a_cycle(db, session, clock):
    session.timeline[:] = [LoginRequired("login_required"), LoginRequired("login_required"), PAGE]
    assert instagram.collect(db) == []
    assert session.calls.count("login relogin=True") == 1 and "logged us out (trying again in 6 h)" in store.get(db, instagram.PROBLEM)
    for minutes in (15, 30, 45, 5 * 60):  # the next cycles: no login, no request
        clock.at = NOW + timedelta(minutes=minutes)
        assert instagram.collect(db) == []
    assert session.calls == ["timeline", "login relogin=True", "timeline"]
    clock.at = NOW + timedelta(hours=6, minutes=1)
    assert codes(read(db, clock)) == ["POST1", "ALBUM1"] and store.get(db, instagram.PROBLEM) is None


def test_a_challenge_at_login_raised_as_a_runtime_error_pauses_instagram_for_a_day(db, session, monkeypatch):
    def login(self, user, password, relogin=False):
        raise RuntimeError("challenge_required: Instagram wants to verify the account")
    monkeypatch.setattr(Client, "login", login)
    session.timeline[:] = [LoginRequired("login_required")]
    assert instagram.collect(db) == []
    assert store.get(db, "instagram_paused_until") == instagram.iso(NOW + timedelta(hours=24))
    assert "asked throwaway to verify" in store.get(db, instagram.PROBLEM)


def test_a_challenge_pauses_instagram_for_a_day(db, session, clock):
    session.timeline[:] = [ChallengeRequired(message="challenge_required")]
    assert instagram.collect(db) == []
    assert store.get(db, "instagram_paused_until") == instagram.iso(NOW + timedelta(hours=24))
    assert "Instagram asked throwaway to verify; paused until Mon 10:00" in store.get(db, instagram.PROBLEM)
    clock.at = NOW + timedelta(hours=23)
    store.put(db, instagram.NEXT_READ, "")
    assert instagram.collect(db) == [] and session.calls == ["timeline"]


def test_a_refusal_pauses_instagram_for_an_hour_then_two(db, insta, clock):
    insta.fail = PleaseWaitFewMinutes("Please wait a few minutes before you try again.")
    assert instagram.collect(db) == [] and instagram.collect(db) == []
    assert len(insta.requests) == 1 and "trying again in 1 h" in store.get(db, instagram.PROBLEM)
    store.put(db, "instagram_paused_until", "")
    instagram.collect(db)
    assert "trying again in 2 h" in store.get(db, instagram.PROBLEM)  # doubling while it keeps refusing


def test_a_failed_login_waits_hours_before_trying_again(db, clock, tmp_path, monkeypatch):
    monkeypatch.setenv("INSTAGRAM_PASSWORD", "wrong")
    monkeypatch.setattr(instagram, "SESSION", tmp_path / "session")
    tries = []

    def login(self, user, password, relogin=False):
        tries.append(user)
        raise BadPassword("Wrong password.")
    monkeypatch.setattr(Client, "login", login)
    assert instagram.collect(db) == [] and instagram.collect(db) == []
    assert tries == ["throwaway"]
    assert "Couldn't log in to Instagram as throwaway" in store.get(db, instagram.PROBLEM)


# ── Sources, and what was collected before ───────────────────────────────────

@pytest.mark.parametrize("instagram_yaml", ["    following: true\n", "    people: ['@jeweller', architects]\n"])
def test_following_or_the_old_list_of_people_reads_everyone_followed(alex, instagram_yaml):
    src = people.parse_sources(f"fixed:\n  instagram:\n{instagram_yaml}", "alex")
    assert src["instagram_following"] and "instagram:following" in src["keys"] & src["always"]
    assert not any(k.startswith("instagram:@") for k in src["keys"])


def test_no_instagram_section_reads_none(alex):
    src = people.parse_sources("fixed:\n  rss: []\n", "alex")
    assert not src["instagram_following"] and "instagram:following" not in src["keys"] | src["always"]


def test_posts_seen_under_a_person_are_seen_under_following_too(db):
    db.execute("INSERT INTO sightings VALUES ('i1', 'instagram:@jeweller', 'https://www.instagram.com/p/x/', '2026-12-01')")
    store.migrate(db)
    store.migrate(db)
    rows = db.execute("SELECT source FROM sightings WHERE item_id = 'i1' ORDER BY source").fetchall()
    assert [r[0] for r in rows] == ["instagram:@jeweller", "instagram:following"]


# ── Pictures ─────────────────────────────────────────────────────────────────

def test_an_album_keeps_every_picture_and_a_video_its_still(db, insta):
    assert instagram.pictures(SimpleNamespace(thumbnail_url="https://cdn.example/v.jpg", resources=[])) == ["https://cdn.example/v.jpg"]
    found = instagram.collect(db)
    ingest(db, found)
    bowls = next(it for it in found if it["images"])
    row = db.execute("SELECT images FROM items WHERE url = ?", (bowls["url"],)).fetchone()[0]
    assert store.json_or_none(row) == bowls["images"]


def test_captions_full_of_hashtags_still_show(db, insta):
    store.put(db, instagram.FOLLOWING, {"users": FOLLOWED, "next": "9999"})
    insta.pages = pages([post("a", 1, "New work " + " ".join(f"#tag{n}" for n in range(12)))])
    new = ingest(db, instagram.collect(db))
    apply_shared_rules(db, new)
    assert db.execute("SELECT rule FROM items WHERE id = ?", (new[0],)).fetchone()[0] is None


def test_avatars_are_saved_at_most_once_a_day(db, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(instagram, "PICTURES", tmp_path)
    got = []

    class Http:
        def get(self, url):
            got.append(url)
            return SimpleNamespace(raise_for_status=lambda: None, content=b"x")
    for _ in range(2):
        instagram.save(Http(), "https://cdn.example/me.jpg", "@jeweller", instagram.AVATAR_AGE)
    assert len(got) == 1
    clock.at = datetime.now(timezone.utc) + timedelta(days=2)
    instagram.save(Http(), "https://cdn.example/me.jpg", "@jeweller", instagram.AVATAR_AGE)
    assert len(got) == 2


def test_pictures_no_item_uses_are_tidied_away(db, insta):
    pics = instagram.PICTURES
    pics.mkdir(parents=True)
    for name in ("POST1.jpg", "gone.jpg", "@jeweller.jpg"):
        (pics / name).write_bytes(b"x")
    store.put(db, instagram.FOLLOWING, {"users": {"1111": "jeweller"}, "next": "9999"})
    ingest(db, instagram.collect(db))
    assert instagram.tidy(db) == 1
    assert sorted(p.name for p in pics.iterdir()) == ["@jeweller.jpg", "POST1.jpg"]
