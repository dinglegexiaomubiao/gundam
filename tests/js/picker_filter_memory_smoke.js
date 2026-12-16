/* 选择器筛选记忆 冒烟校验（无需浏览器）
 *
 * 用法：node tests/js/picker_filter_memory_smoke.js [app.js 路径]
 *
 * 校验：
 *  - save/load/clear 按 kind 分档，写入 localStorage；
 *  - 只记忆筛选字段，不记忆 exclude/onPick/validate 等临时项；
 *  - openPicker 有记忆时恢复条件，无记忆时才套用支援词条；
 *  - 词条对象 cond 与 sorts 可完整往返；
 *  - 重置会清掉该类型记忆并重置控件；
 *  - 手动套用支援词条保留其他已记住条件。
 * 退出码 0 = 全部通过。
 */
const fs = require('fs');
const vm = require('vm');
const path = process.argv[2] || 'web/app.js';
const src = fs.readFileSync(path, 'utf8');

function makeEl(sel) {
  return {
    _sel: sel, style: {}, dataset: {}, value: '', textContent: '', innerHTML: '',
    className: '', hidden: false, checked: false, children: [],
    firstChild: null, parentNode: null, scrollTop: 0, scrollHeight: 0,
    _listeners: {}, _kids: new Map(),
    classList: {
      _s: new Set(),
      add(...c) { c.forEach((x) => this._s.add(x)); },
      remove(...c) { c.forEach((x) => this._s.delete(x)); },
      toggle(c, f) { if (f === undefined) { this._s.has(c) ? this._s.delete(c) : this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); },
    removeEventListener() {}, dispatchEvent() {},
    dispatch(t) { (this._listeners[t] || []).forEach((f) => f({ target: this, stopPropagation() {} })); },
    appendChild(c) { this.children.push(c); return c; },
    querySelector(s) { if (!this._kids.has(s)) this._kids.set(s, makeEl(s)); return this._kids.get(s); },
    querySelectorAll() { return []; },
    closest() { return null; },
    insertAdjacentHTML() {},
    remove() {}, removeChild() {},
    getBoundingClientRect() { return { width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 }; },
    focus() {}, blur() {}, click() {}, insertBefore() {},
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
  };
}

const els = new Map();
const document = {
  querySelector(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); },
  querySelectorAll() { return []; },
  getElementById(id) { return this.querySelector('#' + id); },
  createElement(tag) { return makeEl(tag); },
  addEventListener() {}, removeEventListener() {},
  body: makeEl('body'), documentElement: makeEl('html'), hidden: false,
};

const RESP = {
  '/api/series': [],
  '/api/tags?kind=unit': [], '/api/tags?kind=character': [], '/api/tags?kind=supporter': [],
  '/api/skillnames': [], '/api/support-labels': [], '/api/supporter-skillnames': [],
};
const LS = {};
const sandbox = {
  console, document,
  Intl, Math, JSON, Date, Promise, Object, Array, String, Number, Boolean, Set, Map, RegExp, Error,
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (f) => setTimeout(f, 0),
  localStorage: {
    getItem: (k) => (k in LS ? LS[k] : null),
    setItem: (k, v) => { LS[k] = String(v); },
    removeItem: (k) => { delete LS[k]; },
  },
  fetch: (url) => Promise.resolve({ ok: true, status: 200,
    json: async () => (RESP[url] !== undefined ? RESP[url] : { ok: true, teams: [], total: 0, items: [] }) }),
  alert() {}, confirm: () => true,
  publicSite: false, shelf: [], starRows: () => {},
  location: { href: 'http://x/', hash: '', search: '' },
  navigator: { userAgent: 'node' },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  URLSearchParams, encodeURIComponent, decodeURIComponent, isNaN, parseInt, parseFloat,
  addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

const TESTS = `(async () => {
  const url = (p) => urls.filter((u) => u.startsWith(p)).pop() || '';
  const qp = (u, k) => new URLSearchParams(u.split('?')[1] || '').get(k);
  __out = {};
  try { localStorage.removeItem(PICKER_MEM_KEY); } catch (_) {}

  // 1) 无记忆 + 支援词条 -> 自动套用 tags
  await openPicker('unit', () => {}, null, null, { defaultTags: ['高达', 'UC'] });
  __out.firstTags = pickerState.tags;
  __out.firstFromMemory = pickerState._fromMemory;

  // 2) 用户改条件并查询 -> 写入记忆（含 sort）
  pickerState.kind = 'unit';
  pickerState.rarity = '5';
  pickerState.type = '1';
  pickerState.match = 'or';
  pickerState.tags = '光束';
  pickerState.sorts = [{ k: 'attack', o: 'asc' }];
  pickerState.exclude = '9,8';
  pickerState.validate = () => true;
  savePickerFilterMemory('unit');
  const snap = JSON.parse(localStorage.getItem(PICKER_MEM_KEY)).unit;
  __out.savedKeys = Object.keys(snap).sort().join(',');
  __out.savedRarity = snap.rarity;
  __out.savedSort = JSON.stringify(snap.sorts);

  // 3) 重新打开 unit -> 恢复记忆，且不再被支援词条覆盖
  await openPicker('unit', () => {}, null, null, { defaultTags: ['不该覆盖'] });
  __out.restoredTags = pickerState.tags;
  __out.restoredRarity = pickerState.rarity;
  __out.restoredType = pickerState.type;
  __out.restoredMatch = pickerState.match;
  __out.restoredSort = JSON.stringify(pickerState.sorts);
  __out.restoredFromMemory = pickerState._fromMemory;
  __out.excludeReset = pickerState.exclude;
  __out.validateReset = pickerState.validate === null;

  // 4) pilot 分档独立：unit 记忆不影响 pilot
  await openPicker('pilot', () => {}, null, null, {});
  __out.pilotRarity = pickerState.rarity;
  __out.pilotTags = pickerState.tags;

  // 5) 手动套用支援词条：保留其他已记住条件
  pickerState._supTags = ['手动'];
  pickerState.rarity = '4';
  savePickerFilterMemory('pilot');
  $('#picker-apply-sup-tags').dispatch('click');
  __out.manualTags = pickerState.tags;
  __out.manualRarity = pickerState.rarity;

  // 6) 重置清除该类型记忆
  savePickerFilterMemory('pilot');
  $('#picker-reset').dispatch('click');
  const after = JSON.parse(localStorage.getItem(PICKER_MEM_KEY));
  __out.pilotMemCleared = !(after && after.pilot);
  __out.unitMemKept = !!(after && after.unit);
  __out.resetTags = pickerState.tags;

  // 7) 词条对象 cond 往返
  const cond = [{ tags: ['UC'], subs: [] }];
  pickerState.kind = 'unit';
  pickerState.cond = cond;
  savePickerFilterMemory('unit');
  await openPicker('unit', () => {}, null, null, {});
  __out.condRestored = JSON.stringify(pickerState.cond);
  return true;
})()`;

const ctx = vm.createContext(sandbox);
const p = vm.runInContext(src + '\n;__testPromise = ' + TESTS, ctx, { filename: 'app.js+test' });
Promise.resolve(ctx.__testPromise).then(() => {
  const o = ctx.__out || {};
  const checks = [
    ['无记忆时套用支援词条', o.firstTags === '高达,UC'],
    ['首次打开未标记沿用记忆', o.firstFromMemory === false],
    ['保存的记忆不含临时字段', !/exclude|validate|onPick|page|size/.test(o.savedKeys || '')],
    ['按类型分档写入', (o.savedKeys || '').includes('rarity')],
    ['记忆保存稀有度', o.savedRarity === '5'],
    ['记忆保存排序', o.savedSort === JSON.stringify([{ k: 'attack', o: 'asc' }])],
    ['再次打开恢复 tags', o.restoredTags === '光束'],
    ['再次打开恢复 rarity', o.restoredRarity === '5'],
    ['再次打开恢复 type', o.restoredType === '1'],
    ['再次打开恢复 match', o.restoredMatch === 'or'],
    ['再次打开恢复排序', o.restoredSort === JSON.stringify([{ k: 'attack', o: 'asc' }])],
    ['恢复后标记沿用记忆', o.restoredFromMemory === true],
    ['临时 exclude 不残留', o.excludeReset === ''],
    ['临时 validate 不残留', o.validateReset === true],
    ['pilot 与 unit 记忆独立', o.pilotRarity === '' && o.pilotTags === ''],
    ['手动套用支援词条生效', o.manualTags === '手动'],
    ['手动套用保留稀有度', o.manualRarity === '4'],
    ['重置清除该类型记忆', o.pilotMemCleared === true],
    ['重置不影响其他类型记忆', o.unitMemKept === true],
    ['重置清空 tags', o.resetTags === ''],
    ['cond 词条对象可往返', o.condRestored === JSON.stringify([{ tags: ['UC'], subs: [] }])],
  ];
  let bad = 0;
  for (const [name, ok] of checks) {
    console.log((ok ? 'PASS  ' : 'FAIL  ') + name);
    if (!ok) bad++;
  }
  console.log('---');
  console.log(bad ? 'SMOKE_FAILED=' + bad : 'SMOKE_OK');
  process.exit(bad ? 1 : 0);
}).catch((e) => { console.error(e); process.exit(1); });
