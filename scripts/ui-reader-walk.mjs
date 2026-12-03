// Page through a whole ebook in the web reader and report every `relocated` handler
// failure ("relocated handler failed" warnings) and every page turn that did not move.
// Read-only: run against a TEST account; set READER_NO_SAVE=1 to also block progress PUTs.
//   UI_BASE=http://127.0.0.1:8899 READER_WORK=<work id> READER_ASSET=<asset id> \
//   UI_COOKIE='name=value' node scripts/ui-reader-walk.mjs
// Exit 0 only when the last page is reached with no handler failure; 1 = failure or mid-book stall
// (position reported); 3 = stopped but the end could not be confirmed (no percent shown).
import { chromium } from 'playwright';
import { verdict } from './reader-walk-verdict.mjs';
const BASE = process.env.UI_BASE || 'http://127.0.0.1:8899';
const { READER_WORK: work, READER_ASSET: asset, UI_COOKIE: cookie } = process.env;
if (!work || !asset) { console.error('set READER_WORK and READER_ASSET'); process.exit(2); }
const MAX = Number(process.env.READER_MAX_TURNS) || 5000;
const b = await chromium.launch();
const ctx = await b.newContext({ viewport: { width: 390, height: 760 } });
if (cookie) { const [n, ...v] = cookie.split('='); await ctx.addCookies([{ name: n, value: v.join('='), url: BASE }]); }
if (process.env.READER_NO_SAVE) await ctx.route(/progress/, r => (r.request().method() === 'GET' ? r.continue() : r.fulfill({ status: 204 })));
const p = await ctx.newPage();
const failures = [];
let cur = '';
p.on('console', m => { if (/relocated handler failed/.test(m.text())) failures.push({ cfi: cur, msg: m.text() }); });
p.on('pageerror', e => failures.push({ cfi: cur, msg: String(e) }));
await p.goto(`${BASE}/app#library/${work}/read/${asset}`, { waitUntil: 'load' });
await p.waitForSelector('#rd-next', { timeout: 60000 });
await p.waitForTimeout(3000);
const pos = () => p.evaluate(() => document.querySelector('#rd-pos')?.textContent || '');
let stuck = 0, turns = 0, last = '';
for (; turns < MAX; turns++) {
  cur = `turn ${turns} pos ${await pos()}`;
  await p.click('#rd-next');
  await p.waitForTimeout(250);
  const now = await pos();
  if (now === last) { if (++stuck >= 8) break; } else stuck = 0;
  last = now;
}
const v = verdict({ failures, last, stuck });
const served = await ctx.request.get(`${BASE}/api/v1/version`).then(r => r.json()).catch(() => null);
console.log(JSON.stringify({ server: served, turns, finalPos: last, stuckTurns: stuck, failures, verdict: v.reason }, null, 2));
await b.close();
process.exit(v.code);
