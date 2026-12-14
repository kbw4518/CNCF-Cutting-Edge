const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

(async () => {
  let tick, resolveFetch, requests = 0, reloads = 0;
  const notice = {dataset: {}}, button = {};
  let state = {running: true, last_run: {started: 'run1'},
    ai: {running: false, last: {}, last_result: {}},
    activity: {message: '已完成 3/4 个来源', collect_label: '正在采集…'}};
  const context = {
    document: {hidden: false,
      body: {dataset: {running: '1', run: 'run1', aiRunning: '0', aiRun: '::'}},
      querySelector: () => null,
      getElementById: id => id === 'activity-status' ? notice : id === 'collect-button' ? button : null},
    window: {setInterval: fn => { tick = fn; }, location: {reload: () => { reloads++; }}},
    AbortSignal,
    fetch: () => { requests++; return new Promise(resolve => { resolveFetch = resolve; }); },
  };
  vm.runInNewContext(fs.readFileSync('radar/static/app.js', 'utf8'), context);
  const first = tick();
  await tick();
  assert.equal(requests, 1, 'slow polling must not create overlapping requests');
  resolveFetch({ok: true, json: async () => state});
  await first;
  assert.equal(notice.textContent, state.activity.message);
  assert.equal(button.disabled, true);
  assert.equal(reloads, 0);
  context.fetch = async () => ({ok: true, json: async () => state});
  state = {...state, ai: {...state.ai, running: true},
    activity: {message: 'AI 已评估 10/25 条', collect_label: '正在评估…'}};
  await tick();
  assert.equal(notice.textContent, 'AI 已评估 10/25 条');
  assert.equal(button.textContent, '正在评估…');
  state = {...state, running: false, ai: {...state.ai, running: false},
    activity: {message: '本轮任务已完成', collect_label: '立即采集'}};
  await tick();
  assert.equal(button.disabled, false);
  assert.equal(reloads, 1, 'completed work refreshes rankings');
  const script = fs.readFileSync('radar/static/app.js', 'utf8');
  const menuEvents = {}, documentEvents = {};
  const menu = {
    hidden: true, expanded: 'false',
    addEventListener: (event, fn) => { menuEvents[event] = fn; },
    getAttribute: () => menu.expanded,
    setAttribute: (_, value) => { menu.expanded = value; },
    focus: () => { menu.focused = true; },
  };
  vm.runInNewContext(script, {
    document: {body: {dataset: {}}, querySelector: s => s === '.nav-toggle' ? menu : null,
      getElementById: () => null, addEventListener: (event, fn) => { documentEvents[event] = fn; }},
    window: {setInterval: () => {}},
  });
  assert.equal(menu.hidden, false);
  menuEvents.click();
  assert.equal(menu.expanded, 'true');
  documentEvents.keydown({key: 'Escape'});
  assert.equal(menu.expanded, 'false');
  assert.equal(menu.focused, true);
  for (const fail of [false, true]) {
    const preview = {dataset: {url: '/api/personalization-preview'}}, reservation = {};
    const local = {
      document: {body: {dataset: {}}, querySelector: () => null,
        getElementById: id => id === 'personalization-preview' ? preview :
          id === 'personalization-reservation' ? reservation : null},
      window: {setInterval: () => {}}, AbortSignal,
      fetch: async url => {
        assert.equal(url, '/api/personalization-preview');
        return {ok: !fail, json: async () => ({eligible: 12, cached: 8, pending: 4, selected: 4, reservation: 100})};
      },
    };
    vm.runInNewContext(script, local);
    await new Promise(resolve => setImmediate(resolve));
    assert.match(preview.textContent, fail ? /读取失败/ : /12 条候选.*8 条已有.*4 条待评估/);
    if (!fail) {
      assert.equal(reservation.hidden, false);
      assert.match(reservation.textContent, /100 tokens/);
    }
  }
  let confReloads = 0, confTick;
  let confRunning = true;
  vm.runInNewContext(script, {
    document: {
      hidden: false,
      body: {dataset: {running: '0', run: 'r1', aiRunning: '0', aiRun: '::'}},
      querySelector: s => s === '[data-conference-busy]' ? {} : null,
      getElementById: () => null,
    },
    window: {setInterval: fn => { confTick = fn; }, location: {reload: () => { confReloads++; }}},
    AbortSignal,
    fetch: async () => ({
      ok: true,
      json: async () => ({
        running: false,
        last_run: {started: 'r1'},
        ai: {running: false, last: {}, last_result: {}},
        activity: {message: 'idle', collect_label: '立即采集'},
        cloud_conferences: {running: confRunning},
      }),
    }),
  });
  await confTick();
  assert.equal(confReloads, 0);
  confRunning = false;
  await confTick();
  assert.equal(confReloads, 1, 'cloud conference completion triggers refresh via unified polling');
  console.log('Polling progress, overlap protection, and completion refresh passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
