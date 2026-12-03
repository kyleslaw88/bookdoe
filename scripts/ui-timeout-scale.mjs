// Preload for the ui-*.mjs checks (`node --import`): multiplies every Playwright wait by
// UI_TIMEOUT_SCALE so a loaded CI host gets longer waits without touching each script. The
// assertions are unchanged; a wait that would have succeeded still returns as soon as it does.
// Scaled: the default action/navigation timeout (30 s) and an explicit `timeout` option on
// waitForSelector / waitForFunction / waitForURL / waitForLoadState / waitForResponse /
// waitForRequest / waitForEvent. Not scaled: waitForTimeout (a deliberate sleep).

export const scaleOf=(v=process.env.UI_TIMEOUT_SCALE)=>{ const n=Number(v); return Number.isFinite(n)&&n>1?n:1; };
const SCALE=scaleOf();
const DEFAULT_MS=30000;
// Index of the options argument is the last one; waitForFunction(fn,arg,opts) needs all three.
const WAITS={waitForSelector:2,waitForFunction:3,waitForURL:2,waitForLoadState:2,waitForResponse:2,waitForRequest:2,waitForEvent:2};

export function scaleArgs(name,args,scale=SCALE){
  const need=WAITS[name];
  if(!need||args.length<need) return args;
  const last=args[args.length-1];
  if(last&&typeof last==='object'&&!Array.isArray(last)&&typeof last.timeout==='number'&&last.timeout>0){
    return [...args.slice(0,-1),{...last,timeout:last.timeout*scale}];
  }
  return args;
}
// Page.waitFor* delegates synchronously to the (also patched) main Frame; scale only the outermost call.
let nested=false;
export function patch(proto,scale){
  for(const name of Object.keys(WAITS)){
    const orig=proto[name];
    if(typeof orig!=='function'||orig.__scaled) continue;
    const fn=function(...a){
      if(nested) return orig.apply(this,a);
      nested=true;
      try{ return orig.apply(this,scaleArgs(name,a,scale)); } finally{ nested=false; }
    };
    fn.__scaled=true; proto[name]=fn;
  }
}
if(SCALE>1){
  const {chromium}=await import('playwright');
  const origLaunch=chromium.launch.bind(chromium);
  chromium.launch=async(...a)=>{
    const browser=await origLaunch(...a);
    const origCtx=browser.newContext.bind(browser);
    browser.newContext=async(...c)=>{
      const ctx=await origCtx(...c);
      ctx.setDefaultTimeout(DEFAULT_MS*SCALE); ctx.setDefaultNavigationTimeout(DEFAULT_MS*SCALE);
      const origPage=ctx.newPage.bind(ctx);
      ctx.newPage=async(...p)=>{ const page=await origPage(...p); patch(Object.getPrototypeOf(page),SCALE); patch(Object.getPrototypeOf(page.mainFrame()),SCALE); return page; };
      return ctx;
    };
    return browser;
  };
}
