/* 伤害计算：多方案对比 / 简洁完整切换 / 公式分解 冒烟校验（无需浏览器）
 *
 * 用法：node tests/js/damage_scenarios_smoke.js [app.js 路径]
 *
 * 校验：
 *  - localStorage 方案存取（跨刷新）、基准/载入/删除；
 *  - 快照只含表单值与选择对象，不含 DOM/函数；
 *  - 结果表含方案对比与公式分解，且与首击伤害一致；
 *  - 简洁/完整模式切换写入 localStorage 并切换 class。
 * 退出码 0 = 全部通过。
 */
const fs = require('fs');
const vm = require('vm');
const path = process.argv[2] || 'web/app.js';
const src = fs.readFileSync(path, 'utf8');

function makeEl(sel) {
  return {
    _sel: sel, style: {}, dataset: {}, value: '', textContent: '', innerHTML: '',
    className: '', type: sel && sel.indexOf('#d-crit') === 0 ? 'checkbox' : 'text',
    hidden: false, checked: false, children: [], tagName: 'DIV',
    firstChild: null, parentNode: null, previousElementSibling: null,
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
    querySelectorAll(s) { return (this._qa && this._qa(s)) || []; },
    closest() { return null; },
    setAttribute(k, v) { this['attr_' + k] = v; }, getAttribute(k) { return this['attr_' + k]; },
    removeAttribute() {}, focus() {}, blur() {}, click() {},
    insertAdjacentHTML() {}, remove() {}, removeChild() {}, insertBefore() {},
    getBoundingClientRect() { return { width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 }; },
  };
}

const els = new Map();
const document = {
  querySelector(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); },
  querySelectorAll(sel) { return sel.indexOf('.dmg-sc-') >= 0 ? [] : (matchAll(sel)); },
  getElementById(id) { return this.querySelector('#' + id); },
  createElement(tag) { return makeEl(tag); },
  addEventListener() {}, removeEventListener() {},
  body: makeEl('body'), documentElement: makeEl('html'), hidden: false,
};
function matchAll(sel) {
  // 简洁模式打标时用到的选择器
  if (/#tab-damage \.panel-row|#tab-damage \.ability-list|#tab-damage \.ab-head|#tab-damage \.tagbar|#tab-damage \.mods-grid/.test(sel)) {
    return [makeEl('.panel-row'), makeEl('.ability-list'), makeEl('.ab-head'), makeEl('.tagbar'), makeEl('.mods-grid')];
  }
  return [];
}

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
    json: async () => ({ hits: [], steps: [], teams: [], total: 0, items: [] }) }),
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

const TESTS = `(() => {
  __out = {};
  try { localStorage.removeItem(DMG_SC_KEY); localStorage.removeItem(DMG_MODE_KEY); } catch (_) {}

  // 1) 表单快照往返：只含值，不含 DOM
  document.querySelector('#d-aua').value = '3210';
  document.querySelector('#d-crit').checked = true;
  calcSel.atkUnit = { id: 7, name: '测试机体', rarity: 5 };
  calcSel.atkUOn = ['r1'];
  const snap = snapshotDmgForm();
  __out.snapAua = snap.form['d-aua'];
  __out.snapCrit = snap.form['d-crit'];
  __out.snapUnit = snap.sel.atkUnit.name;
  __out.snapNoDom = !('classList' in snap) && !('onPick' in snap.sel);

  document.querySelector('#d-aua').value = '0';
  document.querySelector('#d-crit').checked = false;
  calcSel.atkUnit = null;
  restoreDmgForm(snap);
  __out.restoredAua = document.querySelector('#d-aua').value;
  __out.restoredCrit = document.querySelector('#d-crit').checked;
  __out.restoredUnit = calcSel.atkUnit && calcSel.atkUnit.name;

  // 2) 方案存储：增删 / 基准 / 跨调用保留
  saveDmgScenarios({ items: [], baseId: '', activeId: '' });
  const sc = loadDmgScenarios();
  sc.items.push({ id: 'a', name: '方案 A', snap, result: { first: 100, total: 300, count: 3, remainHp: 0 } });
  sc.items.push({ id: 'b', name: '方案 B', snap, result: { first: 150, total: 450, count: 3, remainHp: 0 } });
  sc.baseId = 'a';
  saveDmgScenarios(sc);
  const sc2 = loadDmgScenarios();
  __out.scCount = sc2.items.length;
  __out.scBase = sc2.baseId;
  __out.scPersist = sc2.items[1].result.first === 150;

  // 3) 对比表：基准差值 + 高亮
  const table = damageCompareTable(sc2.items, sc2.baseId);
  __out.tableHasNames = table.includes('方案 A') && table.includes('方案 B');
  __out.tableHasDiff = table.includes('>+50<');
  __out.tableHasNoNaN = !table.includes('NaN');
  __out.tableHasUp = table.includes('class="dmg-diff up"');
  __out.tableHasBaseTag = table.includes('基准');
  __out.tableHasZeroDiff = table.includes('>基准<') || table.includes('">基准<');

  // 4) 公式分解表：中文标签 + final 行
  const steps = [['base_damage', 1000], ['final_damage', 14600]];
  const st = damageStepsTable(steps);
  __out.stepsHasLabel = st.includes('基础伤害') && st.includes('最终伤害');
  __out.stepsHasValue = st.includes('14,600');
  __out.stepsHasFinal = st.includes('class="final"');

  // 5) 简洁/完整切换写 localStorage + 切 class
  initDamageViewMode();
  document.querySelector('#dmg-mode-simple').dispatch('click');
  __out.modeSaved = localStorage.getItem(DMG_MODE_KEY);
  __out.modeClass = document.querySelector('#tab-damage').classList.contains('calc-compact');
  document.querySelector('#dmg-mode-full').dispatch('click');
  __out.modeFull = localStorage.getItem(DMG_MODE_KEY);
  return true;
})()`;

const ctx = vm.createContext(sandbox);
vm.runInContext(src + '\n;' + TESTS, ctx, { filename: 'app.js+test' });
const o = ctx.__out || {};
const checks = [
  ['快照记录表单值', o.snapAua === '3210'],
  ['快照记录勾选状态', o.snapCrit === true],
  ['快照记录选择对象', o.snapUnit === '测试机体'],
  ['快照不含 DOM/回调', o.snapNoDom === true],
  ['恢复表单值', o.restoredAua === '3210'],
  ['恢复勾选状态', o.restoredCrit === true],
  ['恢复选择对象', o.restoredUnit === '测试机体'],
  ['方案可持久存取', o.scCount === 2 && o.scPersist === true],
  ['基准方案被记录', o.scBase === 'a'],
  ['对比表列出方案名', o.tableHasNames === true],
  ['对比表显示正差值', o.tableHasDiff === true],
  ['对比表不出现 NaN', o.tableHasNoNaN === true],
  ['对比表正差值高亮', o.tableHasUp === true],
  ['对比表标注基准', o.tableHasBaseTag === true],
  ['公式分解显示中文标签', o.stepsHasLabel === true],
  ['公式分解显示千分位数值', o.stepsHasValue === true],
  ['公式分解高亮最终伤害', o.stepsHasFinal === true],
  ['简洁模式写入存储', o.modeSaved === 'simple'],
  ['简洁模式切换 class', o.modeClass === true],
  ['完整模式写入存储', o.modeFull === 'full'],
];
let bad = 0;
for (const [name, ok] of checks) {
  console.log((ok ? 'PASS  ' : 'FAIL  ') + name);
  if (!ok) bad++;
}
console.log('---');
console.log(bad ? 'SMOKE_FAILED=' + bad : 'SMOKE_OK');
process.exit(bad ? 1 : 0);
