// ui-gate: widths=390,1280 order=45
// Exactly one About-card brand logo is visible on the Player About page and on the Management
// About tab, in each theme, and it is the variant made for that theme (#890: both showed at
// once because `.pl-about-logo { display:block }` beat the hide rule). The theme is set the
// way the app's own toggle does it (data-theme on <html>), so the manual choice is honoured.
import { chromium, devices } from 'playwright';
const BASE = process.env.UI_BASE || 'http://127.0.0.1:8899';
const WIDTH = Number(process.env.UI_WIDTH) || 390;
const b = await chromium.launch();
const ctx = await b.newContext({ ...devices['iPhone 13'], viewport: { width: WIDTH, height: 760 } });
const p = await ctx.newPage();
const fails = [];

const visibleLogos = () => p.evaluate(() => [...document.querySelectorAll('img.pl-about-logo, img.about-logo')]
  .filter(i => { const r = i.getBoundingClientRect(); return getComputedStyle(i).display !== 'none' && r.width > 0 && r.height > 0; })
  .map(i => i.getAttribute('src')));

async function check(label, url, marker, before) {
  await p.goto(url, { waitUntil: 'load' });
  if (before) await before();
  await p.waitForSelector(marker, { timeout: 20000 });
  for (const theme of ['light', 'dark']) {
    await p.evaluate(t => { document.documentElement.dataset.theme = t; }, theme);
    const shown = await visibleLogos();
    const want = `/assets/brand/bookdoe-horizontal-${theme}.svg`;
    if (shown.length !== 1 || shown[0] !== want) fails.push(`[${WIDTH}px] ${label} ${theme}: visible logos ${JSON.stringify(shown)}, want only ${want}`);
  }
}

await check('player About', `${BASE}/app#about`, '#about-name');
await check('management About', `${BASE}/manage#settings`, '#about-name', () => p.click('[data-stab="about"]', { timeout: 20000 }));
await b.close();
if (fails.length) { console.error('ui-logo-theme FAILED:\n  ' + fails.join('\n  ')); process.exit(1); }
console.log(`ui-logo-theme ok @${WIDTH}px`);
