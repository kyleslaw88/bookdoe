// ui-gate: widths=360,390,1280 order=120
// Series pages: the "Show uncertain series" toggle (hidden by default, Uncertain badge when on, remembered), the detail
// page header counts with Audio/Ebook marks and a gap row, and the follow dialog saving both per-kind policies.
// Seeded by scripts/ui-render-seed.py ("Maybe Saga <width>", "Numbered Saga"). Width from UI_WIDTH; exit 1 on any failure.
import { chromium, devices } from 'playwright';
const BASE=process.env.UI_BASE||'http://127.0.0.1:8899';
const WIDTH=Number(process.env.UI_WIDTH)||390;
const fails=[], chk=(n,c,d='')=>{ if(!c) fails.push(`[${WIDTH}px] ${n}${d?' - '+d:''}`); };
const b=await chromium.launch();
const ctx=await b.newContext(WIDTH<800?{...devices['iPhone 13'],viewport:{width:WIDTH,height:800}}:{viewport:{width:WIDTH,height:900}});
const p=await ctx.newPage();
const errors=[]; p.on('pageerror',e=>errors.push(String(e))); p.on('console',m=>{ if(m.type()==='error') errors.push(m.text()); });
p.setDefaultTimeout(8000);
const settle=async()=>{ await p.waitForLoadState('networkidle'); await p.waitForTimeout(450); };
const MAYBE=`Maybe Saga ${WIDTH}`;
const names=()=>p.$$eval('.series-card h3',n=>n.map(x=>x.textContent));
const overflow=()=>p.evaluate(()=>document.documentElement.scrollWidth-document.documentElement.clientWidth);
try{
await p.goto(`${BASE}/manage#series`,{waitUntil:'load'}); await p.waitForSelector('#series-uncertain'); await settle();
await p.evaluate(()=>{ try{ localStorage.removeItem('series.showUncertain'); }catch(_){} });
await p.reload({waitUntil:'load'}); await p.waitForSelector('#series-uncertain'); await settle();
chk('toggle is off by default', !(await p.isChecked('#series-uncertain')));
chk('uncertain series is hidden while off', !(await names()).includes(MAYBE), JSON.stringify(await names()));
await p.check('#series-uncertain'); await settle();
chk('uncertain series shows when on', (await names()).includes(MAYBE));
chk('it carries an Uncertain badge', (await p.locator(`.series-card:has-text("${MAYBE}") .series-uncertain-badge`).count())===1);
chk('list fits the viewport', (await overflow())<=2, String(await overflow()));
await p.reload({waitUntil:'load'}); await p.waitForSelector('#series-uncertain'); await settle();
chk('toggle is remembered after reload', await p.isChecked('#series-uncertain') && (await names()).includes(MAYBE));

// Confirm removes the badge; without the toggle the series stays listed.
await p.click(`.series-card:has-text("${MAYBE}")`); await p.waitForSelector('#series-assertions'); await settle();
chk('uncertain detail shows its assertion', (await p.locator('.series-assertion').count())>=1);
await p.click('.series-assertion-act[data-act="confirm"]'); await p.waitForFunction(()=>!document.querySelector('#series-assertions')); await settle();
await p.goto(`${BASE}/manage#series`,{waitUntil:'load'}); await p.waitForSelector('#series-uncertain'); await settle();
await p.uncheck('#series-uncertain'); await settle();
chk('confirmed series stays listed with the toggle off', (await names()).includes(MAYBE));
chk('and has no Uncertain badge', (await p.locator(`.series-card:has-text("${MAYBE}") .series-uncertain-badge`).count())===0);

// Detail: counts, marks, gap row.
await p.click('.series-card:has-text("Numbered Saga")'); await p.waitForSelector('#series-books'); await settle();
const summary=await p.textContent('#series-summary');
chk('header counts', /2 books \/ 1 owned \/ 2 wanted-missing/.test(summary||''), summary||'');
chk('author shown', /Nora Numbered/.test(await p.textContent('#series-author')||''));
chk('Audio owned mark on book one', (await p.locator('tr:has-text("Saga One") .series-mark[data-kind="audiobook"][data-state="owned"]').count())===1);
chk('Ebook wanted mark on book three', (await p.locator('tr:has-text("Saga Three") .series-mark[data-kind="ebook"][data-state="wanted"]').count())===1);
chk('gap row for 2', (await p.locator('tr.series-gap-row[data-gap="2"]').count())===1);
chk('detail fits the viewport', (await overflow())<=2, String(await overflow()));

// Follow dialog saves both policies and the page reflects them after reload.
await p.click('#series-monitor'); await p.waitForSelector('#series-pol-audiobook');
await p.selectOption('#series-pol-audiobook','all'); await p.selectOption('#series-pol-ebook','future');
await p.click('#series-monitor-save'); await settle();
await p.reload({waitUntil:'load'}); await p.waitForSelector('#series-monitor'); await settle();
await p.click('#series-monitor'); await p.waitForSelector('#series-pol-audiobook');
chk('audiobook policy persisted', await p.inputValue('#series-pol-audiobook')==='all');
chk('ebook policy persisted', await p.inputValue('#series-pol-ebook')==='future');
}catch(er){ fails.push(`[${WIDTH}px] exception: ${er.message}`); }
chk('no console or page errors', errors.length===0, errors.slice(0,3).join(' | '));
await b.close();
if(fails.length){ console.log(fails.join('\n')); process.exit(1); }
console.log(`ui-series ok at ${WIDTH}px`);
