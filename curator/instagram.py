"""Instagram: every post from everyone the curator's account follows, read
from its home timeline (no ads, no suggestions) and from each of their
profiles once a day (the timeline shows only a few of them). Instagram shows
nothing to the logged out, so this reads as a throwaway account
(INSTAGRAM_USER, INSTAGRAM_PASSWORD), through the Android app's private API (instagrapi: the
website's endpoints, which instaloader uses, refuse scripted logins outright).

Instagram flags accounts that look automated (this one was, on 5 Dec 2026,
when it looked up four profiles every 15 minutes around the clock), so it is
read the way a person uses the app: the home timeline's first page (telling
it which posts it has already shown, as the app does), every 60–120 minutes
at random; each followed profile tapped once a day, at a random time, one at a
time and at least PROFILE_GAP apart; only between 07:00 and 23:00 (TZ); the
list of who it follows once a day, as the filter; the saved login used as it
is, logging in again only when Instagram asks. That's about 30 requests a day
(11 timeline pages, 19 profiles, 1 list), never more than CEILING. Its picture
links expire, so pictures are saved here and served from /media.

When it can't read (a failed login, Instagram asking "was this you?", the
day's requests used up), it says so in the app (`problem`) rather than going
quiet."""

import json
import logging
import os
import random
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from curator import store
from curator.canon import item_id, short_title
from curator.config import DATA, PUBLIC_URL
from curator.items import item
from curator.people import INSTAGRAM as SOURCE

log = logging.getLogger(__name__)
MEDIA = DATA / "media"
PICTURES = MEDIA / "instagram"
SESSION = DATA / "instagram-settings.json"  # the app "device" and its login, kept between runs
READ_EVERY = (60, 120)  # minutes between timeline reads, at random: ~11 a day, a page each
AWAKE = (7, 23)  # local hours it reads in
MORNING = 45  # the first read of the day comes in 07:00–07:45
FIRST_WAIT = (5, 30)  # minutes after a start-up, so redeploys don't burst
PAGES = 1  # timeline pages per read at most: the next ones only repeat the first (8–9 Dec 2026)
CEILING = 60  # API requests a day, logins included
FOLLOWING_EVERY = (20, 28)  # hours between looks at who it follows
PROFILE_GAP = timedelta(minutes=20)  # at least this between two profile reads
PROFILES_UNTIL = 22  # profiles fall due before this hour, so a queue of them is still read that day
PROFILE_POSTS = 12  # a profile's newest posts, in its one request
NO_ACCESS_RETRY = timedelta(days=7)  # a profile it may not read (private, gone) is tried again weekly
RETRY_LOGIN = timedelta(hours=6)  # repeated failed logins get an account locked
CHALLENGED = timedelta(hours=24)  # after Instagram asks the account to verify itself
# After Instagram refuses ("Please wait a few minutes"): an hour, doubling with
# each refusal in a row up to a day, since every retry stretches the block.
BACK_OFF = timedelta(hours=1)
MAX_BACK_OFF = timedelta(days=1)
FIRST_LOOK = timedelta(days=14)  # older posts the timeline serves aren't taken
AVATAR_AGE = timedelta(days=1)
PROBLEM = "instagram_problem"
NEXT_READ = "instagram_next_read"
REQUESTS = "instagram_requests"  # {day, n}: requests made today (local)
FOLLOWING = "instagram_following"  # {users: {pk: handle}, next}
SEEN = "instagram_seen"  # ids of the posts the timeline has shown, the newest last
PROFILES = "instagram_profiles"  # {pk: when its profile is next read}
PROFILE_LAST = "instagram_profile_last"  # when a profile was last read
NO_ACCESS = "instagram_no_access"  # {pk: since when it can't be read}
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/130.0 Safari/537.36"}
started = False  # whether this process has scheduled its first read


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def local(dt: datetime) -> datetime:
    return dt.astimezone(ZoneInfo(os.environ.get("TZ") or "UTC"))


def problem(conn, text: str | None) -> None:
    if text:
        log.warning("instagram: %s", text)
    if store.get(conn, PROBLEM) != text:
        store.put(conn, PROBLEM, text)
        conn.commit()


# ── Pacing ───────────────────────────────────────────────────────────────────

def awake(dt: datetime) -> bool:
    return AWAKE[0] <= local(dt).hour < AWAKE[1]


def morning(dt: datetime) -> datetime:
    """A random time early in the next waking hours after `dt`."""
    day = local(dt)
    at = day.replace(hour=AWAKE[0], minute=0, second=0, microsecond=0)
    if day.hour >= AWAKE[0]:
        at += timedelta(days=1)
    return (at + timedelta(minutes=random.uniform(0, MORNING))).astimezone(timezone.utc)


def paced(dt: datetime) -> datetime:
    """`dt`, or the next morning if it falls at night."""
    return dt if awake(dt) else morning(dt)


def next_read(dt: datetime) -> datetime:
    return paced(dt + timedelta(minutes=random.uniform(*READ_EVERY)))


def later_today(dt: datetime) -> datetime:
    """A random time in what's left of `dt`'s day for profiles, or tomorrow's."""
    day = local(dt)
    start = max(day, day.replace(hour=AWAKE[0], minute=0, second=0, microsecond=0))
    end = day.replace(hour=PROFILES_UNTIL, minute=0, second=0, microsecond=0)
    return (start + (end - start) * random.random()).astimezone(timezone.utc) if start < end else tomorrow(dt)


def tomorrow(dt: datetime) -> datetime:
    """A random time in the day for profiles after `dt`'s."""
    at = local(dt).replace(hour=AWAKE[0], minute=0, second=0, microsecond=0) + timedelta(days=1)
    return (at + timedelta(hours=random.uniform(0, PROFILES_UNTIL - AWAKE[0]))).astimezone(timezone.utc)


def today() -> str:
    return local(now()).date().isoformat()


def spent(conn) -> int:
    """API requests made today."""
    c = store.get(conn, REQUESTS) or {}
    return c.get("n", 0) if c.get("day") == today() else 0


def spend(conn, n: int) -> None:
    if n:
        store.put(conn, REQUESTS, {"day": today(), "n": spent(conn) + n})


class Spent(Exception):
    """The day's requests are used up."""


def ration(conn, cl) -> None:
    """Makes the client refuse any request beyond the day's CEILING (it counts
    its own, logins' included)."""
    allowed = CEILING - spent(conn)
    request = cl.private_request

    def private_request(*args, **kwargs):
        if cl.private_requests_count >= allowed:
            raise Spent()
        return request(*args, **kwargs)
    cl.private_request = private_request


# ── The session ──────────────────────────────────────────────────────────────

def client(conn):
    """A client with the saved login, if there is one: Instagram is asked
    about it only when a read fails. None if it can't log in now."""
    from instagrapi import Client

    user = os.environ.get("INSTAGRAM_USER")
    if not user:
        problem(conn, "INSTAGRAM_USER isn't set, so Instagram can't be read")
        return None
    failed = store.get(conn, "instagram_login_failed", "")
    if failed and failed > iso(now() - RETRY_LOGIN):
        return None
    cl = Client()
    cl.delay_range = [2, 5]  # seconds between requests, like a person
    cl.with_challenge_flow = False  # a challenge stops everything; answering it is a person's job
    if SESSION.exists():
        cl.load_settings(SESSION)
    ration(conn, cl)
    return cl


def login(conn, cl, again: bool = False) -> bool:
    """Logs in (`again`: after Instagram dropped the saved login)."""
    from instagrapi.exceptions import ClientError

    from curator.secrets import get_secret

    user = os.environ.get("INSTAGRAM_USER")
    try:
        cl.login(user, get_secret("INSTAGRAM_PASSWORD"), relogin=again)
    except (ClientError, RuntimeError) as e:
        if challenge(e):
            raise  # collect pauses for a day
        store.put(conn, "instagram_login_failed", iso(now()))
        problem(conn, f"Couldn't log in to Instagram as {user} (trying again in a few hours): {e}")
        return False
    store.put(conn, "instagram_login_failed", "")
    keep(cl)
    return True


def keep(cl) -> None:
    """Saves the login (and the cookies Instagram renewed on the way)."""
    SESSION.parent.mkdir(parents=True, exist_ok=True)
    cl.dump_settings(SESSION)


def challenge(e: Exception) -> bool:
    from instagrapi.exceptions import ChallengeError

    return isinstance(e, ChallengeError) or "challenge_required" in str(e)


# ── Reading ──────────────────────────────────────────────────────────────────

def save(http: httpx.Client, url: str | None, name: str, max_age: timedelta | None = None) -> str | None:
    """Saves a picture (once, or again once older than `max_age`); its address here."""
    path = PICTURES / f"{name}.jpg"
    old = path.exists() and max_age is not None and path.stat().st_mtime < (now() - max_age).timestamp()
    if url and (old or not path.exists()):
        try:
            resp = http.get(url)
            resp.raise_for_status()
            PICTURES.mkdir(parents=True, exist_ok=True)
            path.write_bytes(resp.content)
        except httpx.HTTPError as e:
            log.warning("instagram picture %s: %s", name, e)
    return f"{PUBLIC_URL}/media/instagram/{name}.jpg" if path.exists() else None


def pictures(media) -> list[str]:
    """A post's pictures: an album's every one (a video in it as its still),
    else its own (a video's still)."""
    urls = [r.thumbnail_url for r in media.resources if r.thumbnail_url] or [media.thumbnail_url]
    return [str(u) for u in urls if u]


def from_post(media, http: httpx.Client) -> dict:
    handle, user = media.user.username, media.user
    avatar = str(user.profile_pic_url) if user.profile_pic_url else None
    poster = {"name": user.full_name or "", "avatar": save(http, avatar, f"@{handle}", AVATAR_AGE) or ""}
    caption = (media.caption_text or "").strip()
    it = item(f"https://www.instagram.com/p/{media.code}/", short_title(caption) if caption else f"{poster['name'] or handle} on Instagram",
              caption, SOURCE, f"@{handle}", media.taken_at, always_show=True)
    # The first keeps the plain name: it's the card's picture wherever only one is shown.
    saved = [s for n, url in enumerate(pictures(media)) if (s := save(http, url, media.code if n == 0 else f"{media.code}-{n + 1}"))]
    return {**it, "image": saved[0] if saved else None, "images": saved if len(saved) > 1 else None, "quote": None, "poster": poster}


def advert(media: dict) -> bool:
    return bool(media.get("injected") or media.get("ad_id") or media.get("ad_action") or media.get("is_paid_partnership"))


def is_post(node) -> bool:
    return (isinstance(node, dict) and bool(node.get("id")) and bool(node.get("code")) and bool(node.get("taken_at"))
            and isinstance(node.get("user"), dict) and bool(node["user"].get("pk")))


def posts_in(node) -> list[dict]:
    """Every post in an entry, however deep: a post on its own, or in a
    wrapper (reels, a carousel of suggestions, …). A post's own album isn't
    looked into."""
    if is_post(node):
        return [node]
    values = node.values() if isinstance(node, dict) else node if isinstance(node, list) else []
    return [post for value in values for post in posts_in(value)]


def the_end(node) -> bool:
    """Whether an entry is (or holds) "You're all caught up"."""
    if isinstance(node, dict):
        return any("end_of_feed" in key or (key in ("type", "id") and isinstance(value, str) and "end_of_feed" in value)
                   or the_end(value) for key, value in node.items())
    return isinstance(node, list) and any(the_end(value) for value in node)


def kind(entry: dict) -> str:
    """What an entry is: its key, and a wrapper's own type."""
    key = next(iter(entry), "?")
    inner = entry[key].get("type") if isinstance(entry.get(key), dict) else None
    return f"{key}/{inner}" if isinstance(inner, str) else key


def read_page(page: dict) -> tuple[list[dict], bool, Counter]:
    """A timeline page's posts, wherever they sit in it, up to "You're all
    caught up" (what comes after it is suggestions); whether it got there;
    and how many entries of each kind it held."""
    posts, kinds, ids = [], Counter(), set()
    for entry in page.get("feed_items") or []:
        if not isinstance(entry, dict):
            continue
        kinds[kind(entry)] += 1
        if the_end(entry):
            return posts, True, kinds
        for post in posts_in(entry):
            if post["id"] not in ids:
                ids.add(post["id"])
                posts.append(post)
    return posts, False, kinds


def followed_posts(posts: list[dict], following: set[str]) -> list:
    """The posts by people the account follows (by the daily list, or,
    before there is one, by what the post says), ads left out."""
    return medias([media for media in posts if not advert(media) and (
        str(media["user"].get("pk")) in following if following else (media["user"].get("friendship_status") or {}).get("following"))])


def medias(posts: list[dict]) -> list:
    """Posts as instagrapi's Media."""
    from instagrapi.extractors import extract_media_v1

    out = []
    for media in posts:
        try:
            out.append(extract_media_v1(media))
        except (KeyError, ValueError) as e:  # a shape instagrapi doesn't know; the rest still count
            log.warning("instagram post %s: %s", media.get("code"), e)
    return out


def known(conn, media) -> bool:
    return conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id(f"https://www.instagram.com/p/{media.code}/"),)).fetchone() is not None


def timeline(conn, cl, http: httpx.Client, found: list[dict]) -> None:
    """New posts from the home timeline into `found`, a page at a time, until
    it's all caught up, or PAGES. Not until a page with nothing new: the
    timeline is ranked, and posts already taken can come before new ones.
    Each page tells Instagram which posts it has shown, so it moves on."""
    following = set((store.get(conn, FOLLOWING) or {}).get("users") or {})
    cutoff, max_id, codes, seen = now() - FIRST_LOOK, None, set(), store.get(conn, SEEN) or []
    pages = posts_shown = followed = 0
    caught_up = False
    try:
        while pages < PAGES:
            # Scrolling down is "pagination" to the app; only the first page is a pull to refresh.
            page = cl.get_timeline_feed("pagination" if max_id else "pull_to_refresh", max_id=max_id, seen_posts=seen[-200:] or None)
            pages += 1
            if pages == 1:
                log.info("instagram page keys: %s", " ".join(sorted(k for k in page if k != "feed_items")))
            on_page, caught_up, kinds = read_page(page)
            log.info("instagram page %d: %s, %s, %s", pages, "more" if page.get("more_available") else "no more",
                     "next" if page.get("next_max_id") else "no next",
                     " ".join(f"{k}×{n}" for k, n in sorted(kinds.items())) or "empty")
            posts = followed_posts(on_page, following)
            ids = [m["id"] for m in on_page]
            posts_shown, followed = posts_shown + len(ids), followed + len(posts)
            seen = [i for i in seen if i not in ids] + ids
            new = [m for m in posts if m.taken_at > cutoff and m.code not in codes and not known(conn, m)]
            codes |= {m.code for m in new}
            found += [from_post(m, http) for m in new]
            max_id = page.get("next_max_id")
            if caught_up or not max_id or not page.get("more_available", True):
                break
    finally:
        store.put(conn, SEEN, seen[-200:])
        log.info("instagram timeline: %d pages, %d posts shown, %d followed, %d new%s", pages, posts_shown, followed,
                 len(codes), ", all caught up" if caught_up else "")


def profile(conn, cl, http: httpx.Client, pk: str, found: list[dict]) -> None:
    """New posts from a followed profile into `found`: its newest posts, in
    one request, as the app asks when someone taps it. One it may not read
    is noted once, and tried again in a week."""
    from instagrapi.exceptions import ClientNotFoundError, PrivateAccount, UserNotFound

    handle = ((store.get(conn, FOLLOWING) or {}).get("users") or {}).get(pk, pk)
    no_access = store.get(conn, NO_ACCESS) or {}
    store.put(conn, PROFILE_LAST, iso(now()))
    try:
        # instagrapi's user_medias_v1 sends this, but pages on for more and hides some errors (the ceiling's among them).
        page = cl.private_request(f"feed/user/{pk}/", params={"max_id": "", "count": PROFILE_POSTS, "min_timestamp": None,
                                                              "rank_token": cl.rank_token, "ranked_content": "true"})
    except (PrivateAccount, UserNotFound, ClientNotFoundError) as e:
        if pk not in no_access:
            log.warning("instagram profile @%s: no access, trying again in %d days: %s", handle, NO_ACCESS_RETRY.days, e)
            store.put(conn, NO_ACCESS, {**no_access, pk: iso(now())})
        schedule(conn, pk, now() + NO_ACCESS_RETRY)
        return
    posts = medias([media for media in (page or {}).get("items") or [] if is_post(media)])
    cutoff = now() - FIRST_LOOK
    new = [m for m in posts if m.taken_at > cutoff and not known(conn, m)]
    found += [from_post(m, http) for m in new]
    if pk in no_access:
        store.put(conn, NO_ACCESS, {k: v for k, v in no_access.items() if k != pk})
    schedule(conn, pk, tomorrow(now()))
    log.info("instagram profile @%s: %d posts, %d new", handle, len(posts), len(new))


def schedule(conn, pk: str, at: datetime) -> None:
    store.put(conn, PROFILES, {**(store.get(conn, PROFILES) or {}), pk: iso(at)})


def profile_due(conn) -> str | None:
    """The followed profile due to be read now, if any: the most overdue,
    and none until PROFILE_GAP after the last. Brings the times up to date
    with the following list first: a new follow is due later today (or
    tomorrow), a dropped one is forgotten."""
    following = (store.get(conn, FOLLOWING) or {}).get("users") or {}
    times = store.get(conn, PROFILES) or {}
    kept = {pk: times.get(pk) or iso(later_today(now())) for pk in following}
    if kept != times:
        store.put(conn, PROFILES, kept)
        no_access = store.get(conn, NO_ACCESS) or {}
        if set(no_access) - set(kept):
            store.put(conn, NO_ACCESS, {pk: v for pk, v in no_access.items() if pk in kept})
        conn.commit()
    if store.get(conn, PROFILE_LAST, "") > iso(now() - PROFILE_GAP):
        return None
    due = sorted((at, pk) for pk, at in kept.items() if at <= iso(now()))
    return due[0][1] if due else None


def follows(conn, cl) -> None:
    """Who the account follows, once a day."""
    if (store.get(conn, FOLLOWING) or {}).get("next", "") > iso(now()):
        return
    users = cl.user_following_v1(str(cl.user_id))
    store.put(conn, FOLLOWING, {"users": {str(u.pk): u.username for u in users},
                                "next": iso(now() + timedelta(hours=random.uniform(*FOLLOWING_EVERY)))})
    log.info("instagram: following %d", len(users))


def collect(conn) -> list[dict]:
    """New posts from the accounts it follows, if a read is due: the
    timeline, or else one followed profile, never both at once."""
    from instagrapi.exceptions import ClientError, LoginRequired

    global started
    if not started:
        started = True
        store.put(conn, NEXT_READ, max(store.get(conn, NEXT_READ, ""), iso(now() + timedelta(minutes=random.uniform(*FIRST_WAIT)))))
    if store.get(conn, "instagram_paused_until", "") > iso(now()):
        return []
    if not awake(now()):
        if store.get(conn, NEXT_READ, "") <= iso(now()):
            store.put(conn, NEXT_READ, iso(morning(now())))
        return []
    on_timeline = store.get(conn, NEXT_READ, "") <= iso(now())
    pk = None if on_timeline else profile_due(conn)
    if not on_timeline and not pk:
        return []
    if spent(conn) >= CEILING:
        return used_up(conn)
    found: list[dict] = []
    cl = None
    try:
        cl = client(conn)
        if not cl or not (cl.user_id or login(conn, cl)):
            return []
        with httpx.Client(headers=UA, timeout=30, follow_redirects=True) as http:
            read = (lambda: timeline(conn, cl, http, found)) if on_timeline else (lambda: profile(conn, cl, http, pk, found))
            try:
                read()
            except LoginRequired:
                if not login(conn, cl, again=True):
                    return found
                read()
        if on_timeline:
            follows(conn, cl)
    except Spent:
        return found + used_up(conn)
    except LoginRequired as e:
        # Out again straight after logging in (or before the next read could):
        # logging in every cycle is what a bot does, so it waits hours.
        store.put(conn, "instagram_paused_until", iso(now() + RETRY_LOGIN))
        problem(conn, f"Instagram logged us out (trying again in {RETRY_LOGIN.total_seconds() / 3600:g} h): {e}")
        return found
    except (ClientError, RuntimeError) as e:  # instagrapi raises some challenges as RuntimeError
        if challenge(e):
            until = now() + CHALLENGED
            store.put(conn, "instagram_paused_until", iso(until))
            problem(conn, f"Instagram asked {os.environ.get('INSTAGRAM_USER')} to verify; paused until "
                          f"{local(until):%a %H:%M}: open the app as it and answer")
            return found
        refusals = store.get(conn, "instagram_refusals", 0) + 1
        wait = min(BACK_OFF * 2 ** (refusals - 1), MAX_BACK_OFF)
        store.put(conn, "instagram_refusals", refusals)
        store.put(conn, "instagram_paused_until", iso(now() + wait))
        problem(conn, f"Couldn't read Instagram (trying again in {wait.total_seconds() / 3600:g} h): {e}")
        return found
    finally:
        if cl:
            spend(conn, cl.private_requests_count)
            if cl.user_id:
                keep(cl)
            conn.commit()
    if on_timeline:
        store.put(conn, NEXT_READ, iso(next_read(now())))
    store.put(conn, "instagram_refusals", 0)
    problem(conn, None)
    conn.commit()
    log.info("instagram: %d new (%d requests today)", len(found), spent(conn))
    return found


def used_up(conn) -> list:
    store.put(conn, NEXT_READ, iso(morning(local(now()).replace(hour=AWAKE[1]))))  # tomorrow's
    problem(conn, f"Today's {CEILING} Instagram requests are used up (so the account isn't flagged); reading again tomorrow")
    return []


def tidy(conn) -> int:
    """Deletes saved pictures no item uses any more (avatars stay)."""
    if not PICTURES.exists():
        return 0
    used = {r[0].rsplit("/", 1)[-1] for r in conn.execute("SELECT image FROM items WHERE image LIKE '%/media/instagram/%'")}
    for (images,) in conn.execute("SELECT images FROM items WHERE images LIKE '%/media/instagram/%'"):
        used |= {u.rsplit("/", 1)[-1] for u in json.loads(images)}
    gone = [p for p in PICTURES.glob("*.jpg") if not p.name.startswith("@") and p.name not in used]
    for p in gone:
        p.unlink()
    return len(gone)
