/* 组队「按支援分堆组队」前端冒烟校验（无需浏览器）
 *
 * 用法：node tests/js/team_support_buckets_smoke.js [app.js 路径]
 *
 * 校验：
 *  - 只把收藏中「已拥有 / 培养中 / 已毕业」的支援角色作为分堆来源；
 *  - 筛选结果汇总显示类型 / 伤害类型 / 武器特效，且二级筛选生效；
 *  - 分堆列表禁用已被现有队伍占用、或已在其他堆中选中的机体；
 *  - 多选后可生成独立队伍草稿：支援 + 机体 + 武器 + 原作驾驶员，并发出保存请求。
 * 退出码 0 = 全部通过。
 */
const fs = require('fs');
const vm = require('vm');
const path = process.argv[2] || 'web/app.js';
const src = fs.readFileSync(path, 'utf8');

const els = new Map();
function makeEl(sel) {
  return {
    _sel: sel, style: {}, dataset: {}, value: '', textContent: '', innerHTML: '', className: '',
    type: 'text', hidden: false, checked: false, children: [], tagName: 'DIV',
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
    querySelector(s) { if (!this._kids) this._kids = new Map(); if (!this._kids.has(s)) this._kids.set(s, makeEl(s)); return this._kids.get(s); },
    querySelectorAll() { return []; },
    closest() { return null; }, matches() { return false; },
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    remove() {}, insertAdjacentHTML() {}, insertBefore() {}, removeChild() {}, focus() {}, blur() {}, click() {},
    getBoundingClientRect() { return { width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 }; },
  };
}
const document = {
  querySelector(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); },
  querySelectorAll() { return []; },
  getElementById(id) { return this.querySelector('#' + id); },
  createElement(tag) { return makeEl(tag); },
  addEventListener() {}, removeEventListener() {},
  body: makeEl('body'), documentElement: makeEl('html'), hidden: false,
};
const LS = {};
const sandbox = {
  console, document, Intl, Math, JSON, Date, Promise, Object, Array, String, Number, Boolean, Set, Map, RegExp, Error,
  setTimeout, clearTimeout, setInterval, clearInterval,
  requestAnimationFrame: (f) => setTimeout(f, 0),
  localStorage: {
    getItem: (k) => (k in LS ? LS[k] : null),
    setItem: (k, v) => { LS[k] = String(v); },
    removeItem: (k) => { delete LS[k]; },
  },
  alert() {}, confirm: () => true,
  publicSite: false,
  shelf: [
    { kind: 'supporters', id: 100, name: '支援A', plan: '已拥有' },
    { kind: 'supporters', id: 200, name: '支援B', plan: '培养中' },
    { kind: 'supporters', id: 300, name: '支援C', plan: '已毕业' },
    { kind: 'supporters', id: 400, name: '支援D', plan: '想要' },
    { kind: 'units', id: 999, name: '机体X', plan: '已拥有' },
  ],
  starRows: () => {},
  location: { href: 'http://127.0.0.1:8765/', hash: '', search: '' },
  navigator: { userAgent: 'node' },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  URLSearchParams, encodeURIComponent, decodeURIComponent, isNaN, parseInt, parseFloat,
  addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
  __armed: false,
  __calls: [],
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.fetch = function (url, opts) {
  const u = String(url);
  const method = (opts && opts.method) || 'GET';
  let body = null;
  try { body = opts && opts.body ? JSON.parse(opts.body) : null; } catch (_) {}
  sandbox.__calls.push({ url: u, method, body });
  if (!sandbox.__armed) return new Promise(() => {});
  let payload = { ok: true, items: [], teams: [], total: 0 };
  if (u.indexOf('/api/canonical') === 0) {
    const uid = new URLSearchParams(u.split('?')[1] || '').get('unit_id');
    payload = { pilot: { id: Number(uid) === 2 ? 900 : 901, name: '测试驾驶员' + uid, rarity: 5, role: 1, role_label: '攻击型' } };
  } else if (u.indexOf('/api/team/preview') === 0) {
    payload = { ok: true, supporter: { name: '支援', matched_units: [], leader_pct: 0 }, pairs: [] };
  }
  return Promise.resolve({ ok: true, status: 200, json: async () => payload });
};

const TESTS = `(async () => {
  const o = {};
  o.ownedIds = sbOwnedSupporters().map((x) => x.id).join(',');
  o.ownedExcludesWant = !sbOwnedSupporters().some((x) => x.id === 400);

  sbState.summary = {
    total: 3,
    roles: [{ name: '攻击型', count: 2 }, { name: '耐久型', count: 1 }],
    damage_types: [{ name: '光束', count: 2 }],
    effects: [{ name: '光束损伤提升', count: 1 }],
  };
  renderSbSummary(sbState.summary);
  o.summaryHtml = document.querySelector('#sb-summary').innerHTML;
  o.summaryHasRoles = o.summaryHtml.includes('攻击型') && o.summaryHtml.includes('耐久型');
  o.summaryHasEffect = o.summaryHtml.includes('光束损伤提升');

  const mk = (id, name, role, roleLabel) => ({
    id, name, rarity: 5, role, role_label: roleLabel, tags: ['高达'],
    series_name: '机动战士高达', series_ids: [10],
    damage_types: role === 1 ? ['光束'] : ['实弹'],
    effects: role === 1 ? ['光束损伤提升'] : ['防御力减少'],
    top_weapon: { weapon_id: id * 10, name: '武器' + id, power: 5000, range: 5, attrs_label: '光束' },
    canonical_pilot: { id: id === 2 ? 900 : 901, name: '驾驶员' + id, rarity: 5, role: 1, role_label: '攻击型' },
  });
  sbState.units = [mk(2, '攻击A', 1, '攻击型'), mk(3, '攻击B', 1, '攻击型'), mk(4, '耐久A', 2, '耐久型')];
  sbState.buckets = [
    { id: 100, name: '支援A', rarity: 5, leader_pct: 30, conditions: [{ text: '标签：高达', tags: ['高达'], series: [], mode: 'single' }], unit_ids: [2, 3, 4], count: 3 },
    { id: 200, name: '支援B', rarity: 4, leader_pct: 20, conditions: [], unit_ids: [2, 3], count: 2 },
  ];
  sbState.selected = new Map([[100, new Set(['2'])]]);

  teamState.teams = [{ id: 'old', supporter: null, bench: 'low', customEnemy: {}, slots: [{ unit: { id: 1 }, star: 3, weapon: null, pilot: null }, { unit: null, star: 3, weapon: null, pilot: null }, { unit: null, star: 3, weapon: null, pilot: null }, { unit: null, star: 3, weapon: null, pilot: null }, { unit: null, star: 3, weapon: null, pilot: null }] }];

  document.querySelector('#sb-sub-role').value = '攻击型';
  o.filtered = sbFilteredUnits().map((u) => u.id).join(',');
  o.filterExcludesTank = !sbFilteredUnits().some((u) => u.id === 4);
  document.querySelector('#sb-sub-role').value = '';

  renderSbBuckets();
  o.bucketHtml = document.querySelector('#sb-buckets').innerHTML;
  o.hasBucketNames = o.bucketHtml.includes('支援A') && o.bucketHtml.includes('支援B');
  o.hasChecked = o.bucketHtml.includes('data-unit="2" checked');
  o.hasCrossDisabled = o.bucketHtml.includes('data-unit="2"  disabled');

  // 生成两支队伍草稿
  sbState.selected = new Map([[100, new Set(['2'])], [200, new Set(['3'])]]);
  __armed = true;
  await generateSupportBucketTeams();
  __armed = false;
  const created = teamState.teams.slice(1);
  o.createdCount = created.length;
  o.supporterIds = created.map((t) => t.supporter && t.supporter.id).join(',');
  o.unitIds = created.map((t) => t.slots[0].unit && t.slots[0].unit.id).join(',');
  o.weaponIds = created.map((t) => t.slots[0].weapon && t.slots[0].weapon.id).join(',');
  o.pilotIds = created.map((t) => t.slots[0].pilot && t.slots[0].pilot.id).join(',');
  o.saveCalls = __calls.filter((c) => c.url.indexOf('/api/team/save') === 0).length;

  // 查询接口在只读生产站（nginx 仅放行 GET）也必须可用：应走 GET + payload
  sbState.pilotSeries = '机动战士高达';
  sbState.pilotTags = ['新人类'];
  __calls.length = 0;
  __armed = true;
  await runSupportBucketQuery();
  __armed = false;
  const qcall = __calls.find((c) => c.url.indexOf('/api/team/support-buckets?payload=') === 0);
  o.queryMethod = qcall ? qcall.method : '';
  o.queryHasPilot = false;
  o.querySupporterIds = '';
  if (qcall) {
    try {
      const qs = JSON.parse(decodeURIComponent(qcall.url.split('?payload=')[1] || '{}'));
      o.queryHasPilot = qs.pilot_series === '机动战士高达' && Array.isArray(qs.pilot_tags) && qs.pilot_tags[0] === '新人类';
      o.querySupporterIds = (qs.supporter_ids || []).join(',');
    } catch (_) {}
  }
  o.queryNoPost = !__calls.some((c) => c.url.indexOf('/api/team/support-buckets') === 0 && c.method === 'POST');
  return o;
})()`;

const ctx = vm.createContext(sandbox);
vm.runInContext(src + '\n;__outPromise = ' + TESTS, ctx, { filename: 'app.js+test' });

ctx.__outPromise.then((o) => {
  const checks = [
    ['只纳入已拥有/培养中/已毕业的收藏支援', o.ownedIds === '100,200,300' && o.ownedExcludesWant === true],
    ['汇总显示机体类型', o.summaryHasRoles === true],
    ['汇总显示武器特效', o.summaryHasEffect === true],
    ['结果内二级筛选按类型生效', o.filtered === '2,3' && o.filterExcludesTank === true],
    ['分堆列表列出支援名', o.hasBucketNames === true],
    ['分堆列表保留已勾选机体', o.hasChecked === true],
    ['其他堆中的重复机体被禁用', o.hasCrossDisabled === true],
    ['生成两支独立队伍草稿', o.createdCount === 2],
    ['队伍带上各自支援角色', o.supporterIds === '100,200'],
    ['队伍带上各自机体', o.unitIds === '2,3'],
    ['队伍带上最强武器', o.weaponIds === '20,30'],
    ['队伍自动带入不同驾驶员', o.pilotIds === '900,901'],
    ['新队伍已请求保存', o.saveCalls >= 2],
    ['查询走 GET + payload（兼容只读生产站）', o.queryMethod === 'GET' && o.queryNoPost === true],
    ['查询载荷带驾驶员限定', o.queryHasPilot === true],
    ['查询载荷带已拥有支援角色', o.querySupporterIds === '300'],
  ];
  let bad = 0;
  for (const [name, ok] of checks) {
    console.log((ok ? 'PASS  ' : 'FAIL  ') + name);
    if (!ok) bad++;
  }
  console.log('---');
  console.log('calls', JSON.stringify(sandbox.__calls.filter((c) => c.url.indexOf('/api/team/save') === 0).map((c) => c.body)));
  console.log(bad ? 'SMOKE_FAILED=' + bad : 'SMOKE_OK');
  process.exit(bad ? 1 : 0);
}).catch((e) => {
  console.error('SMOKE_ERROR', e && e.stack ? e.stack : e);
  process.exit(1);
});
