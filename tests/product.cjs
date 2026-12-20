// Run against an isolated development server with a disposable LINKIQ_STATE.
const { chromium } = require(process.env.PLAYWRIGHT || 'playwright');
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const base = process.argv[2] || 'http://127.0.0.1:8356/';
if (!['127.0.0.1','localhost'].includes(new URL(base).hostname)) throw new Error("Use an isolated local server.");

(async () => {
  const browser = await chromium.launch({channel:'chrome'});
  try {
    const p = await browser.newPage({reducedMotion:'reduce'});
    const email = randomUUID()+'@example.invalid', password = randomUUID();
    const errors = [];
    p.on('pageerror', error=>errors.push(error.message));
    await p.goto(base);
    await p.waitForSelector('.product');
    await p.evaluate(()=>document.fonts.ready);
    for (const width of [320,375,390,560,768,801,930,931,1024,1150,1440,1920]) {
      await p.setViewportSize({width,height:850});
      assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth <= innerWidth), 'overflow at '+width);
    }
    await p.setViewportSize({width:390,height:844});
    await p.click('.toggle-menu svg');
    await p.click('#public-nav a[href="#integrations"]');
    assert.equal(await p.isVisible('#public-nav'),false);
    await p.setViewportSize({width:1440,height:850});
    await p.click('.source-list button[data-source="0"]');
    assert.match(await p.innerText('#connector-detail'),/PostgreSQL/);
    await p.click('#connector-detail button');
    await p.click('#public-nav a[href="#demo"]');
    assert.match(await p.innerText('#result'),/8,500/);
    const week = p.locator('.week-point').nth(3);
    await week.hover();
    assert.equal(await week.evaluate(b => getComputedStyle(b).backgroundColor), 'rgba(0, 0, 0, 0)');
    await week.click();
    assert.equal(await week.getAttribute('aria-pressed'),'true');
    assert.equal(await week.locator('.week-detail').innerText(),'$4,800');
    await p.click('.sheet-tabs [data-tab="sql"]');
    assert.match(await p.innerText('#result'),/ORDER BY week/);
    await p.click('[data-question="0"]');
    assert.match(await p.innerText('#result'),/13,620/);
    await p.click('[data-question="1"]');
    assert.match(await p.innerText('#result'),/Speaker.*171 units/);
    await p.click('[data-question="2"]');
    assert.match(await p.innerText('#result'),/22,600/);
    await p.click('[data-tab="sql"]');
    assert.match(await p.innerText('#result'),/GROUP BY channel/);
    await p.click('[data-tab="rows"]');
    assert.equal(await p.locator('#result tbody tr').count(),8);
    await p.click('#public-nav a[href="#how"]');
    assert.equal(await p.isVisible('#replay'),false);
    await p.click('[data-stage="1"]');
    assert.equal(await p.getAttribute('.proof-visual','data-part'),'1');
    await p.click('#inspect');
    assert.match(await p.innerText('.proof-code'),/WHERE region = 'West'/);
    assert.equal(await p.isVisible('.calculation svg'),false);
    await p.click('#inspect');
    assert.equal(await p.isVisible('#exact-total'),true);
    assert.equal(await p.textContent('#exact-total'),'$13,620');
    for(const [i,value] of [[1,'$22,600'],[2,'$13,040'],[0,'$35,640']]) {
      await p.click('[data-channel="'+i+'"]');
      assert.equal(await p.innerText('#mix-number'),value);
    }
    await p.click('[data-mask="no"]');
    assert.equal(await p.isVisible('.mask-cell span'),true);
    await p.click('[data-mask="yes"]');
    assert.equal(await p.isVisible('.mask-cell span'),false);
    assert.equal(await p.isVisible('.mask-demo td:nth-child(3)'),true);
    await p.click('#faq details:last-child summary');
    assert.match(await p.innerText('#faq details:last-child p'),/Apache 2.0/);
    await p.emulateMedia({reducedMotion:'no-preference'});
    await p.click('#motion-control[aria-label="Pause animations"]');
    assert.equal(await p.evaluate(()=>localStorage.getItem('linkiq:motion')),'off');
    await p.click('#motion-control[aria-label="Enable animations"]');
    await p.emulateMedia({reducedMotion:'reduce'});
    await p.waitForSelector('.product.still');
    await p.click('.invitation [data-start]');
    await p.waitForSelector('#n');
    await p.click('.close-login');
    console.log('PASS calculation, follow-ups, privacy, FAQ, motion controls and closing signup');
    await p.click('#swtop');
    await p.waitForSelector('#auth');
    await p.fill('#e',email);
    await p.click('#sw');
    assert.equal(await p.inputValue('#e'),email);
    await p.press('#n','Escape');
    await p.waitForSelector('#account',{state:'hidden'});
    await p.click('[data-start]');
    await p.click('#auth button');
    assert.equal(await p.innerText('#autherr'),'Enter your name.');
    await p.fill('#n','Site test');
    await p.fill('#e',email);
    await p.fill('#p',password);
    await p.click('#auth button');
    await p.waitForSelector('#loadsample');
    assert.equal(await p.locator('.sample-plot .week-point').count(),8);
    await p.click('.sample-plot .week-point:last-child');
    assert.equal(await p.innerText('.sample-plot .week-point[aria-pressed=true] .week-detail'),'$8,500');
    console.log('PASS layout, motion, source picker, demo, account navigation, validation and signup');
    await p.click('#loadsample');
    await p.waitForSelector('#qi',{timeout:90000});
    assert.equal(await p.inputValue('#qi'),'Total revenue by region');
    const answer = p.waitForResponse(r=>r.url().endsWith('/ask'),{timeout:90000});
    await p.click('#askf button');
    const result = await (await answer).json();
    assert.ok(result.rows?.some(row=>Object.values(row).map(Number).includes(13620)),JSON.stringify(result).slice(0,700));
    await p.click('.nav [data-view="home"]');
    await p.waitForSelector('.home-chips button');  // the overview is chat first: sources as chips, things to try
    assert.ok(await p.locator('.home-tries .chip').count() >= 3);
    for (const width of [320,390,820,821,1024,1440]) {
      await p.setViewportSize({width,height:850});
      assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),'dashboard overflow at '+width);
    }
    await p.setViewportSize({width:390,height:844});
    await p.fill('#home-question','Total revenue by region');
    await p.click('#menubtn');
    assert.ok(await p.locator('.shell main').evaluate(el=>el.inert));
    await p.keyboard.press('Escape');
    assert.equal(await p.inputValue('#home-question'),'Total revenue by region');
    const quick = p.waitForResponse(r=>r.url().endsWith('/ask'),{timeout:90000});
    await p.click('#quick-ask button');
    assert.equal((await quick).status(),200);
    await p.waitForSelector('.thread .hbar-chart');
    await p.setViewportSize({width:1440,height:850});
    console.log('PASS weekly preview, activity, mobile menu, draft preservation and quick questions');
    await p.click('.nav [data-view="data"]');
    await p.waitForSelector('#srcadd');
    for (const [view, endpoint] of [['analytics','/analytics'],['knowledge','/api/knowledge'],['results','/api/findings']]) {
      const loaded = p.waitForResponse(r=>new URL(r.url()).pathname.endsWith(endpoint));
      const item = p.locator('.nav [data-view="'+view+'"]');
      if (!await item.isVisible()) await item.locator('xpath=../..').locator('.navtoggle').click();
      await item.click();
      assert.equal((await loaded).status(),200);
      assert.equal(new URL(p.url()).hash,'#/'+view);
    }
    console.log('PASS sample workspace, sources, analytics, knowledge and results navigation');
    await p.click('#out');
    await p.waitForSelector('#auth');
    await p.fill('#e',email);
    await p.fill('#p',password);
    await p.click('#auth button');
    await p.waitForSelector('#newconn');
    await p.reload();
    await p.waitForSelector('#newconn');
    assert.deepEqual(errors,[]);
    console.log('PASS sample import, real query, logout, login and session persistence');
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
