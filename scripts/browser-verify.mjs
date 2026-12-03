// Manual browser check of the Player's provider-backed search, author and series pages (#865).
// Starts OpenReads and bookdoe from a checkout (TARGET) on a throwaway database with no library
// mounts and no real accounts, against the LIVE Open Library provider, then drives the Player as
// an adult test account. Writes screenshots, raw API responses and summary.md/summary.json to OUT.
//   TARGET=<checkout> OUT=<dir> PYTHON=<bookdoe venv python> OPENREADS_PYTHON=<openreads venv python> node scripts/browser-verify.mjs
// Exit 1 when a gating check (1, 2, 4, 5, 6, 7) fails. Check 7 needs HARDCOVER_API_KEY (never printed). Check 3 is recorded, not gating: Open Library
// has no series data for some authors (#863), so the provider's answer is written down as it is.
import { spawn, spawnSync } from 'child_process';
import crypto from 'crypto';
import fs from 'fs';
import net from 'net';
import os from 'os';
import path from 'path';
import { fileURLToPath } from 'url';
import { chromium, devices } from 'playwright';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const TARGET = path.resolve(process.env.TARGET || path.join(HERE, '..'));
const OUT = path.resolve(process.env.OUT || 'browser-verify-out');
const PY = process.env.PYTHON || 'python';
const OR_PY = process.env.OPENREADS_PYTHON || PY;
const AUTHOR = process.env.VERIFY_AUTHOR || 'Nathan Dylan Goodwin';
const OTHER_AUTHOR = process.env.VERIFY_OTHER_AUTHOR || 'Terry Pratchett';
const SERIES_CANDIDATES = (process.env.VERIFY_SERIES || 'Discworld,Harry Potter,The Hunger Games,The Lord of the Rings').split(',');
const PASSWORD = crypto.randomBytes(18).toString('hex'); // throwaway DB, random per run
const T = 90000; // live provider: be patient

fs.mkdirSync(path.join(OUT, 'api'), { recursive: true });
fs.mkdirSync(path.join(OUT, 'shots'), { recursive: true });
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'bookdoe-verify-'));
const sleep = ms => new Promise(r => setTimeout(r, ms));
const freePort = () => new Promise(res => { const s = net.createServer(); s.listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)); }); });
const procs = [];
const cleanup = () => { for (const p of procs) if (p.exitCode === null) p.kill('SIGTERM'); fs.rmSync(root, { recursive: true, force: true }); };
process.on('SIGINT', () => { cleanup(); process.exit(130); });
process.on('SIGTERM', () => { cleanup(); process.exit(143); });

// results: id -> { name, gating, items: [{ok, msg}] }
const results = new Map();
const NAMES = {
  1: ['Search shows the author in an Authors group', true],
  2: ['Author page lists the bibliography (incl. The Orange Lilies) with owned/requested/missing marks', true],
  3: ['Series page lists books in provider order (recorded as returned)', false],
  4: ['Monitor author and Get whole series work without errors', true],
  5: ['Nothing in the library still shows full provider results', true],
  6: ['Request detail timeline and links render', true],
  7: ['Hardcover: Goodwin series, order, no omnibus rows, one author entry', true],
};
const chk = (id, msg, ok, detail = '') => {
  if (!results.has(id)) results.set(id, { name: NAMES[id][0], gating: NAMES[id][1], items: [] });
  results.get(id).items.push({ ok: !!ok, msg: msg + (ok || !detail ? '' : ` - ${detail}`) });
};
const notes = [];
const save = (name, data) => fs.writeFileSync(path.join(OUT, 'api', name), typeof data === 'string' ? data : JSON.stringify(data, null, 2));
const slug = s => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');

async function waitHealth(url, proc, what) {
  for (let i = 0; i < 300 && proc.exitCode === null; i++) {
    if (await fetch(url).then(r => r.ok, () => false)) return;
    await sleep(200);
  }
  throw new Error(`${what} did not start`);
}

async function main() {
  if (!(process.env.HARDCOVER_API_KEY || '').trim()) {
    chk(7, 'HARDCOVER_API_KEY is set', false, 'missing: add it as the repository Actions secret HARDCOVER_API_KEY (value from Infisical /services)');
    throw new Error('HARDCOVER_API_KEY is not set; check 7 needs openreads to run with the Hardcover key');
  }
  const orPort = await freePort(), port = await freePort();
  const orEnv = { ...process.env, DB_PATH: `${root}/openreads.db` };
  procs.push(spawn(OR_PY, ['-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', String(orPort)], { cwd: path.join(TARGET, 'openreads'), env: orEnv, stdio: ['ignore', 'inherit', 'inherit'] }));
  await waitHealth(`http://127.0.0.1:${orPort}/health`, procs[0], 'openreads');
  const env = {
    PATH: process.env.PATH, HOME: process.env.HOME,
    BOOKDOE_DB_PATH: `${root}/bookdoe.db`, BOOKDOE_DATA_DIR: root, BOOKDOE_BACKUP_DIR: `${root}/backups`, BOOKDOE_COVER_DIR: `${root}/covers`,
    BOOKDOE_AUTH_MODE: 'local', BOOKDOE_SCHEDULER_ENABLED: '0', BOOKDOE_ACQUISITION_ENABLED: '1',
    BOOKDOE_SECRET_KEY: crypto.randomBytes(32).toString('hex'), BOOKDOE_PUBLIC_URL: 'http://127.0.0.1',
    OPENREADS_URL: `http://127.0.0.1:${orPort}`, PYTHONPATH: '.', BROWSER_VERIFY_ROOT: root, BROWSER_VERIFY_PASSWORD: PASSWORD,
  };
  const appDir = path.join(TARGET, 'bookdoe');
  const seed = spawnSync(PY, [path.join(HERE, 'browser-verify-seed.py')], { cwd: appDir, env, encoding: 'utf8' });
  if (seed.status !== 0) { console.error(seed.stdout, seed.stderr); throw new Error('seeding failed'); }
  procs.push(spawn(PY, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)], { cwd: appDir, env, stdio: ['ignore', 'inherit', 'inherit'] }));
  const BASE = `http://127.0.0.1:${port}`;
  await waitHealth(`${BASE}/health`, procs[1], 'bookdoe');
  notes.push(`Target commit: ${spawnSync('git', ['-C', TARGET, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).stdout.trim() || 'unknown'}`);

  const b = await chromium.launch();
  const ctx = await b.newContext({ ...devices['iPhone 13'], viewport: { width: 390, height: 844 } });
  const p = await ctx.newPage();
  p.setDefaultTimeout(T);
  const httpErrors = [], pageErrors = [];
  p.on('pageerror', e => pageErrors.push(String(e)));
  p.on('response', r => { if (r.status() >= 400 && r.url().includes('/api/') && !r.url().endsWith('/auth/me')) httpErrors.push(`${r.status()} ${r.request().method()} ${new URL(r.url()).pathname}`); });
  const shot = n => p.screenshot({ path: path.join(OUT, 'shots', `${n}.png`), fullPage: true });
  // Screenshot the page, dump its text and the open modal/overlay state, and print both to the job log,
  // so a failed check can be read from the log alone.
  const diag = async n => {
    await shot(n).catch(() => {});
    const state = await p.evaluate(() => {
      const vis = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el); return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
      const modal = document.querySelector('#pl-modal');
      const overlays = [...document.querySelectorAll('.pl-modal-backdrop, [role=dialog], .pl-toast, .hidden')].filter(el => !el.classList.contains('hidden') && vis(el)).map(el => `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}.${[...el.classList].join('.')}: ${(el.innerText || '').trim().slice(0, 120).replace(/\s+/g, ' ')}`);
      return { url: location.href, text: document.body.innerText, modalHtmlLength: modal ? modal.innerHTML.length : null, overlays, view: (document.querySelector('#pl-view') || {}).innerText || null };
    }).catch(e => ({ url: p.url(), text: `(could not read the page: ${e.message})`, modalHtmlLength: null, overlays: [], view: null }));
    const report = `URL: ${state.url}\nModal open: ${state.modalHtmlLength ? 'yes' : 'no'} (html length ${state.modalHtmlLength})\nVisible modal/overlay elements: ${state.overlays.length ? '\n  ' + state.overlays.join('\n  ') : 'none'}\n\n--- page innerText ---\n${state.text}\n`;
    fs.writeFileSync(path.join(OUT, 'shots', `${n}.txt`), report);
    console.log(`\n===== diag ${n} =====\n${report}===== end diag ${n} =====`);
    // Artifacts cannot be fetched from this the issue tracker, so the summary (posted to the issue) carries the page state too.
    notes.push(`Page at ${n}: ${state.url} :: ${String(state.text).trim().replace(/\s+/g, ' ').slice(0, 500)}`);
  };
  // Discover opens on the Ask tab when Discover chat is on; search and My requests live on the Search tab.
  const gotoDiscover = async () => {
    await p.goto(`${BASE}/app#discover`, { waitUntil: 'load' });
    await p.waitForSelector('#disc-tabs, #disc-q');
    const tab = p.locator('#disc-tabs [data-tab="search"]');
    if (await tab.count()) await tab.click();
    await p.waitForSelector('#disc-q');
  };
  const apiGet = async (url, name) => {
    const r = await p.evaluate(async u => { const x = await fetch(u); return { status: x.status, text: await x.text() }; }, url);
    save(`${name}.json`, r.text);
    try { return JSON.parse(r.text); } catch { return null; }
  };

  await p.goto(`${BASE}/app`, { waitUntil: 'load' });
  const login = await p.evaluate(async ({ u, pw }) => (await fetch('/api/v1/auth/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: u, password: pw }) })).status, { u: 'jane', pw: PASSWORD });
  if (login !== 200) throw new Error(`test account login failed: HTTP ${login}`);
  // The login above used fetch, so the page booted logged out: a hash-only goto would not reload it. A new query forces a full load as the signed-in user.
  await p.goto(`${BASE}/app?session=1#discover`, { waitUntil: 'load' });

  const search = async term => {
    await gotoDiscover();
    await p.fill('#disc-q', '');
    await p.fill('#disc-q', term);
    await p.waitForFunction(() => { const b = document.querySelector('#disc-body'); return b && b.textContent.trim() && !b.querySelector('.pl-skeleton'); });
    await p.waitForTimeout(500);
  };
  const groupRows = async title => p.evaluate(t => {
    const h = [...document.querySelectorAll('#disc-body h2')].find(x => x.textContent.trim() === t);
    if (!h) return null;
    const rows = []; for (let n = h.nextElementSibling; n && n.tagName !== 'H2'; n = n.nextElementSibling) if (n.classList.contains('pl-result')) rows.push({ text: n.textContent.trim().replace(/\s+/g, ' '), href: (n.querySelector('a') || {}).getAttribute?.('href') || null });
    return rows;
  }, title);
  const resultRows = () => p.$$eval('#pl-view .pl-result', rs => rs.map(r => ({ text: r.textContent.trim().replace(/\s+/g, ' '), strong: (r.querySelector('strong') || {}).textContent || '', button: (r.querySelector('button') || {}).textContent || '', href: (r.querySelector('a') || {}).getAttribute?.('href') || null })));
  const MARKS = ['In the library', 'Requested', 'In the catalogue', 'Not requested'];
  const markOf = t => MARKS.find(m => t.includes(m)) || null;
  const openFind = async href => { await p.goto(`${BASE}/app${href}`, { waitUntil: 'load' }); await p.waitForSelector('#pl-view .pl-h1'); await p.waitForSelector('#find-monitor'); await p.waitForTimeout(400); };

  // ---- (1) search shows the author in an Authors group
  let authorHref = null;
  try {
    await search(AUTHOR);
    await shot('1-search-author');
    await apiGet(`/api/player/v1/requests/search?q=${encodeURIComponent(AUTHOR)}`, `search-${slug(AUTHOR)}`);
    const rows = await groupRows('Authors');
    chk(1, 'an "Authors" group is shown', !!rows, 'no Authors heading in the search results');
    const hit = (rows || []).find(r => r.text.toLowerCase().includes(AUTHOR.toLowerCase()));
    chk(1, `${AUTHOR} is in it`, !!hit, JSON.stringify((rows || []).map(r => r.text)));
    authorHref = hit && hit.href;
    chk(1, 'it links to the author page', !!authorHref && authorHref.startsWith('#find/author/'), String(authorHref));
  } catch (e) { chk(1, 'search ran', false, e.message); await diag('1-failed'); }

  // ---- (2) author page: bibliography and marks
  let authorId = null;
  if (authorHref) try {
    await openFind(authorHref);
    authorId = decodeURIComponent(authorHref.split('/')[2]);
    const api = await apiGet(`/api/player/v1/authors/${encodeURIComponent(authorId)}`, `author-${slug(AUTHOR)}`);
    await shot('2-author-page');
    const rows = await resultRows();
    chk(2, 'the page lists books', rows.length >= 3, `${rows.length} rows`);
    const lilies = rows.find(r => /the orange lilies/i.test(r.strong));
    chk(2, 'The Orange Lilies is listed', !!lilies, JSON.stringify(rows.slice(0, 8).map(r => r.strong)));
    chk(2, 'every book carries a mark', rows.length > 0 && rows.every(r => markOf(r.text)), JSON.stringify(rows.filter(r => !markOf(r.text)).map(r => r.text).slice(0, 3)));
    const counts = Object.fromEntries(MARKS.map(m => [m, rows.filter(r => markOf(r.text) === m).length]));
    notes.push(`Author page marks for ${AUTHOR}: ${JSON.stringify(counts)} (${api ? api.total : '?'} books from the provider)`);
    chk(2, 'the seeded owned book shows as owned', counts['In the library'] >= 1, JSON.stringify(counts));
    // request one: its mark must turn to Requested
    if (lilies && /Not requested/.test(lilies.text)) {
      const idx = rows.indexOf(lilies);
      await p.locator('#pl-view .pl-result').nth(idx).locator('button.find-req').click();
      await p.waitForSelector('#rq-go');
      await p.click('#rq-go');
      await p.waitForFunction(() => [...document.querySelectorAll('#pl-view .pl-result')].some(r => /orange lilies/i.test(r.textContent) && /Requested/.test(r.textContent)));
      chk(2, 'requesting The Orange Lilies turns its mark to Requested', true);
      await shot('2-author-requested');
    } else chk(2, 'The Orange Lilies could be requested (mark was Not requested)', false, lilies ? lilies.text : 'not listed');
    // (3a) the author's own series, recorded
    const seriesLinks = await p.$$eval('#pl-view a[href^="#find/series/"]', as => as.map(a => ({ href: a.getAttribute('href'), text: a.textContent.trim() })));
    notes.push(`Series the provider returns for ${AUTHOR}: ${seriesLinks.length ? seriesLinks.map(s => s.text).join('; ') : 'none (see #863)'}`);
    chk(3, `recorded the series list for ${AUTHOR}: ${seriesLinks.length ? seriesLinks.map(s => s.text).join('; ') : 'none'}`, true);
    // (4a) Monitor author
    const before = httpErrors.length;
    await p.click('#find-monitor');
    await p.waitForSelector('#f-go');
    await p.click('#f-go');
    await p.waitForFunction(() => /Monitored/.test(document.querySelector('#find-monitor')?.textContent || ''));
    await shot('4-monitor-author');
    chk(4, 'Monitor author: button turns to Monitored, no API error', httpErrors.length === before, httpErrors.slice(before).join(', '));
  } catch (e) { chk(2, 'author page and Monitor author ran', false, e.message); await diag('2-failed'); }
  else chk(2, 'author page reachable', false, 'no author link from search');

  // ---- (3b) a series that does have data, (4b) Get whole series, (5b) a series with nothing in the library
  let seriesDone = 0;
  for (const cand of SERIES_CANDIDATES) {
    if (seriesDone >= 1) break;
    try {
      await search(cand);
      const rows = await groupRows('Series');
      const hit = (rows || []).find(r => r.href && r.href.startsWith('#find/series/'));
      if (!hit) { notes.push(`No Series group for "${cand}" in the live provider`); continue; }
      await openFind(hit.href);
      const sid = decodeURIComponent(hit.href.split('/')[2]);
      const api = await apiGet(`/api/player/v1/series/${encodeURIComponent(sid)}`, `series-${slug(cand)}`);
      await shot(`3-series-${slug(cand)}`);
      const ui = await resultRows();
      const apiTitles = ((api && api.books) || []).map(x => `${x.position || ''}|${x.title}`);
      const uiTitles = ui.map(r => r.strong.trim().replace(/^(\S+)\. /, '$1|').replace(/^(?!\S+\|)/, '|'));
      chk(3, `"${cand}" series page lists ${ui.length} books`, ui.length >= 2, `${ui.length} rows`);
      chk(3, 'page order equals the provider order', JSON.stringify(uiTitles) === JSON.stringify(apiTitles), `ui=${JSON.stringify(uiTitles.slice(0, 5))} api=${JSON.stringify(apiTitles.slice(0, 5))}`);
      notes.push(`Series "${(api && api.name) || cand}" provider order: ${apiTitles.slice(0, 30).join(' ; ')}`);
      chk(5, `series "${cand}" (nothing owned) shows ${ui.length} provider books`, ui.length >= 2 && !ui.some(r => /In the library/.test(r.text)), JSON.stringify(ui.slice(0, 3).map(r => r.text)));
      const before = httpErrors.length;
      await p.click('#find-all');
      await p.waitForSelector('#f-go');
      await p.click('#f-go');
      // The request-all result, not an earlier toast (e.g. "Monitoring is on") that is still on screen.
      await p.waitForSelector('#pl-toast .pl-toast:has-text("already had")');
      const toast = await p.textContent('#pl-toast .pl-toast:has-text("already had")');
      chk(4, 'Get whole series reports what it requested', /\d+ requested/i.test(toast) && !/could not be requested/.test(toast), toast);
      await p.waitForTimeout(800);
      await shot(`4-whole-series-${slug(cand)}`);
      chk(4, `Get whole series on "${cand}": no API error`, httpErrors.length === before, httpErrors.slice(before).join(', '));
      const after = await resultRows();
      const notReq = after.filter(r => /Not requested/.test(r.text));
      chk(4, 'books now show as Requested', after.some(r => /Requested/.test(r.text)) && !notReq.length, `${notReq.length} still not requested: ${JSON.stringify(notReq.slice(0, 3).map(r => r.strong))}`);
      seriesDone++;
    } catch (e) { chk(3, `series "${cand}" ran`, false, e.message); await diag(`3-failed-${slug(cand)}`); }
  }
  if (!seriesDone) { chk(3, 'a series with provider data was found', false, `tried ${SERIES_CANDIDATES.join(', ')}`); chk(4, 'Get whole series was exercised', false, 'no series page to run it on'); chk(5, 'a series with nothing in the library showed provider results', false, 'no series found'); }

  // ---- (5a) an author with nothing in the library
  try {
    await search(OTHER_AUTHOR);
    const rows = await groupRows('Authors');
    const hit = (rows || []).find(r => r.text.toLowerCase().includes(OTHER_AUTHOR.toLowerCase()));
    chk(5, `${OTHER_AUTHOR} (nothing in the library) appears in the Authors group`, !!hit, JSON.stringify((rows || []).map(r => r.text)));
    if (hit) {
      await openFind(hit.href);
      await apiGet(`/api/player/v1/authors/${encodeURIComponent(decodeURIComponent(hit.href.split('/')[2]))}`, `author-${slug(OTHER_AUTHOR)}`);
      // a big bibliography is a partial page first: wait for the first rows (or the loading note to clear) before counting
      await p.waitForFunction(() => document.querySelectorAll('#find-rows .pl-result').length > 0 || !document.querySelector('#find-loading'), null, { timeout: 90000 }).catch(() => {});
      const ui = await resultRows();
      await shot('5-author-nothing-owned');
      chk(5, `${OTHER_AUTHOR}'s page lists ${ui.length} provider books, none owned`, ui.length >= 3 && !ui.some(r => /In the library/.test(r.text)), JSON.stringify(ui.slice(0, 3).map(r => r.text)));
    }
  } catch (e) { chk(5, 'author with nothing in the library ran', false, e.message); await diag('5-failed-author'); }
  // a title with nothing in the library: provider results listed under Elsewhere
  try {
    await search('The Orange Lilies');
    const ext = await p.$$('#disc-body .pl-result');
    await shot('5-title-nothing-owned');
    chk(5, 'a title search with nothing in the library lists provider results', ext.length >= 1, `${ext.length} rows`);
  } catch (e) { chk(5, 'title search ran', false, e.message); await diag('5-failed-title'); }

  // ---- (7) Hardcover: Goodwin series, its order, no omnibus rows, one author entry in search
  try {
    // The provider-backed Authors group renders after the skeleton is gone: wait for its heading, and retry the search once.
    let rows = null;
    for (let attempt = 0; attempt < 2 && !(rows && rows.length); attempt++) {
      await search(AUTHOR);
      await p.waitForFunction(() => [...document.querySelectorAll('#disc-body h2')].some(h => h.textContent.trim() === 'Authors'), null, { timeout: 15000 }).catch(() => {});
      rows = (await groupRows('Authors')) || [];
    }
    const goodwins = rows.filter(r => /goodwin/i.test(r.text));
    notes.push(`Author search "${AUTHOR}" returned ${rows.length} author entries: ${JSON.stringify(rows.map(r => r.text))}`);
    chk(7, `(d) the author search for "${AUTHOR}" returns ONE author entry, not variant duplicates`, goodwins.length === 1, JSON.stringify(goodwins.map(r => r.text)));
    const href = (goodwins[0] || {}).href || authorHref;
    if (!href) throw new Error('no author link to open');
    await openFind(href);
    const links = await p.$$eval('#pl-view a[href^="#find/series/"]', as => as.map(a => ({ href: a.getAttribute('href'), text: a.textContent.trim() })));
    notes.push(`Hardcover series on the ${AUTHOR} page: ${links.map(l => l.text).join('; ') || 'none'}`);
    const fg = links.find(l => /the forensic genealogist/i.test(l.text));
    chk(7, "(a) the author page lists the 'The Forensic Genealogist' series with a series link", !!fg, JSON.stringify(links.map(l => l.text)));
    if (fg) {
      await openFind(fg.href);
      const sid = decodeURIComponent(fg.href.split('/')[2]);
      const api = await apiGet(`/api/player/v1/series/${encodeURIComponent(sid)}`, 'series-forensic-genealogist');
      await shot('7-series-forensic-genealogist');
      const ui = await resultRows();
      const pos = ui.map(r => { const m = r.strong.trim().match(/^(\d+(?:\.\d+)?)\.? (.*)$/); return m ? { n: parseFloat(m[1]), title: m[2] } : { n: null, title: r.strong.trim() }; });
      notes.push(`Series "${(api && api.name) || fg.text}" as the provider returns it: ${((api && api.books) || []).map(x => `${x.position || ''}|${x.title}`).join(' ; ')}`);
      notes.push(`Series page rows: ${ui.map(r => r.strong.trim()).join(' ; ')}`);
      for (const [n, t] of [[1, 'Hiding the Past'], [2, 'The Lost Ancestor'], [3, 'The Orange Lilies']]) {
        const hit = pos.find(x => x.n === n);
        chk(7, `(b) position ${n} is ${t}`, !!hit && hit.title.toLowerCase().includes(t.toLowerCase()), JSON.stringify(pos.slice(0, 6)));
      }
      const nums = pos.map(x => x.n).filter(x => x !== null);
      chk(7, '(b) rows are in provider order (positions ascending, half positions allowed)', nums.every((x, i) => i === 0 || x >= nums[i - 1]), JSON.stringify(nums));
      const apiOrder = ((api && api.books) || []).map(x => String(x.title).toLowerCase());
      chk(7, '(b) page order equals the provider order', JSON.stringify(pos.map(x => x.title.toLowerCase())) === JSON.stringify(apiOrder), `ui=${JSON.stringify(pos.slice(0, 5).map(x => x.title))} api=${JSON.stringify(apiOrder.slice(0, 5))}`);
      const omni = ui.filter(r => /series\s*:|box\s*set|omnibus|collection|\/|\bbooks? \d+\s*(-|to)\s*\d+/i.test(r.strong));
      chk(7, '(c) no omnibus or box-set rows', omni.length === 0, JSON.stringify(omni.map(r => r.strong)));
    }
  } catch (e) { chk(7, 'Hardcover Goodwin check ran', false, e.message); await diag('7-failed'); }

  // ---- (6) request detail: timeline and links
  try {
    await gotoDiscover();
    await p.waitForSelector('#disc-reqs .req-detail');
    await shot('6-my-requests');
    const reqs = await apiGet('/api/player/v1/requests?limit=50', 'requests');
    const first = ((reqs && reqs.items) || []).find(r => /orange lilies/i.test(r.title)) || ((reqs && reqs.items) || [])[0];
    if (first) await apiGet(`/api/player/v1/requests/${encodeURIComponent(first.id)}`, 'request-detail');
    const row = p.locator('#disc-reqs .pl-request', { hasText: first ? first.title : '' }).first();
    const links = await row.locator('a').evaluateAll(as => as.map(a => ({ href: a.getAttribute('href'), text: a.textContent.trim() })));
    chk(6, 'the request row links its title and/or author', links.length >= 1, JSON.stringify(links));
    notes.push(`Request row links: ${JSON.stringify(links)}`);
    await row.locator('.req-detail').click();
    await p.waitForSelector('.req-timeline li');
    await shot('6-request-detail');
    const steps = await p.$$eval('.req-timeline li', ls => ls.map(l => l.textContent.trim().replace(/\s+/g, ' ')));
    chk(6, 'the timeline lists at least the request', steps.length >= 1, JSON.stringify(steps));
    chk(6, 'its first entry is the request itself', /request/i.test(steps[0] || ''), JSON.stringify(steps));
    notes.push(`Request timeline: ${steps.join(' | ')}`);
  } catch (e) { chk(6, 'request detail ran', false, e.message); await diag('6-failed'); }

  chk(4, 'no page script errors during the run', pageErrors.length === 0, pageErrors.slice(0, 2).join(' | '));
  if (httpErrors.length) notes.push(`HTTP errors seen: ${[...new Set(httpErrors)].join(', ')}`);
  await b.close();
}

let crash = null;
try { await main(); } catch (e) { crash = e; console.error(e); }
cleanup();

const lines = ['# Browser verification', ''];
let gatingFail = !!crash;
for (const id of [1, 2, 3, 4, 5, 6, 7]) {
  const r = results.get(id) || { name: NAMES[id][0], gating: NAMES[id][1], items: [] };
  const ok = r.items.length > 0 && r.items.every(i => i.ok);
  if (r.gating && !ok) gatingFail = true;
  lines.push(`## (${id}) ${ok ? 'PASS' : 'FAIL'}${r.gating ? '' : ' (recorded, not gating)'}: ${r.name}`);
  if (!r.items.length) lines.push('- did not run');
  for (const i of r.items) lines.push(`- ${i.ok ? 'ok  ' : 'FAIL'} ${i.msg}`);
  lines.push('');
}
if (crash) lines.push(`Run aborted: ${crash.message}`, '');
lines.push('## Provider answers', ...notes.map(n => `- ${n}`), '');
lines.push(`## Result: ${gatingFail ? 'FAIL' : 'PASS'} (checks 1, 2, 4, 5, 6, 7 gate; host-verified is set only on PASS)`);
fs.writeFileSync(path.join(OUT, 'summary.md'), lines.join('\n') + '\n');
fs.writeFileSync(path.join(OUT, 'summary.json'), JSON.stringify({ pass: !gatingFail, checks: Object.fromEntries([...results].map(([k, v]) => [k, { name: v.name, gating: v.gating, pass: v.items.length > 0 && v.items.every(i => i.ok), items: v.items }])), notes }, null, 2));
console.log(lines.join('\n'));
process.exit(gatingFail ? 1 : 0);
