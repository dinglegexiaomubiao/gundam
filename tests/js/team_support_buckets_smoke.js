/* 组队「按支援分堆组队」前端冒烟校验（无需浏览器）
 *
 * 用法：node tests/js/team_support_buckets_smoke.js [app.js 路径]
 *
 * 校验：
 *  - 只把收藏中「已拥有 / 培养中 / 已毕业」的支援角色作为分堆来源；
 *  - 筛选结果汇总显示类型 / 伤害类型 / 武器特效，且二级筛选生效；
 *  - 分堆列表禁用已被现有队伍占用、或已在其他堆中选中的机体；
 *  - 多选后可生成独立队伍草稿：支援 + 机体 + 武器 + 原作驾驶员，并发出保存请求；
 *  - ① 稀有度多选、② 结果内稀有度/词条分布筛选、结果卡片直接勾选并生成队伍草稿；
 *  - 收藏支援角色缺失原因提示、localStorage 实时读取、写入口令请求头。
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
  sandbox.__calls.push({ url: u, method, body, headers: (opts && opts.headers) || {} });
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

  // ---- ② 结果内：稀有度多选 + 词条分布 + 直接勾选生成队伍 ----
  const mk2 = (id, name, rarity, tags) => ({
    id, name, rarity, role: 1, role_label: '攻击型', tags,
    series_name: '机动战士高达', series_ids: [10],
    damage_types: ['光束'], effects: ['光束损伤提升'],
    top_weapon: { weapon_id: id * 10, name: '武器' + id, power: 5000, range: 5, attrs_label: '光束' },
    canonical_pilot: { id: 900 + id, name: '驾驶员' + id, rarity: 5, role: 1, role_label: '攻击型' },
  });
  sbState.units = [
    mk2(5, '新机A', 5, ['高达', '主角']),
    mk2(6, '新机B', 4, ['高达', '吉翁']),
    mk2(7, '新机C', 3, ['高达']),
  ];
  sbState.subRarities = [];
  sbState.subTag = '';
  sbState.picked = new Set();
  sbState.pickedOrder = [];
  sbState.rarities = [5, 3];
  renderSbRarityChips();
  const rarityHtml = document.querySelector('#sb-rarities').innerHTML;
  o.rarityActive = rarityHtml.includes('data-rarity="5" aria-pressed="true"') &&
    rarityHtml.includes('data-rarity="3" aria-pressed="true"') &&
    rarityHtml.includes('data-rarity="4" aria-pressed="false"');
  toggleSbRarity('main', '4');
  o.rarityToggledOn = sbState.rarities.join(',') === '5,4,3';
  toggleSbRarity('main', '4');
  o.rarityToggledOff = sbState.rarities.join(',') === '5,3';

  renderSbUnits();
  o.unitsHtml = document.querySelector('#sb-units').innerHTML;
  o.hasPickBox = o.unitsHtml.includes('class="sb-pick" data-unit="5"');
  o.hasAllTags = o.unitsHtml.includes('主角') && o.unitsHtml.includes('吉翁');
  o.tagDistHtml = document.querySelector('#sb-tag-dist').innerHTML;
  o.tagDistCounts = o.tagDistHtml.includes('高达 <b>×3</b>') &&
    o.tagDistHtml.includes('主角 <b>×1</b>') && o.tagDistHtml.includes('吉翁 <b>×1</b>');

  sbState.subRarities = [4, 3];
  renderSbUnits();
  o.subRarityHtml = document.querySelector('#sb-units').innerHTML;
  o.subRarityFiltered = o.subRarityHtml.includes('新机B') &&
    o.subRarityHtml.includes('新机C') && !o.subRarityHtml.includes('新机A');
  sbState.subRarities = [];
  sbState.subTag = '吉翁';
  renderSbUnits();
  o.tagFilteredHtml = document.querySelector('#sb-units').innerHTML;
  o.tagFiltered = o.tagFilteredHtml.includes('新机B') && !o.tagFilteredHtml.includes('新机A');
  sbState.subTag = '';
  renderSbUnits();

  o.pickOk1 = toggleSbPick('5', true);
  o.pickOk2 = toggleSbPick('6', true);
  o.pickedCount = sbState.picked.size;
  o.pickBlockedUsed = toggleSbPick('2', true) === false;
  o.pickedStillTwo = sbState.picked.size === 2;
  o.pickedBar = document.querySelector('#sb-picked-count').textContent;
  __armed = true;
  await generatePickedTeams();
  __armed = false;
  const pickedTeam = teamState.teams[teamState.teams.length - 1];
  o.pickedTeamId = pickedTeam.id;
  o.pickedTeamUnits = pickedTeam.slots.filter((s) => s.unit).map((s) => s.unit.id).join(',');
  o.pickedTeamWeapons = pickedTeam.slots.filter((s) => s.weapon).map((s) => s.weapon.id).join(',');
  o.pickedCleared = sbState.picked.size === 0;
  o.pickedSaved = __calls.filter((c) => c.url.indexOf('/api/team/save') === 0).length >= 3;

  // ---- 收藏支援角色找不到的原因提示 / 实时读取 localStorage ----
  o.hintOccupied = sbOwnedHint([], [{ name: '占用支援' }], []);
  o.hintWanted = sbOwnedHint([], [], [{ name: '想要支援' }]);
  o.hintMixed = sbOwnedHint([{ name: '可用支援' }], [{ name: '占用支援' }], [{ name: '想要支援' }]);
  localStorage.setItem('gget.shelf.v1', JSON.stringify([
    { kind: 'supporters', id: 777, name: '新支援', plan: '已拥有' },
    { kind: 'supporters', id: 778, name: '想要支援', plan: '想要' },
  ]));
  o.freshOwned = sbOwnedSupporters().map((x) => x.id).join(',');
  o.freshAll = sbShelfSupporters().map((x) => x.id).join(',');
  localStorage.removeItem('gget.shelf.v1');
  o.fallbackOwned = sbOwnedSupporters().map((x) => x.id).join(',');

  // ---- 写入口令：apiPost 自动带 X-GGET-Token ----
  __armed = true;
  setWriteToken('tok-123');
  await apiPost('/api/auth-probe', { a: 1 });
  const withTok = __calls.filter((c) => c.url === '/api/auth-probe').pop();
  o.tokenHeader = withTok && withTok.headers && withTok.headers['X-GGET-Token'];
  setWriteToken('');
  await apiPost('/api/auth-probe', { a: 2 });
  const noTok = __calls.filter((c) => c.url === '/api/auth-probe').pop();
  o.noTokenHeader = !(noTok && noTok.headers && noTok.headers['X-GGET-Token']);
  __armed = false;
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
    ['① 稀有度多选高亮正确', o.rarityActive === true],
    ['① 稀有度可切换增删', o.rarityToggledOn === true && o.rarityToggledOff === true],
    ['② 结果卡片带勾选框', o.hasPickBox === true],
    ['② 结果卡片展示完整词条', o.hasAllTags === true],
    ['② 词条分布统计正确', o.tagDistCounts === true],
    ['② 结果内稀有度多选生效', o.subRarityFiltered === true],
    ['② 点击词条分布可过滤结果', o.tagFiltered === true],
    ['② 可直接勾选机体', o.pickOk1 === true && o.pickOk2 === true && o.pickedCount === 2],
    ['② 已被队伍占用的机体不可勾选', o.pickBlockedUsed === true && o.pickedStillTwo === true],
    ['② 已选数量提示正确', o.pickedBar === '已选 2 / 5 台'],
    ['② 直接勾选可生成队伍草稿', o.pickedTeamUnits === '5,6' && o.pickedTeamWeapons === '50,60'],
    ['② 生成后清空已选并保存', o.pickedCleared === true && o.pickedSaved === true],
    ['提示：已拥有但被队伍占用', String(o.hintOccupied).includes('占用') && String(o.hintOccupied).includes('占用支援')],
    ['提示：收藏计划为想要未纳入', String(o.hintWanted).includes('想要') && String(o.hintWanted).includes('我的收藏')],
    ['提示：同时说明占用与想要', String(o.hintMixed).includes('占用支援') && String(o.hintMixed).includes('想要支援')],
    ['从 localStorage 实时读取收藏支援', o.freshOwned === '777' && o.freshAll === '777,778'],
    ['无 localStorage 时回退全局 shelf', o.fallbackOwned === '100,200,300'],
    ['apiPost 自动带写入口令头', o.tokenHeader === 'tok-123'],
    ['未设置口令时不带口令头', o.noTokenHeader === true],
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
