const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const html = fs.readFileSync('frontend/index.html', 'utf8');
const liteHtml = fs.readFileSync('lite-standalone/index.html', 'utf8');
for (const docHtml of [html, liteHtml]) {
  for (const script of docHtml.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)) {
    new vm.Script(script[1]);
  }
  assert.match(docHtml, /API Key 与 GitHub Token 仅保存在当前页面内存中/);
  assert.doesNotMatch(docHtml, /Key 只保存在本机浏览器 localStorage/);
  assert.doesNotMatch(docHtml, /配置与测试记录均存于 localStorage/);
}

assert.match(html, /id="hfssResumeBtn"[^>]*>恢复最近任务<\/button>/);
assert.doesNotMatch(html, /job\.id\.slice\(0,\s*8\)/);

const fdtdStart = html.indexOf('const VALID_JOB_STATUSES');
const fdtdEnd = html.indexOf('async function syncBackendData()');
assert(fdtdStart !== -1 && fdtdEnd > fdtdStart, 'missing FDTD section');
const fdtdCode = html.slice(fdtdStart, fdtdEnd);

const hfssStart = html.indexOf('const HFSS_STATUS =');
const hfssEnd = html.lastIndexOf('boot();');
assert(hfssStart !== -1 && hfssEnd > hfssStart, 'missing HFSS section');
const hfssCode = html.slice(hfssStart, hfssEnd);

function createStorage(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    getItem: key => (store.has(key) ? store.get(key) : null),
    setItem: (key, val) => store.set(key, String(val)),
    removeItem: key => store.delete(key)
  };
}

function createHarness({ fetchImpl, initialStorage = {}, nowFn = () => 1000 } = {}) {
  const elements = new Map();
  const sleepDelays = [];
  const calls = [];
  const toasts = [];
  const storage = createStorage(initialStorage);

  const getEl = id => {
    if (!elements.has(id)) {
      elements.set(id, {
        value: '320',
        innerHTML: '',
        textContent: '',
        disabled: false,
        style: {},
        addEventListener: () => {}
      });
    }
    return elements.get(id);
  };

  elements.set('#hfssProject', { value: 'C:/proj/ant.aedt', style: {} });
  elements.set('#hfssDesign', { value: 'HFSSDesign1', style: {} });
  elements.set('#hfssSetup', { value: 'Setup1', style: {} });
  elements.set('#hfssSweep', { value: '', style: {} });
  elements.set('#hfssTimeout', { value: '600', style: {} });
  elements.set('#hfssKind', { value: '', style: {} });

  const outputs = [
    { value: 'touchstone', checked: true },
    { value: 'convergence', checked: true }
  ];

  const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const escAttr = s => esc(s).replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  const context = {
    backendOnline: true,
    cfg: { offline: false, baseUrl: 'https://mock.example/v1', apiKey: 'test-key', model: 'mock' },
    lastFdtd: null,
    $: getEl,
    $$: selector => (selector === '.hfss-out' ? outputs : []),
    esc,
    escAttr,
    toast: msg => toasts.push(msg),
    renderFdtdSnapshot: () => {},
    parseTouchstone: () => ({}),
    analyzeSParams: () => ({}),
    renderSPlot: () => '<svg></svg>',
    localStorage: storage,
    Date: { now: nowFn },
    AbortController,
    setTimeout: (cb, ms) => {
      // 单次网络截止使用真正计时器，由请求结束的 finally 清除；退避使用虚拟等待。
      if (ms > 2000) return setTimeout(cb, ms);
      sleepDelays.push(ms);
      cb();
    },
    clearTimeout,
    fetch: async (url, options) => {
      calls.push({ url, options });
      return fetchImpl(url, options, calls.length - 1);
    }
  };

  vm.createContext(context);
  vm.runInContext(fdtdCode + '\n' + hfssCode, context);
  return { context, elements, sleepDelays, calls, toasts, storage };
}

async function testFdtdImmediateGetAndSuccessFailure() {
  // 1. POST queued -> immediately GET completed (no initial sleep)
  let h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: 'fdtd-job-1001', status: 'queued' }) };
      }
      return {
        ok: true,
        json: async () => ({ id: 'fdtd-job-1001', status: 'completed', result: { summary: { snapshots: [{ step: 0 }] } } })
      };
    }
  });
  await h.context.runFdtd1dUI();
  assert.equal(h.calls[0].url, '/api/jobs');
  assert.equal(JSON.parse(h.calls[0].options.body).solver, 'fdtd-1d');
  assert.equal(h.calls[1].url, '/api/jobs/fdtd-job-1001');
  assert.deepEqual(h.sleepDelays, [], 'FDTD should perform immediate GET without initial sleep');
  assert.equal(h.context.lastFdtd.snapshots.length, 1);
  assert.equal(h.elements.get('#fdtdRunBtn').disabled, false);
  assert.equal(h.elements.get('#fdtdDivBtn').disabled, false);

  // 2. Exponential backoff 50 -> 100 -> 200 -> 300 -> 300
  let pollIdx = 0;
  h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: 'fdtd-job-1002', status: 'queued' }) };
      }
      pollIdx += 1;
      if (pollIdx <= 5) {
        return { ok: true, json: async () => ({ id: 'fdtd-job-1002', status: 'running' }) };
      }
      return {
        ok: true,
        json: async () => ({ id: 'fdtd-job-1002', status: 'completed', result: { summary: { snapshots: [{ step: 0 }] } } })
      };
    }
  });
  await h.context.runFdtd1dUI();
  assert.deepEqual(h.sleepDelays, [50, 100, 200, 300, 300]);

  // 3. Failed terminal state
  h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: 'fdtd-job-fail', status: 'queued' }) };
      }
      return { ok: true, json: async () => ({ id: 'fdtd-job-fail', status: 'failed', error: 'solver failed' }) };
    }
  });
  await h.context.runFdtd1dUI();
  assert.match(h.elements.get('#fdtdStatus').innerHTML, /solver failed/);
  assert.equal(h.elements.get('#fdtdRunBtn').disabled, false);
  assert.equal(h.elements.get('#fdtdDivBtn').disabled, false);

  // 4. Invalid status payload rejected
  h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: 'fdtd-job-bad-1', status: 'queued' }) };
      }
      return { ok: true, json: async () => ({ id: 'fdtd-job-bad-1', status: 'bogus_status' }) };
    }
  });
  await h.context.runFdtd1dUI();
  assert.match(h.elements.get('#fdtdStatus').innerHTML, /fdtd-job-bad-1/);
  assert.doesNotMatch(h.elements.get('#fdtdStatus').innerHTML, /undefined/);
  assert.equal(h.elements.get('#fdtdRunBtn').disabled, false);
}

async function testHfssSubmitBackoffAndSemantics() {
  const fullId = 'hfss-full-uuid-12345678-abcd-ef99';
  let pollIdx = 0;
  const h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: fullId, status: 'queued' }) };
      }
      pollIdx += 1;
      if (pollIdx <= 4) {
        return { ok: true, json: async () => ({ id: fullId, status: 'running' }) };
      }
      return {
        ok: true,
        json: async () => ({
          id: fullId,
          status: 'completed',
          result: {
            summary: {
              convergence_status: 'converged',
              validation_status: 'passed_basic_checks',
              project_verified: true
            },
            artifacts: [
              { name: 'saved-network.s2p', url: '/dl/saved-network.s2p' },
              { name: 'convergence.json', url: '/dl/convergence.json' }
            ]
          }
        })
      };
    }
  });

  await h.context.runHfssUI();
  assert.deepEqual(h.sleepDelays, [250, 500, 1000, 2000], 'HFSS should immediately GET then backoff 250ms..2000ms');
  assert.equal(h.storage.getItem('emdoctor.hfss.lastJobId.v1'), fullId);
  assert.equal(h.elements.get('#hfssJobId').textContent, fullId);
  const resHtml = h.elements.get('#hfssResult').innerHTML;
  assert.match(resHtml, /端口幅相已核对/);
  assert.doesNotMatch(resHtml, /全部端口幅相一致/);
  assert.match(resHtml, /saved-network\.s2p/);
  assert.equal(h.elements.get('#hfssRunBtn').disabled, false);
  assert.equal(h.elements.get('#hfssResumeBtn').disabled, false);

  // Convergence-only verification wording
  await h.context.renderHfssResult({
    id: fullId,
    status: 'completed',
    result: {
      summary: { project_verified: true, convergence_status: 'converged', validation_status: 'passed_basic_checks' },
      artifacts: [{ name: 'convergence.json', url: '/dl/convergence.json' }]
    }
  }, 5);
  const convOnlyHtml = h.elements.get('#hfssResult').innerHTML;
  assert.match(convOnlyHtml, /保存结果已核对/);
  assert.doesNotMatch(convOnlyHtml, /端口幅相已核对/);
  assert.doesNotMatch(convOnlyHtml, /全部端口幅相一致/);
}

async function testHfssHttp500NoUndefined() {
  const fullId = 'hfss-500-full-uuid-9876543210';
  const h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: fullId, status: 'queued' }) };
      }
      return {
        ok: false,
        status: 500,
        json: async () => ({ detail: 'Internal Server Error' })
      };
    }
  });

  await h.context.runHfssUI();
  const statusHtml = h.elements.get('#hfssStatus').innerHTML;
  const resultHtml = h.elements.get('#hfssResult').innerHTML;
  assert.match(statusHtml, new RegExp(fullId));
  assert.match(statusHtml, /500/);
  assert.match(statusHtml, /可能仍在运行/);
  assert.doesNotMatch(statusHtml, /undefined/);
  assert.match(resultHtml, new RegExp(fullId));
  assert.doesNotMatch(resultHtml, /undefined/);
  for (const t of h.toasts) assert.doesNotMatch(t, /undefined/);
  assert.equal(h.elements.get('#hfssRunBtn').disabled, false);
  assert.equal(h.elements.get('#hfssResumeBtn').disabled, false);
}

async function testHfssFailedTerminalAndButtonReset() {
  const fullId = 'hfss-failed-full-uuid-22223333';
  const h = createHarness({
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: fullId, status: 'queued' }) };
      }
      return {
        ok: true,
        json: async () => ({
          id: fullId,
          status: 'failed',
          error: 'AEDT mesh error',
          result: {
            summary: { validation_status: 'failed' },
            artifacts: [{ name: 'solver.log', url: '/dl/solver.log' }]
          }
        })
      };
    }
  });

  await h.context.runHfssUI();
  const resHtml = h.elements.get('#hfssResult').innerHTML;
  const stHtml = h.elements.get('#hfssStatus').innerHTML;
  assert.match(resHtml, /失败/);
  assert.match(resHtml, /AEDT mesh error/);
  assert.match(resHtml, /solver\.log/);
  assert.match(stHtml, /失败/);
  assert.doesNotMatch(stHtml, /undefined/);
  assert(h.toasts.some(t => t.includes('失败') && !t.includes('undefined')));
  assert.equal(h.elements.get('#hfssRunBtn').disabled, false);
  assert.equal(h.elements.get('#hfssResumeBtn').disabled, false);
}

async function testHfssResumeGetOnlyAndInflightGuard() {
  const fullId = 'hfss-resume-full-uuid-44445555';
  let pollCount = 0;
  const h = createHarness({
    initialStorage: { 'emdoctor.hfss.lastJobId.v1': fullId },
    fetchImpl: async (url, options) => {
      assert(!options || !options.method || options.method === 'GET', 'Resume must not POST');
      pollCount += 1;
      if (pollCount === 1) {
        return { ok: true, json: async () => ({ id: fullId, status: 'running' }) };
      }
      return {
        ok: true,
        json: async () => ({
          id: fullId,
          status: 'completed',
          result: { summary: { convergence_status: 'converged', validation_status: 'passed_basic_checks' }, artifacts: [{ name: 'results.zip', url: '/dl/results.zip' }] }
        })
      };
    }
  });

  h.context.restoreHfssLastJobUI();
  assert.equal(h.elements.get('#hfssJobId').textContent, fullId);

  await h.context.resumeHfssUI();
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[0].url, '/api/jobs/' + fullId);
  assert.equal(h.calls[1].url, '/api/jobs/' + fullId);
  assert.deepEqual(h.sleepDelays, [250]);
  assert.match(h.elements.get('#hfssResult').innerHTML, /results\.zip/);
  assert.equal(h.elements.get('#hfssRunBtn').disabled, false);
  assert.equal(h.elements.get('#hfssResumeBtn').disabled, false);

  // Inflight guard shared between submit and resume
  let releaseFetch;
  const gate = new Promise(r => { releaseFetch = r; });
  const g = createHarness({
    initialStorage: { 'emdoctor.hfss.lastJobId.v1': 'existing-job-id' },
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        await gate;
        return { ok: true, json: async () => ({ id: 'new-inflight-id', status: 'completed', result: { summary: {} } }) };
      }
      return { ok: true, json: async () => ({ id: 'new-inflight-id', status: 'completed', result: { summary: {} } }) };
    }
  });
  const firstRun = g.context.runHfssUI();
  assert.equal(g.elements.get('#hfssRunBtn').disabled, true);
  assert.equal(g.elements.get('#hfssResumeBtn').disabled, true);
  await g.context.resumeHfssUI();
  await g.context.runHfssUI();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(g.calls.length, 1, 'Inflight guard should prevent parallel submit/resume');
  releaseFetch();
  await firstRun;
  assert.equal(g.elements.get('#hfssRunBtn').disabled, false);
  assert.equal(g.elements.get('#hfssResumeBtn').disabled, false);
}

async function testHfssInvalidResponseAndDeadlineTimeout() {
  // Invalid status / mismatched ID rejected
  for (const badPayload of [
    { id: 'hfss-bad-id-6666', status: 'invalid_state' },
    { id: 'wrong-id', status: 'completed' },
    {}
  ]) {
    const h = createHarness({
      fetchImpl: async (url, options) => {
        if (options && options.method === 'POST') {
          return { ok: true, json: async () => ({ id: 'hfss-bad-id-6666', status: 'queued' }) };
        }
        return { ok: true, json: async () => badPayload };
      }
    });
    await h.context.runHfssUI();
    assert.match(h.elements.get('#hfssStatus').innerHTML, /hfss-bad-id-6666/);
    assert.doesNotMatch(h.elements.get('#hfssStatus').innerHTML, /undefined/);
    assert.equal(h.elements.get('#hfssRunBtn').disabled, false);
    assert.equal(h.elements.get('#hfssResumeBtn').disabled, false);
  }

  // Deadline timeout stops tracking without cancelling job
  let now = 1000;
  const fullId = 'hfss-timeout-full-id-7777';
  const t = createHarness({
    nowFn: () => now,
    fetchImpl: async (url, options) => {
      if (options && options.method === 'POST') {
        return { ok: true, json: async () => ({ id: fullId, status: 'queued' }) };
      }
      now += 2 * 60 * 60 * 1000 + 10;
      return { ok: true, json: async () => ({ id: fullId, status: 'running' }) };
    }
  });
  await t.context.runHfssUI();
  assert(t.calls.every(c => !c.url.includes('cancel') && (!c.options || c.options.method !== 'DELETE')), 'Timeout must not cancel job');
  assert.match(t.elements.get('#hfssStatus').innerHTML, new RegExp(fullId));
  assert.match(t.elements.get('#hfssStatus').innerHTML, /未取消任务/);
  assert.equal(t.storage.getItem('emdoctor.hfss.lastJobId.v1'), fullId);
  assert.equal(t.elements.get('#hfssRunBtn').disabled, false);
  assert.equal(t.elements.get('#hfssResumeBtn').disabled, false);
}

async function testRequestTimeoutAndTimingDisplay() {
  const h = createHarness({
    fetchImpl: async (url, options) => {
      if (options.signal.aborted) {
        const error = new Error('aborted');
        error.name = 'AbortError';
        throw error;
      }
      return new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted'))));
    }
  });
  await assert.rejects(h.context.fetchJobStatus('slow-job', 5), /单次请求超时.*slow-job.*可能仍在运行/);
  const timingHtml = h.context.renderHfssTimings({ unit: 'ms', host: { stages: { process_wait: 83000 } },
    aedt: { stages: { analyze: 63000, '<unsafe>': 1, invalid: NaN }, failed_stage: 'analyze' } });
  assert.match(timingHtml, /83\.000 秒/);
  assert.match(timingHtml, /Analyze 求解调用/);
  assert.match(timingHtml, /不能相加/);
  assert.match(timingHtml, /未完成/);
  assert.match(timingHtml, /&lt;unsafe&gt;/);
  assert.doesNotMatch(timingHtml, /NaN|<unsafe>/);
  assert.equal(h.context.renderHfssTimings(null), '');
}

async function testAgentPreviewExecuteReportAndRestore() {
  const plan = { id: 'plan-1', status: 'ready', project_id: 'A', solver: 'fdtd-1d', params: { nx: 100, steps: 40 }, explanation: '验证 FDTD' };
  const terminal = { id: 'job-agent-1', status: 'completed', result: { summary: { max_abs_e: .5, snapshots: [] }, artifacts: [] } };
  const h = createHarness({ fetchImpl: async (url, options) => {
    if (url === '/api/agent/plans') return { ok: true, json: async () => plan };
    if (url.endsWith('/execute')) return { ok: true, json: async () => ({ id: terminal.id, status: 'queued' }) };
    if (url === '/api/jobs/job-agent-1') return { ok: true, json: async () => terminal };
    if (url.endsWith('/report')) return { ok: true, json: async () => ({ job: terminal, conclusion: '真实计算已完成', memory_saved: true }) };
    return { ok: true, json: async () => plan };
  } });
  h.context.$('#agentPrompt').value = '运行一维 FDTD';
  await h.context.generateAgentPlan();
  assert.equal(h.calls.length, 1, '生成方案不能启动求解');
  assert.match(h.elements.get('#agentOutput').innerHTML, /100/);
  assert.equal(h.elements.get('#agentExecuteBtn').disabled, false);
  assert.equal(h.storage.getItem('emdoctor.agent.lastPlan.v1'), plan.id);
  await h.context.executeAgentPlan();
  assert.equal(h.calls.filter(c => c.url.endsWith('/execute')).length, 1);
  assert.match(h.elements.get('#agentStatus').textContent, /真实计算已完成.*项目/);
  assert.match(h.elements.get('#agentOutput').innerHTML, /job-agent-1/);
  assert.equal(h.elements.get('#agentPlanBtn').disabled, false);
  const count = h.calls.length;
  await h.context.restoreAgentPlan();
  assert.equal(h.calls.length, count + 1);
  assert.equal(h.calls.at(-1).options.method, undefined, '恢复方案只读取已有方案');

  const failed = createHarness({ initialStorage: { 'emdoctor.agent.lastPlan.v1': plan.id },
    fetchImpl: async url => {
      if (url.endsWith('/execute')) throw new Error('network down');
      return { ok: true, json: async () => plan };
    } });
  await failed.context.restoreAgentPlan();
  await failed.context.executeAgentPlan();
  assert.match(failed.elements.get('#agentStatus').textContent, /恢复此方案/);
  assert.equal(failed.elements.get('#agentExecuteBtn').disabled, false);
  assert.equal(failed.storage.getItem('emdoctor.agent.lastPlan.v1'), plan.id);
}

async function testOptionalRFAnalysisUsesRealEndpoint() {
  const h = createHarness({ fetchImpl: async (url, options) => {
    assert.equal(url, '/api/solvers/rf-analysis');
    assert.equal(JSON.parse(options.body).filename, 'sample.s3p');
    return { ok: true, json: async () => ({ engine: 'scikit-rf', n_ports: 3, note: '<test>' }) };
  } });
  await h.context.analyzeRFFile({ size: 100, name: 'sample.s3p', text: async () => '# test' });
  assert.match(h.elements.get('#rfAnalysisResult').innerHTML, /scikit-rf/);
  assert.match(h.elements.get('#rfAnalysisResult').innerHTML, /&lt;test&gt;/);
}

function createFullPageHarness(docHtml, { fetchImpl, initialLocal = {}, initialSession = {} } = {}) {
  const local = createStorage(initialLocal);
  const session = createStorage(initialSession);
  const byId = new Map();
  const calls = [];
  const toasts = [];
  const docListeners = new Map();

  function makeClassList(initial = []) {
    const set = new Set(initial);
    return {
      add: (...cls) => cls.forEach(c => set.add(c)),
      remove: (...cls) => cls.forEach(c => set.delete(c)),
      toggle: (c, force) => {
        if (force === undefined) return set.has(c) ? (set.delete(c), false) : (set.add(c), true);
        if (force) set.add(c); else set.delete(c);
        return !!force;
      },
      contains: c => set.has(c)
    };
  }

  function makeEl(tag = 'div', id = '', attrs = {}) {
    const listeners = new Map();
    const children = [];
    const el = {
      tagName: tag.toUpperCase(),
      id,
      value: attrs.value || '',
      checked: !!attrs.checked,
      disabled: false,
      innerHTML: '',
      innerText: '',
      textContent: attrs.textContent || '',
      scrollTop: 0,
      style: {},
      dataset: Object.assign({}, attrs.dataset || {}),
      children,
      classList: makeClassList(attrs.classes || []),
      setAttribute: (k, v) => { el[k] = String(v); },
      getAttribute: k => (el[k] !== undefined ? String(el[k]) : null),
      appendChild: child => { children.push(child); return child; },
      scrollIntoView: () => {},
      addEventListener: (type, fn) => {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      dispatchEvent: async ev => {
        const event = Object.assign({ type: ev.type || ev, target: el, preventDefault: () => {} }, typeof ev === 'string' ? {} : ev);
        const list = listeners.get(event.type) || [];
        for (const fn of list) await fn(event);
      },
      click: async () => { await el.dispatchEvent('click'); },
      querySelector: sel => queryInEl(el, sel),
      querySelectorAll: sel => queryAllInEl(el, sel)
    };
    el.parentElement = el;
    el.closest = () => null;
    return el;
  }

  function ensureEl(id, tag = 'div', attrs = {}) {
    if (!byId.has(id)) byId.set(id, makeEl(tag, id, attrs));
    return byId.get(id);
  }

  // Extract preset buttons from actual HTML
  const presetBtns = [];
  for (const m of docHtml.matchAll(/<button\s+class="preset-btn"\s+data-base="([^"]*)"\s+data-model="([^"]*)">([^<]*)<\/button>/g)) {
    presetBtns.push(makeEl('button', '', { dataset: { base: m[1], model: m[2] }, textContent: m[3], classes: ['preset-btn'] }));
  }
  assert(presetBtns.length >= 4, 'Expected preset buttons in HTML');

  const cfgPresets = ensureEl('cfgPresets');
  cfgPresets.children.push(...presetBtns);

  const cfgStatus = ensureEl('cfgStatus', 'span');
  const toastEl = ensureEl('toast', 'div');
  const stDot = ensureEl('stDot', 'span');
  const stTxt = ensureEl('stTxt', 'span');
  const modePill = ensureEl('modePill', 'span');
  const modelPill = ensureEl('modelPill', 'span');

  const expTopic = ensureEl('expTopic', 'select');
  expTopic.value = 'T1';
  const expNo = ensureEl('expNo', 'input');
  const expBrief = ensureEl('expBrief', 'div');
  const expCoarsePre = ensureEl('expCoarsePre', 'pre');
  const expFinePre = ensureEl('expFinePre', 'pre');
  const expCoarse = ensureEl('expCoarse', 'div');
  const expFine = ensureEl('expFine', 'div');
  const expScoreCard = ensureEl('expScoreCard', 'div');
  const expScore = ensureEl('expScore', 'div');
  const expNote = ensureEl('expNote', 'textarea');
  const expSim = ensureEl('expSim', 'span');
  const expStatus = ensureEl('expStatus', 'span');
  const expRun = ensureEl('expRun', 'button');
  const expRepeat = ensureEl('expRepeat', 'button');
  const expCancel = ensureEl('expCancel', 'button');

  const scrollEl = makeEl('div', '', { classes: ['scroll'] });

  function queryAllInEl(root, sel) {
    if (sel === '#cfgPresets .preset-btn') return presetBtns;
    if (sel.startsWith('#')) {
      const m = sel.match(/^#([A-Za-z0-9_-]+)$/);
      if (m) return [ensureEl(m[1])];
    }
    return [];
  }
  function queryInEl(root, sel) {
    if (sel === '.scroll') return scrollEl;
    if (sel.startsWith('#')) {
      const m = sel.match(/^#([A-Za-z0-9_-]+)$/);
      if (m) return ensureEl(m[1]);
    }
    if (sel === 'code') return makeEl('code');
    return null;
  }

  const docObj = {
    documentElement: makeEl('html'),
    querySelector: sel => queryInEl(null, sel),
    querySelectorAll: sel => queryAllInEl(null, sel),
    createElement: tag => makeEl(tag),
    addEventListener: (type, fn) => {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    }
  };

  const scripts = [...docHtml.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)].map(m => m[1]);
  const mainScript = scripts.at(-1);
  assert(mainScript && mainScript.includes('function boot()'), 'Expected main script');

  const ctx = {
    document: docObj,
    window: { scrollTo: () => {}, addEventListener: () => {}, matchMedia: () => ({ matches: false }) },
    location: { hash: '' },
    history: { replaceState: () => {} },
    navigator: { clipboard: { writeText: async () => {} } },
    localStorage: local,
    sessionStorage: session,
    URL,
    TextDecoder,
    AbortController,
    Blob,
    console,
    setTimeout,
    clearTimeout,
    matchMedia: () => ({ matches: false }),
    fetch: async (url, options = {}) => {
      if (url === '/api/health') return { ok: false, json: async () => null };
      calls.push({ url, options });
      if (!fetchImpl) return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ choices: [{ message: { content: '连通' } }] }) };
      return fetchImpl(url, options, calls.length - 1);
    }
  };
  ctx.window.document = docObj;

  vm.createContext(ctx);
  vm.runInContext(mainScript + `
    ;Object.defineProperty(globalThis, 'cfg', { get: () => cfg, set: v => { cfg = v; }, configurable: true });
    if (typeof backendOnline !== 'undefined') {
      Object.defineProperty(globalThis, 'backendOnline', { get: () => backendOnline, set: v => { backendOnline = v; }, configurable: true });
    }
  `, ctx);
  // Spy toast text
  const origToast = ctx.toast;
  ctx.toast = msg => { toasts.push(msg); return origToast(msg); };

  return { ctx, local, session, byId, presetBtns, calls, toasts, ensureEl };
}

async function testSecurityAndCredentialPoliciesForPage(name, docHtml) {
  // 1. Legacy credential stripping while preserving other preferences + memory-only save
  let h = createFullPageHarness(docHtml, {
    initialLocal: {
      'emdoctor.cfg.v1': JSON.stringify({
        baseUrl: 'https://api.moonshot.cn/v1/',
        apiKey: 'sk-legacy-persisted-key',
        ghToken: 'ghp-legacy-persisted-token',
        model: 'moonshot-v1-8k',
        temp: 0.65,
        offline: true,
        stream: false
      })
    },
    initialSession: {
      'emdoctor.cfg.v1': JSON.stringify({ apiKey: 'sk-session-leak' })
    }
  });

  assert.equal(h.ctx.cfg.apiKey, '', `${name}: apiKey must be stripped on load`);
  assert.equal(h.ctx.cfg.ghToken, '', `${name}: ghToken must be stripped on load`);
  assert.equal(h.ensureEl('cfgKey').value, '', `${name}: cfgKey UI must be empty on load`);
  assert.equal(h.ensureEl('cfgGhToken').value, '', `${name}: cfgGhToken UI must be empty on load`);
  assert.equal(h.ctx.cfg.baseUrl, 'https://api.moonshot.cn/v1', `${name}: non-secret baseUrl preserved`);
  assert.equal(h.ctx.cfg.model, 'moonshot-v1-8k', `${name}: model preserved`);
  assert.equal(h.ctx.cfg.temp, 0.65, `${name}: temp preserved`);
  assert.equal(h.ctx.cfg.offline, true, `${name}: offline preserved`);
  assert.equal(h.ctx.cfg.stream, false, `${name}: stream preserved`);

  const cleanedStorage = JSON.parse(h.local.getItem('emdoctor.cfg.v1'));
  assert.equal('apiKey' in cleanedStorage, false, `${name}: cleaned localStorage must not contain apiKey`);
  assert.equal('ghToken' in cleanedStorage, false, `${name}: cleaned localStorage must not contain ghToken`);
  assert.equal(cleanedStorage.model, 'moonshot-v1-8k');
  assert.equal(h.session.getItem('emdoctor.cfg.v1'), null, `${name}: sessionStorage credential entry removed`);

  // Save credentials in memory and verify never persisted to localStorage or sessionStorage
  h.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  await h.ensureEl('cfgBase').dispatchEvent('input');
  h.ensureEl('cfgKey').value = 'sk-memory-only-abc123';
  await h.ensureEl('cfgKey').dispatchEvent('input');
  h.ensureEl('cfgGhToken').value = 'ghp-memory-only-xyz789';
  h.ensureEl('cfgOffline').checked = false;
  await h.ensureEl('cfgSave').click();

  assert.equal(h.ctx.cfg.apiKey, 'sk-memory-only-abc123');
  assert.equal(h.ctx.cfg.ghToken, 'ghp-memory-only-xyz789');
  const savedJson = h.local.getItem('emdoctor.cfg.v1');
  assert.doesNotMatch(savedJson, /sk-memory-only-abc123|ghp-memory-only-xyz789|apiKey|ghToken/);
  assert.equal(h.session.getItem('emdoctor.cfg.v1'), null);

  // 2. Switching Base URL (preset, manual input, programmatic without event, direct cfg mutation) must NOT reuse old key
  // 2a. Preset switch clears #cfgKey and prevents #cfgTest from sending old key
  const qwenPreset = h.presetBtns.find(b => b.dataset.base.includes('dashscope'));
  assert(qwenPreset, `${name}: Qwen preset must exist`);
  await qwenPreset.click();
  assert.equal(h.ensureEl('cfgKey').value, '', `${name}: preset switch must clear cfgKey input`);
  await h.ensureEl('cfgTest').click();
  assert.equal(h.calls.length, 0, `${name}: cfgTest after preset switch without new key must not fetch`);
  assert.match(h.ensureEl('cfgStatus').innerHTML, /API Key/);

  // 2b. Manual input event clears #cfgKey
  h.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  h.ensureEl('cfgKey').value = 'sk-deepseek-manual-111';
  await h.ensureEl('cfgKey').dispatchEvent('input');
  await h.ensureEl('cfgSave').click();
  assert.equal(h.ctx.cfg.apiKey, 'sk-deepseek-manual-111');

  h.ensureEl('cfgBase').value = 'https://api.openai.com/v1';
  await h.ensureEl('cfgBase').dispatchEvent('input');
  assert.equal(h.ensureEl('cfgKey').value, '', `${name}: manual baseUrl input must clear cfgKey`);

  // 2c. Programmatic #cfgBase change WITHOUT input event must still block old key on #cfgTest and #cfgSave
  h.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  h.ensureEl('cfgKey').value = 'sk-deepseek-manual-222';
  await h.ensureEl('cfgKey').dispatchEvent('input');
  await h.ensureEl('cfgSave').click();

  h.ensureEl('cfgBase').value = 'https://api.openai.com/v1'; // no input event! #cfgKey still holds old key
  await h.ensureEl('cfgTest').click();
  assert.equal(h.calls.length, 0, `${name}: cfgTest must refuse stale key even without input event`);
  assert.equal(h.ensureEl('cfgKey').value, '');

  h.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  h.ensureEl('cfgKey').value = 'sk-deepseek-manual-333';
  await h.ensureEl('cfgKey').dispatchEvent('input');
  await h.ensureEl('cfgSave').click();
  h.ensureEl('cfgBase').value = 'https://api.openai.com/v1'; // no input event!
  await h.ensureEl('cfgSave').click();
  assert.equal(h.ctx.cfg.baseUrl, 'https://api.openai.com/v1');
  assert.equal(h.ctx.cfg.apiKey, '', `${name}: cfgSave must clear stale key when baseUrl changes without event`);

  // 2d. Direct cfg.baseUrl mutation guard in chatMessages
  h.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  h.ensureEl('cfgKey').value = 'sk-ds-direct-444';
  await h.ensureEl('cfgKey').dispatchEvent('input');
  await h.ensureEl('cfgSave').click();
  await h.ctx.chatMessages([{ role: 'user', content: 'hi' }]);
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].options.redirect, 'error', `${name}: model fetch must pass redirect: 'error'`);

  h.ctx.cfg.baseUrl = 'https://evil-direct.example/v1'; // direct mutation leaving old apiKey
  await assert.rejects(
    h.ctx.chatMessages([{ role: 'user', content: 'hi' }]),
    /Base URL 已切换|禁止沿用旧模型密钥/
  );
  assert.equal(h.calls.length, 1, `${name}: direct cfg.baseUrl mutation must not send old key`);
  assert.equal(h.ctx.cfg.apiKey, '');

  // 3. Async switching scenarios
  let resolveSlowTest;
  let slowSignalAborted = false;
  const asyncH = createFullPageHarness(docHtml, {
    fetchImpl: (url, options, idx) => {
      if (idx === 0) {
        options.signal.addEventListener('abort', () => { slowSignalAborted = true; });
        return new Promise(resolve => {
          resolveSlowTest = () => resolve({
            ok: true,
            status: 200,
            headers: { get: () => 'application/json' },
            json: async () => ({ choices: [{ message: { content: '旧测试结果' } }] })
          });
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ choices: [{ message: { content: '新测试结果' } }] })
      });
    }
  });
  asyncH.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  asyncH.ensureEl('cfgKey').value = 'sk-async-1';
  await asyncH.ensureEl('cfgKey').dispatchEvent('input');
  await asyncH.ensureEl('cfgSave').click();

  const slowTestPromise = asyncH.ensureEl('cfgTest').click();
  // While slow test is in flight, switch Base URL via preset & save new key
  const kimiPreset = asyncH.presetBtns.find(b => b.dataset.base.includes('moonshot'));
  await kimiPreset.click();
  assert.equal(slowSignalAborted, true, `${name}: switching Base URL must abort in-flight cfgTest`);
  assert.equal(asyncH.ensureEl('cfgKey').value, '');
  asyncH.ensureEl('cfgKey').value = 'sk-async-2';
  await asyncH.ensureEl('cfgKey').dispatchEvent('input');
  await asyncH.ensureEl('cfgSave').click();

  // Start second test on new Base URL, then resolve first slow test late
  await asyncH.ensureEl('cfgTest').click();
  resolveSlowTest();
  await slowTestPromise;
  assert.match(asyncH.ensureEl('cfgStatus').textContent, /新测试结果/, `${name}: stale cfgTest must not overwrite newer status`);
  assert.doesNotMatch(asyncH.ensureEl('cfgStatus').textContent, /旧测试结果/);
  assert.equal(asyncH.ctx.cfg.baseUrl, 'https://api.moonshot.cn/v1', `${name}: stale cfgTest must not rollback cfg.baseUrl`);
  assert.equal(asyncH.ctx.cfg.apiKey, 'sk-async-2', `${name}: stale cfgTest must not rollback cfg.apiKey`);

  // Async runRepeat mid-flight Base URL switch stops further calls
  const repH = createFullPageHarness(docHtml, {
    fetchImpl: async () => {
      // Switch cfg.baseUrl mid-run
      repH.ctx.cfg.baseUrl = 'https://api.moonshot.cn/v1';
      return {
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ choices: [{ message: { content: 'rep1' } }] })
      };
    }
  });
  repH.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  repH.ensureEl('cfgKey').value = 'sk-rep-1';
  await repH.ensureEl('cfgKey').dispatchEvent('input');
  await repH.ensureEl('cfgSave').click();
  await repH.ctx.runRepeat();
  assert.equal(repH.calls.length, 1, `${name}: runRepeat must abort remaining iterations after Base URL switch`);
  assert.match(repH.ensureEl('expFine').innerHTML, /接口地址已切换/);

  // 4. URL validation (HTTPS or loopback HTTP only; reject userinfo, query, fragment, backslash, etc.)
  const urlH = createFullPageHarness(docHtml);
  for (const goodUrl of [
    'https://api.deepseek.com/v1/',
    'http://127.0.0.1:8787/v1',
    'http://localhost:8000/v1',
    'http://[::1]:8787/v1'
  ]) {
    const normalized = urlH.ctx.normalizeBaseUrl(goodUrl);
    assert(normalized.startsWith('https://') || normalized.startsWith('http://'));
  }

  const badUrls = [
    'http://api.deepseek.com/v1',
    'http://192.168.1.20:8080/v1',
    'http://localhost.evil.com/v1',
    'http://127.0.0.1.evil.com/v1',
    'https://user:pass@api.deepseek.com/v1',
    'https://@api.deepseek.com/v1',
    'https://api.deepseek.com/v1?token=1',
    'https://api.deepseek.com/v1?',
    'https://api.deepseek.com/v1#frag',
    'https://api.deepseek.com/v1#',
    'ftp://api.deepseek.com/v1',
    'javascript:alert(1)',
    'https://api.deepseek.com\\@evil.com/v1'
  ];
  for (const bad of badUrls) {
    assert.throws(() => urlH.ctx.normalizeBaseUrl(bad), `${name}: should reject ${bad}`);
    urlH.ensureEl('cfgBase').value = bad;
    urlH.ensureEl('cfgKey').value = 'sk-valid';
    await urlH.ensureEl('cfgTest').click();
    assert.equal(urlH.calls.length, 0, `${name}: cfgTest must not fetch bad URL ${bad}`);
  }

  // 5. Redirect blocking
  const redirH = createFullPageHarness(docHtml, {
    fetchImpl: async () => ({ ok: false, status: 302, redirected: true, headers: { get: () => 'text/plain' }, text: async () => '' })
  });
  redirH.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  redirH.ensureEl('cfgKey').value = 'sk-redir-test';
  await redirH.ensureEl('cfgKey').dispatchEvent('input');
  await redirH.ensureEl('cfgSave').click();
  await assert.rejects(redirH.ctx.chatMessages([{ role: 'user', content: 'hi' }]), /重定向/);

  // 6. Upstream error echoing API key must NOT be displayed
  const secretKey = 'sk-secret-echo-987654321';
  for (const leakBody of [
    `Incorrect API key provided: ${secretKey}`,
    `Authorization: Bearer ${secretKey}`,
    `Invalid key: ${secretKey.slice(0, 6)}****${secretKey.slice(-4)}`,
    '{"error":{"message":"bad bearer sk-another-leaked-token-12345"}}'
  ]) {
    const errH = createFullPageHarness(docHtml, {
      fetchImpl: async () => ({
        ok: false,
        status: 401,
        redirected: false,
        headers: { get: () => 'application/json' },
        text: async () => leakBody
      })
    });
    errH.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
    errH.ensureEl('cfgKey').value = secretKey;
    await errH.ensureEl('cfgKey').dispatchEvent('input');
    await errH.ensureEl('cfgSave').click();
    await errH.ensureEl('cfgTest').click();
    const stHtml = errH.ensureEl('cfgStatus').innerHTML;
    assert.match(stHtml, /401/);
    assert.doesNotMatch(stHtml, /sk-secret-echo-987654321|sk-another-leaked-token-12345|sk-sec/);
  }

  // Non-secret upstream errors still preserve status and helpful message
  const normalErrH = createFullPageHarness(docHtml, {
    fetchImpl: async () => ({
      ok: false,
      status: 404,
      redirected: false,
      headers: { get: () => 'text/plain' },
      text: async () => 'model_not_found'
    })
  });
  normalErrH.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  normalErrH.ensureEl('cfgKey').value = 'sk-normal-err-key';
  await normalErrH.ensureEl('cfgKey').dispatchEvent('input');
  await normalErrH.ensureEl('cfgSave').click();
  await normalErrH.ensureEl('cfgTest').click();
  assert.match(normalErrH.ensureEl('cfgStatus').innerHTML, /404.*model_not_found/);

  // SSE error echoing key is sanitized too
  const sseErrH = createFullPageHarness(docHtml, {
    fetchImpl: async () => {
      const chunk = new TextEncoder().encode(`data: {"error":{"message":"Invalid key ${secretKey}"}}\n\n`);
      let readOnce = false;
      return {
        ok: true,
        status: 200,
        redirected: false,
        headers: { get: () => 'text/event-stream' },
        body: {
          getReader: () => ({
            read: async () => {
              if (readOnce) return { done: true, value: undefined };
              readOnce = true;
              return { done: false, value: chunk };
            }
          })
        }
      };
    }
  });
  sseErrH.ensureEl('cfgBase').value = 'https://api.deepseek.com/v1';
  sseErrH.ensureEl('cfgKey').value = secretKey;
  await sseErrH.ensureEl('cfgKey').dispatchEvent('input');
  await sseErrH.ensureEl('cfgSave').click();
  await assert.rejects(
    sseErrH.ctx.chatMessages([{ role: 'user', content: 'hi' }], { onChunk: () => {} }),
    err => !err.message.includes(secretKey) && /隐藏/.test(err.message)
  );
}

async function testSecurityAndCredentialPolicies() {
  await testSecurityAndCredentialPoliciesForPage('frontend/index.html', html);
  await testSecurityAndCredentialPoliciesForPage('lite-standalone/index.html', liteHtml);

  // Also verify frontend/index.html backendOnline /api/chat + generateAgentPlan secret error sanitization & URL checks
  const secKey = 'sk-backend-agent-secret-777';
  const feH = createFullPageHarness(html, {
    fetchImpl: async url => {
      if (url === '/api/agent/plans') {
        return { ok: false, status: 400, json: async () => ({ detail: `upstream failed for ${secKey}` }) };
      }
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ text: 'ok' }) };
    }
  });
  feH.ctx.backendOnline = true;
  feH.ctx.cfg.apiKey = secKey;
  feH.ctx.cfg.baseUrl = 'https://api.deepseek.com/v1';
  feH.ensureEl('agentPrompt').value = '测试';
  feH.ensureEl('agentProjectId').value = 'proj-sec';
  await feH.ctx.generateAgentPlan();
  assert.doesNotMatch(feH.ensureEl('agentStatus').textContent, /sk-backend-agent-secret-777/);
  assert.match(feH.ensureEl('agentStatus').textContent, /隐藏/);
}

(async () => {
  await testFdtdImmediateGetAndSuccessFailure();
  await testHfssSubmitBackoffAndSemantics();
  await testHfssHttp500NoUndefined();
  await testHfssFailedTerminalAndButtonReset();
  await testHfssResumeGetOnlyAndInflightGuard();
  await testHfssInvalidResponseAndDeadlineTimeout();
  await testRequestTimeoutAndTimingDisplay();
  await testAgentPreviewExecuteReportAndRestore();
  await testOptionalRFAnalysisUsesRealEndpoint();
  await testSecurityAndCredentialPolicies();
  console.log('Frontend queue/polling/recovery/validation, credential/URL security, and script syntax PASS');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
