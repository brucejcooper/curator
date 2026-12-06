// End-to-end check of the reader against a fake curator API and a fake
// authentik (sign-in). Serve web/ first, then run this:
//   npx http-server -p 8124 -c-1 -s .     (in web/)
//   APP_URL=http://localhost:8124/ node test/e2e.mjs
import { chromium } from 'playwright';
import assert from 'node:assert/strict';
import http from 'node:http';
import { spawnSync } from 'node:child_process';
import { cp, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const APP = process.env.APP_URL || 'http://localhost:8124/';
const AUTH = 'https://sso.example';
const ISSUER = `${AUTH}/application/o/curator/`;
const PIXEL = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg==', 'base64');

// ---------------------------------------------------------------- fake data
// The timeline is the curator's articles only (curator/reader.py): plain ones
// at even ids 3000..3058, the ones with something to check at odd ids.
// Mastodon posts only come in threads and the Mastodon bookmarks: in the
// thread of 2999, 5001 has a content warning, 5000 a link card, and 5002 is
// hidden by one of your Mastodon filters.
const acct = (i) => ({ id: `a${i}`, username: `user${i}`, acct: `user${i}@example.social`, display_name: `User ${i} :blob:`, avatar: 'https://cdn.example/avatar.png', avatar_static: 'https://cdn.example/avatar.png', emojis: [{ shortcode: 'blob', url: 'https://cdn.example/blob.png' }] });
function status(id) {
  return {
    id: String(id),
    created_at: new Date(Date.now() - (4000 - id) * 60000).toISOString(),
    account: acct(id % 7),
    content: `<p>Post number ${id} <a href="https://mastodon.au/tags/test" class="mention hashtag">#<span>test</span></a> <img src=x onerror="window.pwned=1"><script>window.pwned=1</script></p>`,
    spoiler_text: id === 5001 ? 'spoilers' : '',
    sensitive: false, visibility: 'public', mentions: [], emojis: [], media_attachments: [],
    replies_count: 0, reblogs_count: 1, favourites_count: 2,
    url: `https://example.social/@x/${id}`, reblog: null,
    filtered: id === 5002 ? [{ filter: { title: 'hidden', filter_action: 'hide' } }] : [],
    card: id === 5000 ? { url: 'https://example.com/article', title: 'An article', description: 'Something to read', provider_name: 'Example' } : null,
  };
}
const article = (id, item, extra = {}) => ({
  kind: 'article', id: String(id), item, url: `https://news.example/${item}`, title: `Article ${item}`,
  summary: `Summary of ${item}`, image: null, published: new Date().toISOString(), author: 'A. Writer',
  source: 'rss:ABC News', lane: 'main', reason: 'Jev 0.90: Must read', also: [], ...extra,
});
// A plain article, with a link in its text.
const plain = (id) => article(id, `p${id}`, { summary: `Story ${id}, more at https://example.org/p${id}.` });
const plains = (from, count, step = 1) => Array.from({ length: count }, (_, n) => plain(from + step * n));
const longPost = 'A post with a lot to say. '.repeat(40).trim();

const state = {
  articles: [
    ...plains(3000, 30, 2),
    article(3007, 'read-one'),
    article(3015, 'album', { image: 'https://cdn.example/a.jpg', source: 'instagram:following', author: '@jeweller',
      images: ['https://cdn.example/a.jpg', 'https://cdn.example/a-2.jpg', 'https://cdn.example/a-3.jpg'] }),
    article(3013, 'between', { image: 'https://news.example/pic.jpg', summary: 'Summary of between. More at https://example.org/more.', also: [{ url: 'https://other.example/x', source: 'rss:The Verge' }],
      quote: { author: '@jn@c.im', name: 'Jordan', text: 'The quoted post.', url: 'https://c.im/@jn/1', image: null },
      via: [{ url: 'https://bsky.app/profile/fan.example/post/3x', name: 'A Fan', kind: 'bluesky', author: '@fan.example' },
        { url: 'https://hackaday.com/a', name: 'Hackaday', kind: 'article', author: '' }] }),
    article(3201, 'newest', { lane: 'maybe', title: 'A post with a lot to say. A post with a lot…', summary: longPost,
      source: 'mastodon:#homelab', author: '@ana@m.example', poster: { name: 'Ana', avatar: 'https://cdn.example/avatar.png' } }),
  ].sort((a, b) => (BigInt(a.id) < BigInt(b.id) ? -1 : 1)),
  position: '3010', // the reader's position on the server
  positionPuts: [],
  votes: {}, // key → vote
  bookmarks: new Set(),
  bookmarkCalls: [],
  searches: [],
  events: [],
  tokens: new Set(), // valid access tokens
  refresh: null, // the current (rotating) refresh token
  refreshes: 0,
  tokenLife: 600,
  failTimeline: false,
  // A connection that has died: the next `timelineStalls` timeline requests
  // (and every vote while `voteStalls`) get no answer for `stallMs`.
  timelineStalls: 0,
  voteStalls: false,
  voteCalls: 0,
  stallMs: 4000,
  onboarded: true,
  mastodon: 'mastodon.au',
  onboardingAnswers: null,
  profileVersions: [
    { version: 1, created: '2026-10-01T00:00:00Z', author: 'onboarding', summary: 'First profile, from the interview', profile_md: '# Profile of Alex\n\n## Live interests (this month)\n- **Homelab**: Proxmox\n', sources_yaml: 'learned: []\n', questions_yaml: 'relevant:\n  type: score\n' },
    { version: 2, created: '2026-10-02T00:00:00Z', author: 'curator', summary: 'Added KiCad', profile_md: '# Profile of Alex\n\n## Live interests (this month)\n- **Homelab**: Proxmox\n- **Electronics**: KiCad\n', sources_yaml: 'learned: []\n', questions_yaml: 'relevant:\n  type: score\n' },
  ],
  agentTokens: 0,
};
let tokenN = 0;
const num = (i) => BigInt(i);

const annotate = (e) => ({ ...e, vote: state.votes[e.item] || 0, bookmarked: state.bookmarks.has(e.item) });

// As the curator pages them (curator/reader.py: after, before).
function timelineAfter(after, limit) {
  const arts = state.articles.filter((a) => !after || num(a.id) > num(after)).slice(0, limit);
  return { items: arts.map(annotate), cursor: arts.length ? arts.at(-1).id : after, end: arts.length < limit };
}

function timelineBefore(before, limit) {
  const arts = state.articles.filter((a) => num(a.id) < num(before)).slice(-limit);
  return { items: arts.map(annotate), cursor: arts.length ? arts[0].id : before, end: arts.length < limit };
}

const json = (route, body, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', headers: { 'Access-Control-Allow-Origin': '*' }, body: JSON.stringify(body) });

function issue() {
  const access = `acc${++tokenN}`;
  state.tokens.add(access);
  state.refresh = `ref${tokenN}`;
  return { access_token: access, refresh_token: state.refresh, expires_in: state.tokenLife, token_type: 'Bearer' };
}

async function fakes(ctx) {
  // authentik
  await ctx.route(`${AUTH}/**`, async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname === '/application/o/curator/.well-known/openid-configuration') {
      return json(route, { issuer: ISSUER, authorization_endpoint: `${AUTH}/application/o/authorize/`, token_endpoint: `${AUTH}/application/o/token/` });
    }
    if (url.pathname === '/application/o/authorize/') {
      assert.equal(url.searchParams.get('client_id'), 'curator');
      assert.equal(url.searchParams.get('code_challenge_method'), 'S256');
      assert.match(url.searchParams.get('scope'), /offline_access/);
      const back = new URL(url.searchParams.get('redirect_uri'));
      back.searchParams.set('code', 'the-code');
      back.searchParams.set('state', url.searchParams.get('state'));
      return route.fulfill({ status: 302, headers: { Location: back.toString() } });
    }
    if (url.pathname === '/application/o/token/') {
      const form = new URLSearchParams(req.postData());
      assert.equal(form.get('client_id'), 'curator');
      if (form.get('grant_type') === 'authorization_code') {
        assert.equal(form.get('code'), 'the-code');
        assert.ok(form.get('code_verifier'));
        return json(route, issue());
      }
      if (form.get('grant_type') === 'refresh_token') {
        if (state.tokenDelay) await new Promise((r) => setTimeout(r, state.tokenDelay));
        if (state.tokenDown) return route.abort();
        // Rotating: a refresh token works once.
        if (form.get('refresh_token') !== state.refresh) return json(route, { error: 'invalid_grant' }, 400);
        state.refreshes++;
        return json(route, issue());
      }
    }
    return route.fulfill({ status: 404 });
  });
  await ctx.route(/\/config\.json$/, (r) => json(r, { authority: ISSUER, client_id: 'curator', sign_in: 'Sign in with Example SSO' }));
  // the curator's reader API (same origin as the app)
  await ctx.route(/\/api\//, async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const token = (req.headers().authorization || '').replace('Bearer ', '');
    if (!state.tokens.has(token)) return json(route, { error: 'sign in' }, 401);
    const body = req.postData() ? JSON.parse(req.postData()) : {};
    const q = url.searchParams;
    if (url.pathname === '/api/me') {
      return json(route, { user: 'alex', name: 'Alex', admin: true, onboarded: state.onboarded, mastodon: state.mastodon, position: state.position,
        feed_url: 'https://curator.example/f/secret/feed.json', agent: state.agentTokens > 0, decider: 'jev',
        suggestions: (state.suggestions || []).filter((x) => ['new', 'review'].includes(x.status)).length });
    }
    if (url.pathname === '/api/onboarding') {
      state.onboardingAnswers = body;
      state.onboarded = true;
      return json(route, { version: 1 });
    }
    if (url.pathname === '/api/profile' && req.method() === 'GET') {
      return json(route, { current: state.profileVersions.at(-1), versions: [...state.profileVersions].reverse().map(({ version, created, author, summary }) => ({ version, created, author, summary })) });
    }
    if (url.pathname === '/api/profile' && req.method() === 'PUT') {
      state.profileVersions.push({ ...body, version: state.profileVersions.length + 1, created: new Date().toISOString(), author: 'user', summary: body.summary || 'Edited by hand' });
      return json(route, { version: state.profileVersions.length });
    }
    const pv = url.pathname.match(/^\/api\/profile\/(\d+)$/);
    if (pv) return json(route, state.profileVersions[Number(pv[1]) - 1]);
    if (url.pathname === '/api/mastodon' && req.method() === 'POST') return json(route, { url: `https://${body.server}/oauth/authorize?client_id=x` });
    if (url.pathname === '/api/agent-token') {
      state.agentTokens++;
      return json(route, { token: `agent-token-${state.agentTokens}` });
    }
    if (url.pathname === '/api/admin/users') return json(route, { users: [{ user: 'alex', name: 'Alex', admin: true, profile_version: 2, votes: 3, mastodon: 'mastodon.au', agent: false }] });
    if (url.pathname === '/api/settings') return json(route, { decider: body.decider });
    if (url.pathname === '/api/diagnostics') {
      if (state.failDiagnostics) return json(route, { error: 'boom' }, 503);
      state.diagnostics = body.text;
      return json(route, { id: '0a1b2c', time: '2026-11-08T06:41:00+00:00' });
    }
    const stall = async () => {
      await new Promise((r) => setTimeout(r, state.stallMs));
      return route.fulfill({ status: 504 }).catch(() => {}); // the app has given up by now
    };
    if (url.pathname === '/api/timeline') {
      if (state.failTimeline) return json(route, { error: 'boom' }, 503);
      if (state.timelineStalls > 0) {
        state.timelineStalls--;
        return stall();
      }
      state.timelineCalls = (state.timelineCalls || 0) + 1;
      const limit = Number(q.get('limit'));
      return json(route, q.get('before') ? timelineBefore(q.get('before'), limit) : timelineAfter(q.get('after'), limit));
    }
    if (url.pathname === '/api/position') {
      state.positionPuts.push(body);
      if (body.latest) state.position = state.articles.at(-1).id;
      else if (num(body.position) > num(state.position || '0')) state.position = body.position;
      return json(route, { position: state.position });
    }
    if (url.pathname === '/api/vote') {
      state.voteCalls++;
      if (state.voteStalls) return stall();
      state.votes[body.item_id] = body.vote;
      state.lastVote = body;
      return json(route, { ok: true });
    }
    if (url.pathname === '/api/bookmark') {
      state.bookmarkCalls.push(body);
      if (body.on) state.bookmarks.add(body.item_id);
      else state.bookmarks.delete(body.item_id);
      return json(route, { ok: true });
    }
    if (url.pathname === '/api/bookmarks') {
      const arts = state.articles.filter((a) => state.bookmarks.has(a.item)).map((a) => ({ ...a, id: `bookmark-${a.item}`, bookmarked: true }));
      return json(route, { articles: arts, posts: [{ kind: 'status', id: '2999', status: status(2999), verdict: {} }] });
    }
    if (url.pathname === '/api/search') {
      const q = (url.searchParams.get('q') || '').toLowerCase();
      const everything = url.searchParams.get('everything') === '1';
      state.searches.push({ q, everything });
      const hits = state.articles.filter((a) => a.title.toLowerCase().includes(q)).map((a) => ({ ...a, id: `search-${a.item}`, picked: true }));
      if (everything && q) hits.push(article('search-passed', 'passed', { title: `Passed-on ${q}`, picked: false }));
      return json(route, { items: hits });
    }
    if (url.pathname === '/api/suggestions') {
      const all = state.suggestions || [];
      return json(route, { open: all.filter((x) => ['new', 'review'].includes(x.status)), trying: all.filter((x) => x.status === 'trial'),
        history: all.filter((x) => ['accepted', 'dismissed'].includes(x.status)) });
    }
    const sug = url.pathname.match(/^\/api\/suggestions\/(\d+)$/);
    if (sug) {
      const x = state.suggestions.find((y) => y.id === Number(sug[1]));
      x.status = { add: 'accepted', try: 'trial', dismiss: 'dismissed', keep: 'accepted', drop: 'dismissed' }[body.action];
      x.decided = '2026-10-04 08:00:00';
      return json(route, { ok: true });
    }
    if (url.pathname === '/api/event') {
      state.events.push(body);
      return json(route, { ok: true });
    }
    const thread = url.pathname.match(/^\/api\/thread\/(\d+)$/);
    if (thread) {
      return json(route, { status: status(Number(thread[1])), ancestors: [status(2001)],
        descendants: [{ ...status(5000), in_reply_to_id: thread[1] }, { ...status(5001), in_reply_to_id: '5000' }, { ...status(5002), in_reply_to_id: thread[1] }] });
    }
    return json(route, { error: 'not found' }, 404);
  });
  // pictures and article pages
  await ctx.route(/^https:\/\/(cdn|news)\.example\//, (r) => (/\.(jpg|png)$/.test(r.request().url())
    ? r.fulfill({ contentType: 'image/png', body: PIXEL })
    : r.fulfill({ contentType: 'text/html', body: '<p>article</p>' })));
}

// A session as if signed in already (for the contexts after the first).
const signedIn = () => {
  const access = `acc${++tokenN}`;
  state.tokens.add(access);
  state.refresh = `ref${tokenN}`;
  return { access, refresh: state.refresh, expires: Date.now() + 3600e3 };
};

const browser = await chromium.launch();
const newContext = async () => {
  const c = await browser.newContext({ viewport: { width: 390, height: 800 }, serviceWorkers: 'block', permissions: ['clipboard-read', 'clipboard-write'] });
  await fakes(c);
  return c;
};

// ---------------------------------------------------------------- sign in
const ctx = await newContext();
const page = await ctx.newPage();
page.on('pageerror', (e) => console.error('pageerror', e));
await page.clock.install();
await page.goto(APP);
await page.waitForSelector('#login:not([hidden])');
await page.waitForFunction(() => document.querySelector('#login-button').textContent === 'Sign in with Example SSO');
await page.click('#login-button');
await page.waitForSelector('#reader:not([hidden])');
await page.waitForSelector('#timeline article');
assert.equal(new URL(page.url()).search, '', 'the code is cleared from the address');
assert.equal(await page.textContent('#who'), 'Alex');

// ---------------------------------------------------------------- the timeline
const ids = () => page.$$eval('#timeline article', (a) => a.map((n) => n.dataset.id));
const unreadIds = () => page.$$eval('#timeline article:not(.read)', (a) => a.map((n) => n.dataset.id));
const firstUnreadOffset = () => page.evaluate(() => {
  const first = document.querySelector('#timeline article:not(.read)');
  return first.getBoundingClientRect().top - document.querySelector('#bar').getBoundingClientRect().height;
});

// Starts right after the server's position, read entries above, scrolled to the first unread.
assert.deepEqual((await unreadIds()).slice(0, 3), ['3012', '3013', '3014'], 'starts after the position');
assert.ok(Math.abs(await firstUnreadOffset()) < 2, 'scrolled to the first unread entry');
let order = await ids();
assert.deepEqual(order, [...order].sort((a, b) => (BigInt(a) < BigInt(b) ? -1 : 1)), 'in timeline-id order');
assert.ok(await page.$('article[data-id="3007"].curated.read'), 'read entries sit above');
assert.equal(await page.$('#timeline article:not(.curated)'), null, 'the timeline is articles only');

// Articles: picture, linked URLs, votes, bookmark, tap-through.
const art = 'article[data-id="3013"]';
assert.equal(await page.$(`${art} .curated-label`), null, 'a plain pick has no label: everything is picked');
assert.equal(await page.$eval(`${art} .curated-image img`, (i) => i.src), 'https://news.example/pic.jpg');
assert.equal(await page.$(`${art} .gallery`), null, 'one picture: no strip');

// An album: every picture in a strip, one at a time, with a count and arrows.
const album = 'article[data-id="3015"]';
assert.equal(await page.$(`${album} .curated-image`), null);
assert.equal(await page.textContent(`${album} header .who strong`), '@jeweller on Instagram', 'whose post, not "following on Instagram"');
assert.deepEqual(await page.$$eval(`${album} .gallery-item img`, (i) => i.map((x) => x.src.split('/').pop())), ['a.jpg', 'a-2.jpg', 'a-3.jpg']);
assert.equal(await page.textContent(`${album} .gallery-count`), '1 / 3');
assert.ok(await page.$eval(`${album} .gallery-step.prev`, (b) => b.disabled), 'nothing before the first');
await page.click(`${album} .gallery-step.next`);
await page.waitForFunction((a) => document.querySelector(`${a} .gallery-count`).textContent === '2 / 3', album);
await page.waitForFunction((a) => { const s = document.querySelector(`${a} .gallery-strip`); return Math.abs(s.scrollLeft - s.clientWidth) < 2; },
  album, { timeout: 3000 }); // stepped one whole picture along
assert.ok(await page.$eval(`${album} .gallery-strip`, (s) => s.scrollWidth <= s.parentElement.scrollWidth * 3 + 2), 'pictures side by side, not stacked');
assert.equal(await page.$eval(`${art} .curated-summary a`, (a) => a.href), 'https://example.org/more');
assert.match(await page.textContent(`${art} .also`), /Also covered by The Verge/);
assert.equal(await page.textContent(`${art} .via`), 'via Hackaday · via @fan.example on Bluesky', 'the wrappers stripped, nearest first');
assert.deepEqual(await page.$$eval(`${art} .via a`, (a) => a.map((x) => x.href)), ['https://hackaday.com/a', 'https://bsky.app/profile/fan.example/post/3x']);
assert.equal(await page.$('article[data-id="3007"] .via'), null, 'nothing stripped: no via line');
assert.equal(await page.textContent(`${art} header .who strong`), 'ABC News', 'an article says its source first');
assert.equal(await page.$eval(`${art} a.quote`, (a) => a.href), 'https://c.im/@jn/1', 'a quote post shows what it quotes, linked');
assert.match(await page.textContent(`${art} .quote`), /Jordan @jn@c\.im\s*The quoted post\./);
await page.click(`${art} button[aria-label="Less like this"]`);
await page.waitForSelector(`${art} button[aria-label="Less like this"][aria-pressed="true"]`);
assert.deepEqual(state.lastVote, { item_id: 'between', vote: -1 });
await page.click(`${art} button[aria-label="Less like this"]`);
await page.waitForSelector(`${art} button[aria-label="Less like this"][aria-pressed="false"]`);
assert.deepEqual(state.lastVote, { item_id: 'between', vote: 0 }, 'pressing again clears the vote');
await page.click(`${art} button[aria-label="Bookmark"]`);
await page.waitForSelector(`${art} button[aria-label="Bookmark"][aria-pressed="true"]`);
assert.deepEqual(state.bookmarkCalls.at(-1), { item_id: 'between', on: true });
const [tapped] = await Promise.all([page.waitForEvent('popup'), page.click(`${art} .source-icon`)]);
assert.equal(tapped.url(), 'https://news.example/between', 'tapping the card opens the source');
await tapped.close();
for (let i = 0; i < 20 && !state.events.length; i++) await page.waitForTimeout(50);
assert.deepEqual(state.events.at(-1), { item_id: 'between', kind: 'open' }, 'and the open is reported');

// Bookmarks: articles kept here, and the Mastodon ones.
await page.click('#open-bookmarks');
await page.waitForSelector('#bookmarks-body article.curated');
assert.match(await page.textContent('#bookmarks-body'), /Bookmarked here.*Article between.*Mastodon bookmarks.*Post number 2999/s);
const kept = '#bookmarks-body article.curated[data-item="between"]';
assert.equal(await page.getAttribute(`${kept} button[aria-label="Bookmark"]`, 'aria-pressed'), 'true', 'a bookmarked article shows as bookmarked');
// A Mastodon post: rendered safely, with See original and nothing to reply with.
const post = '#bookmarks-body article.status:not(.curated)';
assert.equal(await page.getAttribute(post, 'data-id'), '2999');
assert.equal(await page.evaluate(() => window.pwned), undefined, 'no script execution');
assert.equal(await page.$(`${post} img[src="x"]`), null, 'inline img stripped');
assert.ok(await page.$(`${post} .who img.emoji`), 'custom emoji rendered');
assert.equal(await page.$(`${post} button[aria-label="Reply"]`), null, 'no reply button: that happens on the server');
assert.equal(await page.$eval(`${post} a.see-original`, (a) => a.href), 'https://mastodon.au/@user3@example.social/2999');

// Threads come from the curator: tapping a Mastodon post opens its thread.
await page.click(`${post} .content`, { position: { x: 4, y: 4 } }); // the text, not the hashtag link in it
await page.waitForSelector('#thread:not([hidden]) article.focus');
assert.deepEqual(await page.$$eval('#thread-body article', (a) => a.map((n) => n.dataset.id)), ['2001', '2999', '5000', '5001'], '5002 hidden by a Mastodon filter');
assert.ok(await page.$('#thread-body article[data-id="5001"].d2'), 'replies indented');
assert.ok(await page.$('#thread-body article[data-id="5001"] details.cw'), 'content warning rendered');
assert.ok(await page.$('#thread-body article[data-id="5000"] a.card'), 'link card rendered');
await page.goBack();
await page.waitForSelector('#thread', { state: 'hidden' });
await page.goBack();
await page.waitForSelector('#bookmarks', { state: 'hidden' });

// Search: as you type, what you were shown; optionally what was passed on.
await page.click('#open-search');
await page.waitForSelector('#search:not([hidden])');
assert.match(await page.textContent('#search-body'), /Recent ones come first/);
await page.fill('#search-input', 'between');
await page.waitForSelector('#search-body article.curated');
assert.deepEqual(await page.$$eval('#search-body article', (a) => a.map((n) => n.dataset.item)), ['between']);
assert.equal(await page.$('#search-body .curated-label'), null, 'something you were shown has no label');
await page.check('#search-everything');
await page.waitForSelector('#search-body article[data-item="passed"]');
assert.match(await page.textContent('#search-body article[data-item="passed"] .curated-label'), /Not in your feed/);
assert.deepEqual(state.searches.at(-1), { q: 'between', everything: true });
await page.fill('#search-input', 'zzz');
await page.uncheck('#search-everything');
await page.waitForSelector('#search-body >> text=Nothing you were shown matches');
await page.goBack();
await page.waitForSelector('#search', { state: 'hidden' });

// ---------------------------------------------------------------- reading
for (let i = 0; i < 60; i++) {
  await page.mouse.move(200, 400);
  await page.mouse.wheel(0, 700);
  await page.waitForTimeout(40);
}
await page.waitForSelector('#end.caught-up');
order = await ids();
assert.equal(order.at(-1), '3201', 'the newest comes last');
assert.ok(await page.$('article[data-id="3201"].curated.maybe'));
// A post says who posted it first, then where it came from.
assert.equal(await page.textContent('article[data-id="3201"] header .who strong'), 'Ana');
assert.equal(await page.textContent('article[data-id="3201"] header .who small'), '@ana@m.example · #homelab on Mastodon');
// A long post shows once (no title repeating it), clipped, with Show more.
assert.equal(await page.$('article[data-id="3201"] .curated-title'), null);
await page.waitForSelector('article[data-id="3201"] .show-more:not([hidden])');
const clipped = await page.$eval('article[data-id="3201"] .curated-summary', (p) => p.clientHeight);
await page.click('article[data-id="3201"] .show-more');
assert.ok(await page.$eval('article[data-id="3201"] .curated-summary', (p) => p.clientHeight) > clipped, 'Show more opens it in place');
for (let i = 0; i < 8; i++) {
  await page.mouse.move(200, 400);
  await page.mouse.wheel(0, 700);
  await page.waitForTimeout(40);
}
await page.waitForTimeout(200);
assert.equal(await page.textContent('#count'), '0 unread');
// The position goes to the server a few seconds later, in one batch.
await page.clock.fastForward(5000);
for (let i = 0; i < 40 && state.position !== '3201'; i++) await page.waitForTimeout(50);
assert.equal(state.position, '3201', 'the position is saved on the server');
assert.ok(state.positionPuts.length <= 4, `position saves are batched (${state.positionPuts.length})`);

// New entries are picked up by the background check.
state.articles.push(plain(3300), article(3301, 'later'));
await page.clock.fastForward(2 * 60_000 + 1000);
await page.waitForSelector('#timeline article[data-id="3301"]');
assert.ok(await page.$('#timeline article[data-id="3300"]'));

// More checks with nothing new add nothing: no entry ever shows twice.
await page.click('#check-new');
await page.clock.fastForward(2 * 60_000 + 1000);
await page.click('#check-new');
await page.waitForTimeout(300);
const all = await ids();
assert.equal(new Set(all).size, all.length, `no duplicates on the page (${all.length} entries)`);

// A failing check shows Retry, and retries cleanly.
state.failTimeline = true;
await page.click('#check-new');
await page.waitForSelector('#retry:not([hidden])');
state.failTimeline = false;
await page.click('#retry');
await page.waitForSelector('#retry', { state: 'hidden' });

// The access token is refreshed before it runs out (the refresh token
// rotates), and requests carry the new one.
const refreshesBefore = state.refreshes;
await page.clock.fastForward(600_000);
await page.click('#check-new');
for (let i = 0; i < 40 && state.refreshes === refreshesBefore; i++) await page.waitForTimeout(50);
assert.equal(state.refreshes, refreshesBefore + 1, 'one refresh');

// Diagnostics: no tokens or post text.
await page.click('#menu');
assert.match(await page.textContent('#signed-in-as'), /Alex/);
await page.click('#copy-diagnostics');
const report = await page.evaluate(() => navigator.clipboard.readText());
assert.match(report, /^Reader diagnostics/);
assert.ok(!/acc\d|ref\d/.test(report), 'no tokens in the report');
assert.ok(!report.includes('Summary of') && !report.includes('Post number'), 'no article or post text in the report');
// Start-up timing and memory, without the sign-in return's query string.
// (This page's fake clock hides the browser's timings: see "a slow network".)
assert.match(report, / boot sinceOriginMs=\d+ origin=[\d:.]+ nav=\w+ sw=\w+ visibility=visible nodes=\d+ /);
assert.match(report, / ready screen=login sinceOriginMs=\d+ nodes=\d+ cards=0 /, 'the sign-in screen counts as ready');
assert.match(report, / ready screen=reader sinceOriginMs=\d+ nodes=\d+ cards=\d+ /);
assert.match(report, /^memory: \d+ DOM nodes, \d+ cards, \d+ images, \d+ log entries, localStorage \d+ KB$/m);
assert.match(report, /^heap: heap size not measurable here \(iOS Safari/m);
assert.ok(!report.includes('the-code') && !/[?&](code|state)=/.test(report), 'no sign-in code in the report');
// Send diagnostics: the same report, to the server, and the id it answers with.
await page.click('#send-diagnostics');
await page.waitForSelector('#diagnostics-sent:not([hidden])');
assert.match(await page.textContent('#diagnostics-sent'), /^Sent \(id 0a1b2c, \d\d:\d\d\)\. Tell the majordomo "sent diagnostics 0a1b2c"\.$/);
assert.match(state.diagnostics, /^Reader diagnostics\n/);
assert.match(state.diagnostics, / diagnostics-copied\n.* diagnostics-sent$/s);
state.failDiagnostics = true;
await page.click('#send-diagnostics');
await page.waitForFunction(() => document.querySelector('#diagnostics-sent').textContent.startsWith("Couldn't send"));
assert.match(await page.textContent('#diagnostics-sent'), /Save as a file instead\.$/);
state.failDiagnostics = false;
// Save as a file: the share sheet with a .txt file where files can be shared...
await page.evaluate(() => {
  navigator.canShare = (data) => !!data.files;
  navigator.share = async (data) => {
    const [f] = data.files;
    window.shared = { name: f.name, type: f.type, text: await f.text() };
  };
});
await page.click('#save-diagnostics');
await page.waitForFunction(() => window.shared);
const shared = await page.evaluate(() => window.shared);
assert.match(shared.name, /^curator-diagnostics-\d{8}-\d{4}\.txt$/);
assert.equal(shared.type, 'text/plain');
assert.match(shared.text, /^Reader diagnostics\n[^]* diagnostics-saved$/);
// ...and a download where they can't.
await page.evaluate(() => { navigator.canShare = () => false; });
const [download] = await Promise.all([page.waitForEvent('download'), page.click('#save-diagnostics')]);
assert.match(download.suggestedFilename(), /^curator-diagnostics-\d{8}-\d{4}\.txt$/);
assert.match(await readFile(await download.path(), 'utf8'), /^Reader diagnostics\n/);
await page.click('#settings-close');

// Reload: picks up where we were, read entries above; the two that arrived
// in the background check (not scrolled past yet) are still unread.
await page.reload();
await page.waitForSelector('#end.caught-up');
assert.deepEqual(await unreadIds(), ['3300', '3301']);
assert.ok(await page.$('article[data-id="3201"].read'), 'what was read stays read');
await ctx.close();

// ---------------------------------------------------------------- how the curator sees you
{
  const session = signedIn();
  const c = await newContext();
  await c.addInitScript(([s]) => localStorage.setItem('reader.session', JSON.stringify(s)), [session]);
  const p = await c.newPage();
  await p.goto(APP);
  await p.waitForSelector('#timeline article');
  await p.click('#menu');
  // Settings: the feed address, Mastodon, the agent token, the readers list.
  assert.equal(await p.inputValue('#feed-url'), 'https://curator.example/f/secret/feed.json');
  assert.match(await p.textContent('#mastodon-info'), /Connected to mastodon\.au/);
  assert.equal(await p.isVisible('#mastodon-disconnect'), true);
  await p.click('#agent-token');
  await p.waitForSelector('#agent-token-value:not([hidden])');
  assert.equal(await p.inputValue('#agent-token-value'), 'agent-token-1', 'the token is shown once');
  await p.waitForSelector('#admin-readers li');
  assert.match(await p.textContent('#admin-readers'), /Alex \(alex\), admin: profile v2, 3 votes/);
  // The profile, its versions and what changed.
  await p.click('#open-profile');
  await p.waitForSelector('#profile-body .md');
  assert.match(await p.textContent('#profile-body .md'), /Electronics: KiCad/);
  assert.equal(await p.$eval('#profile-body .md strong', (n) => n.textContent), 'Homelab', 'bold rendered, as text');
  await p.click('#profile-body .versions li:first-child button');
  await p.waitForSelector('#profile-body .versions pre.diff .add');
  assert.match(await p.textContent('#profile-body .versions pre.diff .add'), /\+ - \*\*Electronics\*\*: KiCad/);
  // Editing saves a new version.
  await p.click('#profile-body button:text("Edit")');
  await p.fill('#edit-profile_md', '# Profile of Alex\n\n- **Birds**\n');
  await p.fill('#edit-summary', 'Added birds');
  await p.click('#profile-body button:text("Save as a new version")');
  await p.waitForFunction(() => /Birds/.test(document.querySelector('#profile-body .md')?.textContent || ''));
  assert.equal(state.profileVersions.at(-1).summary, 'Added birds');
  assert.match(await p.textContent('#profile-body .versions li:first-child'), /Edited by you/);
  await p.goBack();
  await p.waitForSelector('#profile', { state: 'hidden' });
  // Connecting Mastodon goes to the server to approve.
  state.mastodon = null;
  await p.reload();
  await p.waitForSelector('#reader:not([hidden])');
  await p.click('#menu');
  assert.equal(await p.isVisible('#mastodon-connect'), true);
  await p.route('https://m.example/**', (r) => r.fulfill({ contentType: 'text/html', body: '<p>approve?</p>' }));
  await p.fill('#mastodon-server', 'm.example');
  await Promise.all([p.waitForURL(/m\.example\/oauth\/authorize/), p.click('#mastodon-go')]);
  // Without Mastodon the timeline still loads.
  await p.goto(APP);
  await p.waitForSelector('#timeline article');
  state.mastodon = 'mastodon.au';
  await c.close();
}

// ---------------------------------------------------------------- a new reader
// First visit: the interview, then the feed.
{
  state.onboarded = false;
  const session = signedIn();
  const c = await newContext();
  await c.addInitScript(([s]) => localStorage.setItem('reader.session', JSON.stringify(s)), [session]);
  const p = await c.newPage();
  await p.goto(APP);
  await p.waitForSelector('#onboarding:not([hidden])');
  assert.equal(await p.isVisible('#reader'), false);
  await p.fill('#ob-about', 'A gardener');
  await p.fill('#ob-interests', 'Native plants, astronomy');
  await p.fill('#ob-dislikes', 'Sport');
  await p.selectOption('#ob-volume', 'About 20');
  await Promise.all([p.waitForEvent('load'), p.click('#onboarding-form button[type="submit"]')]);
  await p.waitForSelector('#reader:not([hidden])');
  assert.equal(state.onboardingAnswers.interests, 'Native plants, astronomy');
  assert.equal(state.onboardingAnswers.volume, 'About 20');
  await c.close();
}

// ---------------------------------------------------------------- another device
// A second device behind the server's position picks up the server's.
{
  const session = signedIn();
  const c = await newContext();
  await c.addInitScript(([s]) => {
    if (sessionStorage.getItem('seeded')) return;
    sessionStorage.setItem('seeded', '1');
    localStorage.setItem('reader.session', JSON.stringify(s));
    localStorage.setItem('reader.pos.alex', JSON.stringify('3002'));
  }, [session]);
  const serverPos = state.position;
  const p = await c.newPage();
  await p.goto(APP);
  await p.waitForSelector('#end.caught-up');
  const unread = await p.$$eval('#timeline article:not(.read)', (a) => a.map((n) => n.dataset.id));
  assert.ok(unread.every((id) => BigInt(id) > BigInt(serverPos)), `starts from the furthest position, the server's (${serverPos}): ${unread}`);
  // Mark everything read: the server jumps to the newest entry.
  state.articles.push(plain(3400));
  await p.click('#menu');
  p.once('dialog', (d) => d.accept());
  await Promise.all([p.waitForEvent('load'), p.click('#mark-all')]);
  assert.deepEqual(state.positionPuts.at(-1), { latest: true });
  assert.equal(state.position, '3400');
  await p.waitForSelector('#end.caught-up');
  assert.equal(await p.textContent('#count'), '0 unread');
  // Signing out returns to the sign-in page.
  await p.click('#menu');
  p.once('dialog', (d) => d.accept());
  await Promise.all([p.waitForEvent('load'), p.click('#logout')]);
  await p.waitForSelector('#login:not([hidden])');
  await c.close();
}

// A revoked session (the refresh token no longer works) goes back to sign-in.
{
  const c = await newContext();
  await c.addInitScript(() => localStorage.setItem('reader.session', JSON.stringify({ access: 'stale', refresh: 'dead', expires: 0 })));
  const p = await c.newPage();
  await p.goto(APP);
  await p.waitForSelector('#login:not([hidden])');
  await c.close();
}

// ---------------------------------------------------------------- iOS
// Regression: on iOS, scroll corrections made while a flick is gliding can be
// dropped. The app used to remove old read entries from the top while you
// read and correct the scroll; when iOS dropped the correction, dozens of
// unseen entries were marked read in one go. Simulate that by dropping every
// scrollBy: reading must still advance only a few entries per small scroll.
{
  state.articles = plains(1000, 120);
  state.position = '1000';
  const session = signedIn();
  const c = await newContext();
  await c.addInitScript(([s]) => {
    if (!sessionStorage.getItem('seeded')) {
      sessionStorage.setItem('seeded', '1');
      localStorage.setItem('reader.session', JSON.stringify(s));
    }
    Element.prototype.scrollBy = () => {};
  }, [session]);
  const p = await c.newPage();
  await p.goto(APP);
  await p.waitForSelector('#timeline article:not(.read)');
  const readPos = () => p.evaluate(() => Number(JSON.parse(localStorage.getItem('reader.pos.alex')) || 1000));
  let prev = await readPos();
  for (let i = 0; i < 60; i++) {
    await p.mouse.move(200, 400);
    await p.mouse.wheel(0, 300);
    await p.waitForTimeout(80);
    const now = await readPos();
    // Reaching the "caught up" card marks the last few entries above it read, by design.
    const atEnd = now === 1119;
    // A slow machine can merge two scroll steps (~4 short posts); the bug
    // this guards against marked 20-44 at once.
    assert.ok(now - prev <= 8 || atEnd, `read position jumped ${now - prev} entries in one small scroll (${prev} -> ${now})`);
    prev = now;
  }
  assert.ok(prev > 1040, `reading advanced normally (to ${prev})`);
  await c.close();
}

// iOS scrolls the page to the top when the status bar is tapped (easy to
// hit holding the phone by its top edge). The feed scrolls in its own pane,
// so the page has nowhere to go. The arrow in the bar goes back to the first
// unread entry.
{
  state.articles = plains(1000, 120);
  state.position = '1040';
  const session = signedIn();
  const c = await newContext();
  await c.addInitScript(([s]) => localStorage.setItem('reader.session', JSON.stringify(s)), [session]);
  const p = await c.newPage();
  await p.goto(APP);
  await p.waitForSelector('#timeline article:not(.read)');
  await p.waitForTimeout(300);
  const topEntry = () => p.evaluate(() => {
    const bar = document.querySelector('#bar').getBoundingClientRect().bottom;
    return [...document.querySelectorAll('#timeline article')].find((n) => n.getBoundingClientRect().bottom > bar + 4)?.dataset.id;
  });
  const before = await topEntry();
  assert.equal(before, '1041', 'opens at the first unread entry');
  assert.ok(await p.evaluate(() => document.querySelector('#pane').scrollTop > 0), 'the feed scrolls in its pane');
  await p.evaluate(() => window.scrollTo(0, 0)); // what the status-bar tap does
  await p.waitForTimeout(200);
  assert.equal(await topEntry(), before, 'scrolling the page leaves the feed where it was');

  // Read a few, wander back up, then the arrow returns to the first unread.
  for (let i = 0; i < 6; i++) {
    await p.mouse.move(200, 400);
    await p.mouse.wheel(0, 400);
    await p.waitForTimeout(60);
  }
  await p.waitForTimeout(300);
  const firstUnread = await p.evaluate(() => document.querySelector('#timeline article:not(.read)').dataset.id);
  await p.evaluate(() => (document.querySelector('#pane').scrollTop = 0));
  await p.waitForTimeout(1500); // older entries load above and the page settles
  await p.click('#refresh');
  await p.waitForFunction(() => { // until the smooth scroll stops
    const st = document.querySelector('#pane').scrollTop;
    const still = st === window.lastSt;
    window.lastSt = st;
    return still;
  }, null, { polling: 250 });
  assert.equal(await topEntry(), firstUnread, 'the arrow goes to where I am up to');
  await c.close();
}

// iOS home-screen app: by default links open normally (the in-app viewer).
// With "Open links in Safari" on, they go through x-safari-https://, falling
// back to a normal open if nothing takes over (as here: Chromium doesn't
// know the scheme).
{
  const session = signedIn();
  const ios = await newContext();
  await ios.addInitScript(([s]) => {
    Object.defineProperty(Navigator.prototype, 'standalone', { get: () => true });
    localStorage.setItem('reader.session', JSON.stringify(s));
    window.opened = [];
    window.open = (url) => window.opened.push(url);
  }, [session]);
  const ip = await ios.newPage();
  await ip.goto(APP);
  const link = '#timeline article .curated-summary a';
  await ip.waitForSelector(link);
  const href = await ip.getAttribute(link, 'href');
  assert.equal(await ip.evaluate(async () => (await import('./js/render.js')).safariUrl('https://example.com/a?b=1')), 'x-safari-https://example.com/a?b=1');
  await ip.click('#menu');
  assert.equal(await ip.isVisible('#safari-row'), true, 'setting shown on iOS');
  assert.equal(await ip.isChecked('#links-in-safari'), false, 'off by default');
  await ip.click('#settings-close');
  const defaultOpen = ip.waitForEvent('popup');
  await ip.click(link);
  await (await defaultOpen).close(); // a plain new-window open, not intercepted
  assert.deepEqual(await ip.evaluate(() => window.opened), []);
  await ip.click('#menu');
  await ip.check('#links-in-safari');
  await ip.click('#settings-close');
  let popup = false;
  ip.on('popup', () => (popup = true));
  await ip.click(link);
  await ip.waitForTimeout(300);
  assert.deepEqual(await ip.evaluate(() => window.opened), [], 'not opened in the in-app viewer straight away');
  await ip.waitForFunction(() => window.opened.length === 1, null, { timeout: 3000 });
  assert.equal(await ip.evaluate(() => window.opened[0]), href, 'falls back when Safari does not take over');
  assert.equal(popup, false);
  await ios.close();
}

// ---------------------------------------------------------------- suggested sources
{
  const ev = { per_day: 4.2, hit_rate: 0.4, novelty: 0.8, samples: [{ title: 'A sample story', url: 'https://news.example/s' }] };
  state.suggestions = [
    { id: 1, kind: 'rss', value: 'https://good.example/feed', name: 'Good News', why: 'covered 3 stories you liked', evidence: ev, status: 'new' },
    { id: 2, kind: 'mastodon_account', value: 'sam@social.example', name: 'Sam', why: 'you liked 2 of their posts', evidence: ev, status: 'new' },
    { id: 3, kind: 'rss', value: 'https://trial.example/rss', name: 'Trial Times', why: 'web search', status: 'review',
      evidence: { items: 9, liked: 3, opened: 2, disliked: 1 } },
  ];
  const sc = await newContext();
  await sc.addInitScript(([s]) => localStorage.setItem('reader.session', JSON.stringify(s)), [signedIn()]);
  const sp = await sc.newPage();
  sp.on('pageerror', (e) => console.error('pageerror', e));
  await sp.goto(APP);
  await sp.waitForSelector('#suggest-bar:not([hidden])');
  assert.equal(await sp.textContent('#suggest-bar .badge'), '3');
  assert.match(await sp.getAttribute('#suggest-bar', 'title'), /3 new source suggestions/);
  // In the header, so it's in view wherever the timeline opens.
  assert.ok(await sp.evaluate(() => { const r = document.querySelector('#suggest-bar').getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; }));
  await sp.click('#suggest-bar');
  await sp.waitForSelector('#suggestions .suggestion');
  const cards = () => sp.$$eval('#suggestions .suggestion', (a) => a.map((n) => n.textContent));
  let text = await cards();
  assert.match(text[0], /Good News.*covered 3 stories.*About 4\.2 a day · 40% would make your feed/s);
  assert.match(text[1], /@sam@social\.example on Mastodon/);
  assert.match(text[2], /Trial over.*you liked 3, opened 2, disliked 1.*Keep it.*Drop it/s);
  await sp.click('.suggestion[data-id="2"] button:has-text("Try for a week")');
  await sp.waitForFunction(() => document.querySelectorAll('#suggestions .suggestion').length === 2);
  assert.match(await sp.textContent('#suggestions'), /Trying now.*@sam@social\.example on Mastodon|Trying now.*Sam/s);
  await sp.click('.suggestion[data-id="1"] button:has-text("Not interested")');
  await sp.waitForFunction(() => document.querySelectorAll('#suggestions .suggestion').length === 1);
  await sp.click('.suggestion[data-id="3"] button:has-text("Keep it")');
  await sp.waitForFunction(() => !document.querySelector('#suggestions .suggestion'));
  assert.match(await sp.textContent('#suggestions'), /Nothing new this week/);
  assert.deepEqual(state.suggestions.map((x) => x.status), ['dismissed', 'trial', 'accepted']);
  await sp.goBack();
  await sp.waitForFunction(() => document.querySelector('#suggest-bar').hidden);
  // A story from a source on trial says so.
  assert.match(await sp.evaluate(async () => (await import('./js/render.js')).renderCurated(
    { id: '1', item: 'i', url: 'https://news.example/t', title: 'T', summary: '', source: 'rss:Trial Times', lane: 'maybe', trial: 'Trial Times', also: [] }, {}).textContent),
  /Trying out Trial Times/);
  await sc.close();
  state.suggestions = [];
}

// ---------------------------------------------------------------- updates
// A new deploy is noticed when the app comes back to the foreground: a
// Reload bar while something is open, a straight reload otherwise.
{
  const session = signedIn();
  const upd = await newContext();
  let deployed = 'v1';
  await upd.route('**/version.json', (r) => r.fulfill({ contentType: 'application/json', body: JSON.stringify({ version: deployed, built: '2026-10-02T10:00:00Z' }) }));
  await upd.addInitScript(([s]) => localStorage.setItem('reader.session', JSON.stringify(s)), [session]);
  const up = await upd.newPage();
  await up.goto(APP);
  await up.waitForSelector('#timeline article');
  await up.click('#open-bookmarks');
  deployed = 'v2';
  await up.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await up.waitForSelector('#update-bar:not([hidden])');
  await up.goBack();
  await up.waitForSelector('#bookmarks', { state: 'hidden' });
  await up.evaluate(() => {
    window.stillOldPage = true;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await up.waitForFunction(() => !window.stillOldPage && document.querySelector('#timeline article'));
  await up.waitForTimeout(500);
  assert.equal(await up.isVisible('#update-bar'), false, 'no reload loop after updating');
  await up.click('#menu');
  assert.match(await up.textContent('#app-version'), /^Version v2 · .*2026/);
  await up.click('#check-update');
  await up.waitForFunction(() => /up to date/.test(document.querySelector('#app-version').textContent));
  await upd.close();
}

// ---------------------------------------------------------------- the service worker
// The shell as the curator serves it (curator/shell.py: hashed names, the
// version written into sw.js), from a server of our own, since Playwright's
// routes don't see what a service worker fetches. Each `deploy` builds a
// changed copy of web/ the way the curator does at start-up.
{
  const root = new URL('..', import.meta.url).pathname;
  const repo = join(root, '..');
  const python = process.env.CURATOR_PYTHON || join(repo, '.venv', 'bin', 'python');
  const work = await mkdtemp(join(tmpdir(), 'reader-shell-'));
  const out = join(work, 'out');
  const types = { html: 'text/html', js: 'text/javascript', css: 'text/css', json: 'application/json', webmanifest: 'application/manifest+json', svg: 'image/svg+xml', png: 'image/png' };
  let n = 0;
  // Builds web/ with `edits` (path → (text) => text) applied; returns the version id.
  const deploy = async (edits = {}) => {
    const src = join(work, `web${++n}`);
    await cp(root, src, { recursive: true, filter: (p) => !/node_modules|\/test(\/|$)/.test(p.slice(root.length)) });
    for (const [path, edit] of Object.entries(edits)) await writeFile(join(src, path), edit(await readFile(join(src, path), 'utf8')));
    await rm(out, { recursive: true, force: true });
    const built = spawnSync(python, ['-m', 'curator.shell', src, out], { cwd: repo, encoding: 'utf8' });
    assert.equal(built.status, 0, built.stderr);
    return built.stdout.trim();
  };
  const files = async () => JSON.parse((await readFile(join(out, 'sw.js'), 'utf8')).match(/const FILES = (\[.*\]);/)[1]);

  let shellDelay = 0;
  let failing = null; // a path that answers 500
  let seeding = false; // serving as before hashing: the v4 worker and a stale api.js
  const staleApi = (await readFile(join(root, 'js/api.js'), 'utf8')).replace('export function setLogger', 'function setLogger').replace('export async function timedFetch', 'async function timedFetch');
  const server = http.createServer(async (req, res) => {
    const path = new URL(req.url, 'http://x').pathname;
    if (path === '/config.json') return res.end(JSON.stringify({ authority: ISSUER, client_id: 'curator' }));
    if (shellDelay && path !== '/sw.js') await new Promise((r) => setTimeout(r, shellDelay));
    if (path === failing) return res.writeHead(500).end();
    const type = types[path.split('.').pop()] || 'text/html';
    if (seeding) {
      // As the phone saw it: no Cache-Control, so caches may keep a copy for years.
      if (path === '/seed') return res.writeHead(200, { 'Content-Type': 'text/html' }).end('<script>navigator.serviceWorker.register("./sw.js")</script>');
      if (path === '/sw.js') return res.writeHead(200, { 'Content-Type': type }).end(await readFile(join(root, 'test/sw-v4.js')));
      if (path === '/js/api.js') return res.writeHead(200, { 'Content-Type': type, 'Last-Modified': new Date(0).toUTCString() }).end(staleApi);
    }
    try {
      const body = await readFile(join(seeding ? root : out, path === '/' ? 'index.html' : path));
      const cache = /\.[0-9a-f]{10}\.\w+$/.test(path) ? 'public, max-age=31536000, immutable' : 'no-cache';
      res.writeHead(200, { 'Content-Type': type, 'Cache-Control': seeding ? 'max-age=31536000' : cache }).end(body);
    } catch {
      res.writeHead(404).end();
    }
  });
  await new Promise((r) => server.listen(8125, r));
  const SW_APP = 'http://localhost:8125/';
  const session = signedIn();
  const sc = await browser.newContext({ viewport: { width: 390, height: 800 }, serviceWorkers: 'allow', permissions: ['clipboard-read', 'clipboard-write'] });
  await fakes(sc);
  await sc.addInitScript(([s]) => localStorage.setItem('reader.session', JSON.stringify(s)), [session]);
  const sp = await sc.newPage();
  const cacheNames = () => sp.evaluate(() => caches.keys());
  // Where the service worker stands, as the page sees it (every version's
  // script is sw.js, so states tell them apart, not URLs).
  const swState = () => sp.evaluate(async () => {
    const reg = await navigator.serviceWorker.getRegistration();
    return {
      installing: reg?.installing?.state, waiting: reg?.waiting?.state, active: reg?.active?.state,
      controller: navigator.serviceWorker.controller?.state, caches: await caches.keys(),
    };
  });
  // Chromium's own view of the versions (versionId → status), which holds
  // while no page of the app is open.
  const cdp = await sc.newCDPSession(sp);
  const versions = new Map();
  cdp.on('ServiceWorker.workerVersionUpdated', ({ versions: vs }) => vs.forEach((v) => versions.set(v.versionId, v.status)));
  await cdp.send('ServiceWorker.enable');
  // Polls `test` until it holds; `ms` is a ceiling, not a delay. A failure says
  // how long it waited and where the service worker stood.
  const until = async (what, test, ms = 30000, state = swState) => {
    const t0 = Date.now();
    while (!(await test())) {
      if (Date.now() - t0 > ms) assert.fail(`${what}: not after ${Date.now() - t0} ms; service worker ${JSON.stringify(await state())}`);
      await sp.waitForTimeout(100);
    }
  };
  // A new version taking over: installed while this page runs, in control from
  // the next start, the other versions' caches gone. The switch is made with
  // the app closed, as on the phone, because Chromium races it against the
  // page (#24). It activates a skip-waiting worker by first stopping the old
  // one; when the page's requests start the old one again at that moment, the
  // new one stays waiting for as long as the page is open (half of the first
  // runs). And a reload in that state can lose its navigation as the old
  // worker goes. So: wait for the install, leave the page, wait for Chromium
  // to make the new version the active one, then open the app again.
  const takesOver = async (version, what) => {
    const cache = `mastorss-${version} ${SW_APP}`;
    await until(`${what}: the new version installs`, async () => {
      const s = await swState();
      return !s.installing && s.caches.includes(cache);
    });
    await sp.goto('about:blank');
    await until(`${what}: the new version activates with the app closed`, async () => {
      const statuses = [...versions.values()];
      return statuses.every((s) => s === 'activated' || s === 'redundant') && statuses.filter((s) => s === 'activated').length === 1;
    }, 30000, async () => Object.fromEntries(versions));
    await sp.goto(SW_APP);
    await sp.waitForSelector('#timeline article');
    await until(what, async () => {
      const s = await swState();
      const kept = s.caches.filter((k) => k.startsWith('mastorss-') && k.endsWith(` ${SW_APP}`) && !k.startsWith('mastorss-swlog '));
      return s.controller === 'activated' && !s.waiting && !s.installing && kept.length === 1 && kept[0] === cache;
    });
  };
  // Every file of the version, and the page, in its cache.
  const whole = async (version, names) => sp.evaluate(async ([v, names]) => {
    const c = await caches.open(`mastorss-${v} ${new URL('./', location.href).href}`);
    const have = new Set((await c.keys()).map((r) => r.url));
    return [new URL('./', location.href).href, ...names.map((f) => new URL(f, location.href).href)].every((u) => have.has(u)) && have.size === names.length + 1;
  }, [version, names]);

  // (a) The phone's state (#20): the old v4 worker, and an api.js from before
  // #9 in both its cache and the HTTP cache. The new app.js imports what that
  // api.js lacks, but under hashed names no cache has, so it still boots, and
  // the new worker drops v4.
  seeding = true;
  await sp.goto(`${SW_APP}seed`);
  await sp.waitForFunction(() => navigator.serviceWorker.controller?.state === 'activated');
  await sp.evaluate(() => fetch('js/api.js'));
  assert.ok((await cacheNames()).includes('mastorss-v4 http://localhost:8125/'));
  assert.doesNotMatch(await sp.evaluate(async () => (await (await caches.match('js/api.js')).text())), /export async function timedFetch/, 'v4 holds the stale api.js');
  seeding = false;
  const v1 = await deploy();
  await sp.goto(SW_APP);
  await sp.waitForSelector('#timeline article');
  await takesOver(v1, 'the new worker takes over and drops v4');
  assert.ok(await whole(v1, await files()), 'the new version is cached whole');

  // (b) A new version between two loads: the second load runs the new code,
  // and the cache holds the new version alone.
  const v2 = await deploy({ 'js/render.js': (t) => `${t}\nglobalThis.shellMark = 'v2';\n` });
  const v2files = await files();
  await sp.reload();
  await sp.waitForSelector('#timeline article');
  assert.equal(await sp.evaluate(() => globalThis.shellMark), 'v2', 'the new render.js runs');
  await takesOver(v2, 'v2 replaces v1');
  assert.ok(await whole(v2, v2files), 'v2 is cached whole');
  assert.equal(await sp.evaluate(() => globalThis.shellMark), 'v2');

  // A start on a hung connection shows the reader from this version's cache
  // after a short wait instead of keeping the spinner up, and says so in the log.
  shellDelay = 8000; // as good as hung
  const t0 = Date.now();
  await sp.reload({ waitUntil: 'commit' });
  await sp.waitForSelector('#timeline article', { timeout: 6000 });
  const took = Date.now() - t0;
  assert.ok(took < 3500, `the reader shows from the cache within ~2 s on a hung connection (took ${took} ms)`);
  await sp.click('#menu');
  await sp.click('#copy-diagnostics');
  let slowReport = await sp.evaluate(() => navigator.clipboard.readText());
  for (let i = 0; i < 20 && !/from=timeout/.test(slowReport); i++) {
    await sp.waitForTimeout(250);
    await sp.click('#copy-diagnostics');
    slowReport = await sp.evaluate(() => navigator.clipboard.readText());
  }
  assert.match(slowReport, / sw-fetch path=\/ at=[\d:.]+ sinceOriginMs=-?\d+ ms=1\d\d\d from=timeout/, 'the page timed out, from the cache');
  assert.match(slowReport, / ready screen=reader sinceOriginMs=\d+ /);
  assert.match(slowReport, / boot sinceOriginMs=\d+ origin=[\d:.]+ nav=reload sw=activated /);
  assert.match(slowReport, / nav workerStart=\d+ fetchStart=\d+ .*responseEnd=\d+ domInteractive=\d+ transferSize=0 /, 'the page came from the service worker');
  assert.match(slowReport, / res why=\w+ n=\d+ all=.*\/js\/app\.[0-9a-f]{10}\.js@\d+\+\d+ 0B/, 'the modules from the cache');
  assert.match(slowReport, /\/api\/me@\d+\+\d+/, 'API calls too, by path');
  assert.match(slowReport, /^heap: \d+ MB \(performance\.memory\)$/m, 'Chromium has performance.memory');
  assert.match(slowReport, /^serviceWorker: activated$/m);
  shellDelay = 0;
  await sp.keyboard.press('Escape');

  // (d) A new version whose install fails partway (one file answers 500):
  // the worker before keeps its version whole and keeps serving it.
  const v3 = await deploy({ 'icons/icon-512.png': (t) => `${t}x`, 'js/render.js': (t) => `${t}\nglobalThis.shellMark = 'v3';\n` });
  failing = '/' + (await files()).find((f) => f.startsWith('icons/icon-512.'));
  await sp.reload();
  await sp.waitForSelector('#timeline article');
  await sp.evaluate(async () => (await navigator.serviceWorker.getRegistration()).update().catch(() => {}));
  await until('the failed install is given up', () => sp.evaluate(async () => {
    const reg = await navigator.serviceWorker.getRegistration();
    return !reg.installing && !reg.waiting;
  }));
  const names = await cacheNames();
  assert.ok(!names.some((k) => k.startsWith(`mastorss-${v3}`)), 'nothing of the failed version is kept');
  assert.ok(await whole(v2, v2files), 'v2 is still whole');
  shellDelay = 8000;
  await sp.reload({ waitUntil: 'commit' });
  await sp.waitForSelector('#timeline article', { timeout: 6000 });
  assert.equal(await sp.evaluate(() => globalThis.shellMark), 'v2', 'from the cache, all of v2');
  shellDelay = 0;
  failing = null;

  // (c) The watchdog: an app.js that can't link shows a way out instead of a
  // spinner, and Reset and reload boots once the files are right again.
  await deploy({ 'js/api.js': (t) => t.replace('export function setLogger', 'function setLogger') });
  await sp.reload();
  await sp.waitForSelector('#boot.failed', { timeout: 9000 });
  assert.match(await sp.textContent('#boot'), /Couldn't start the reader/);
  const v5 = await deploy();
  await sp.click('#boot button');
  await sp.waitForSelector('#timeline article');
  await until('a fresh worker for the fixed version', async () => (await cacheNames()).includes(`mastorss-${v5} http://localhost:8125/`));
  await sc.close();
  server.close();
  await rm(work, { recursive: true, force: true });
}

// ---------------------------------------------------------------- staying signed in
// A deploy noticed while the access token is being refreshed: the reload
// waits for the refresh, so the new refresh token isn't lost.
{
  const stale = { ...signedIn(), expires: Date.now() - 1000 }; // access token expired
  const rc = await newContext();
  let deployed = 'v1';
  await rc.route('**/version.json', (r) => r.fulfill({ contentType: 'application/json', body: JSON.stringify({ version: deployed }) }));
  await rc.addInitScript(([s]) => { if (!sessionStorage.getItem('seeded')) { localStorage.setItem('reader.session', JSON.stringify(s)); sessionStorage.setItem('seeded', '1'); } }, [stale]);
  const rp = await rc.newPage();
  await rp.goto(APP);
  await rp.waitForSelector('#timeline article');
  await rp.evaluate(() => {
    const s = JSON.parse(localStorage.getItem('reader.session'));
    localStorage.setItem('reader.session', JSON.stringify({ ...s, expires: Date.now() - 1000 }));
  });
  state.tokenDelay = 800;
  deployed = 'v2';
  const before = state.refreshes;
  await rp.evaluate(async () => {
    (await import('./js/api.js')).accessToken().catch(() => {}); // a refresh in flight, as when coming back to the app
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await rp.waitForTimeout(2500);
  state.tokenDelay = 0;
  await rp.waitForSelector('#reader:not([hidden])');
  assert.equal(await rp.isVisible('#login'), false, 'still signed in after reloading for a deploy mid-refresh');
  assert.ok(state.refreshes > before);
  // Sign-in unreachable at start-up (a restart, a blip): try again, don't ask to sign in.
  await rp.evaluate(() => {
    const s = JSON.parse(localStorage.getItem('reader.session'));
    localStorage.setItem('reader.session', JSON.stringify({ ...s, expires: Date.now() - 1000 }));
  });
  state.tokenDown = true;
  await rp.reload();
  await rp.waitForTimeout(1000);
  assert.equal(await rp.isVisible('#login'), false, 'no sign-in screen for a network blip');
  state.tokenDown = false;
  await rp.waitForSelector('#timeline article', { timeout: 8000 });
  await rc.close();
}

// ---------------------------------------------------------------- a dead connection
// A request that gets no answer (a kept-alive connection that died while the
// phone slept) is given up on after a timeout, shortened here to 1 s. A read
// is sent again once; if that fails too, the app says it couldn't reach the
// server and offers Retry, instead of a spinner that never ends. A write is
// never sent twice.
{
  state.articles = plains(1000, 10);
  state.position = '1005';
  const stale = { ...signedIn(), expires: Date.now() - 1000 }; // the night's expired token
  const dc = await newContext();
  await dc.addInitScript(([s]) => {
    window.__readerTimeoutMs = 1000;
    if (sessionStorage.getItem('seeded')) return;
    sessionStorage.setItem('seeded', '1');
    localStorage.setItem('reader.session', JSON.stringify(s));
  }, [stale]);
  const dp = await dc.newPage();
  dp.on('pageerror', (e) => console.error('pageerror', e));
  await dp.goto(APP);
  await dp.waitForSelector('#end.caught-up');
  const spinning = () => dp.evaluate(() => !!document.querySelector('#end-status .spinner'));
  const report = async () => {
    await dp.click('#menu');
    await dp.click('#copy-diagnostics');
    const text = await dp.evaluate(() => navigator.clipboard.readText());
    await dp.click('#settings-close');
    return text;
  };

  // One stalled request: the check goes through on the retry.
  state.articles.push(plain(1100));
  state.timelineStalls = 1;
  let t0 = Date.now();
  await dp.click('#check-new');
  await dp.waitForSelector('#timeline article[data-id="1100"]', { timeout: 5000 });
  let took = Date.now() - t0;
  assert.ok(took < 2500, `a stalled check is retried after the timeout (took ${took} ms)`);
  await dp.waitForFunction(() => !document.querySelector('#end-status .spinner'), null, { timeout: 2000 });
  assert.equal(await dp.isVisible('#retry'), false);
  let log = await report();
  assert.match(log, / api method=GET path=\/api\/timeline retry=timeout status=200 ms=1\d\d\d tokenMs=\d+$/m, 'the timeout and the retry are logged');
  assert.match(log, / token-refresh ms=\d+ lockMs=\d+ force=false outcome=ok$/m, 'the token refresh is logged');
  assert.match(log, / api method=GET path=\/api\/me status=200 ms=\d+ tokenMs=\d+$/m, 'every call, with the time spent on the token');
  assert.ok(!/acc\d|ref\d|after=1/.test(log.split('Log (')[1].replace(/ after=\d+/g, '')), 'no tokens or query strings');

  // Stalled every time: "couldn't reach the server" within two timeouts, and Retry works once it's back.
  state.articles.push(plain(1102));
  state.timelineStalls = Infinity;
  t0 = Date.now();
  await dp.click('#check-new');
  await dp.waitForSelector('#retry:not([hidden])', { timeout: 5000 });
  took = Date.now() - t0;
  assert.ok(took < 3000, `gives up after the retry (took ${took} ms)`);
  assert.match(await dp.textContent('#end-status'), /Couldn't reach the server/);
  assert.equal(await spinning(), false, 'no spinner left up');
  assert.match(await report(), / api method=GET path=\/api\/timeline retry=timeout status=timeout ms=\d+ tokenMs=\d+$/m);
  state.timelineStalls = 0;
  await dp.click('#retry');
  await dp.waitForSelector('#timeline article[data-id="1102"]');
  await dp.waitForSelector('#retry', { state: 'hidden' });

  // A vote that gets no answer is sent once, and says so.
  state.voteStalls = true;
  const votesBefore = state.voteCalls;
  let alerted = null;
  dp.once('dialog', (d) => {
    alerted = d.message();
    d.dismiss();
  });
  await dp.click('article[data-id="1102"] button[aria-label="More like this"]');
  await dp.waitForFunction(() => !document.querySelector('article[data-id="1102"] button.vote:disabled'), null, { timeout: 5000 });
  await dp.waitForTimeout(500);
  assert.equal(state.voteCalls, votesBefore + 1, 'a write is never sent twice');
  assert.match(alerted || '', /Couldn't reach the server/);
  assert.equal(await dp.getAttribute('article[data-id="1102"] button[aria-label="More like this"]', 'aria-pressed'), 'false');
  state.voteStalls = false;

  // Across loads: a start on a dead connection shows Retry, not an endless
  // "Loading…", and the log of what happened survives the reload.
  state.timelineStalls = Infinity;
  t0 = Date.now();
  await dp.reload();
  await dp.waitForSelector('#retry:not([hidden])', { timeout: 8000 });
  took = Date.now() - t0;
  assert.ok(took < 6000, `a start on a dead connection gives up (took ${took} ms)`);
  assert.match(await dp.textContent('#end-status'), /Couldn't reach the server/);
  assert.equal(await spinning(), false);
  state.timelineStalls = 0;
  await dp.click('#retry');
  await dp.waitForSelector('#timeline article:not(.read)');
  log = await report();
  assert.match(log, / api method=GET path=\/api\/timeline retry=timeout status=200 /, 'the log from before the reload is kept');
  // And a start where only the first request stalls just works.
  state.timelineStalls = 1;
  await dp.reload();
  await dp.waitForSelector('#end.caught-up', { timeout: 5000 });
  assert.equal(await dp.isVisible('#retry'), false);
  await dc.close();
}

await browser.close();
console.log('e2e ok');
