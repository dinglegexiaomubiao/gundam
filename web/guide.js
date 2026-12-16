const publicSite = !['localhost','127.0.0.1','[::1]'].includes(location.hostname);
document.body.classList.toggle('public-site',publicSite);
const shelfKey='gget.shelf.v1';
function readShelf(){
  try { const rows=JSON.parse(localStorage.getItem(shelfKey)); return Array.isArray(rows)?rows:[]; }
  catch { return []; }
}
let shelf=readShelf();
// 收藏计划记忆：取消收藏/移除后再收藏时恢复之前的计划（否则会退回「想要」，
// 导致已拥有/培养中/已毕业的支援角色在「按支援分堆组队」里消失）
const shelfPlanKey='gget.shelf.plan.v1';
function readPlanMem(){
  try{const m=JSON.parse(localStorage.getItem(shelfPlanKey));return m&&typeof m==='object'?m:{};}catch{return {};}
}
let planMem=readPlanMem();
const planKeyOf=(kind,id)=>kind+':'+String(id);
function rememberPlan(kind,id,plan){
  if(!plan)return;
  planMem[planKeyOf(kind,id)]=plan;
  try{localStorage.setItem(shelfPlanKey,JSON.stringify(planMem));}catch{}
}
let guides;
const guideData=()=>guides ||= api('/api/guide').catch(e=>{guides=null;throw e});
const names={units:'机体',characters:'驾驶员',supporters:'支援角色'};
const metrics={atk_f:'攻击',def_f:'防御',mob_f:'机动',hp_f:'耐久',ranged_f:'射击',melee_f:'格斗',awaken_f:'觉醒'};
function writeShelf(rows){
  try { localStorage.setItem(shelfKey,JSON.stringify(rows)); shelf=rows; return true; }
  catch { alert('浏览器存储不可用，请允许本站保存数据'); return false; }
}
function visit(kind,id){
  activateTab(kind);
  ({units:openUnit,characters:openCharacter,supporters:openSupporter})[kind](id);
}
function shelfPage(){
  const root=$('#tab-shelf');
  root.innerHTML='<h2>我的收藏 · '+shelf.length+'</h2><p>保存在当前浏览器。数值为收藏时列表快照，可用相同形态横向比较。</p>'+
    '<button class="cond-btn" id="s-export">导出收藏</button> <label>导入合并 <input type="file" id="s-import" accept=".json"></label>'+
    Object.entries(names).map(([kind,label])=>{
      const rows=shelf.filter(x=>x.kind===kind);
      const cols=Object.keys(metrics).filter(k=>rows.some(x=>x[k]!=null));
      return '<h3>'+label+' · '+rows.length+'</h3><div class="gg-scroll"><table><thead><tr><th>名称</th><th>形态</th>'+cols.map(k=>'<th>'+metrics[k]+'</th>').join('')+'<th>计划</th><th></th></tr></thead><tbody>'+
      rows.map(x=>'<tr><td><button class="cond-btn" data-open="'+x.id+'">'+esc(x.name)+'</button></td><td>'+esc(x.form||'默认')+'</td>'+
        cols.map(k=>'<td>'+esc(String(x[k]??'—'))+'</td>').join('')+'<td><select>'+['想要','已拥有','培养中','已毕业'].map(s=>'<option '+(s===x.plan?'selected':'')+'>'+s+'</option>').join('')+'</select></td><td><button class="cond-btn">移除</button></td></tr>').join('')+'</tbody></table></div>';
    }).join('');
  root.querySelectorAll('tbody tr').forEach(tr=>{
    const btn=tr.querySelector('[data-open]');
    const x=shelf.find(s=>String(s.id)===btn.dataset.open && names[s.kind]===tr.closest('.gg-scroll').previousElementSibling.textContent.split(' · ')[0]);
    btn.onclick=()=>visit(x.kind,x.id);
    tr.querySelector('select').onchange=e=>{rememberPlan(x.kind,x.id,e.target.value);writeShelf(shelf.map(s=>s.kind===x.kind&&s.id===x.id?{...s,plan:e.target.value}:s));};
    tr.lastElementChild.firstChild.onclick=()=>{
      shelf.filter(s=>s.kind===x.kind&&s.id===x.id).forEach(s=>rememberPlan(s.kind,s.id,s.plan));
      writeShelf(shelf.filter(s=>s.kind!==x.kind||s.id!==x.id));shelfPage();
    };
  });
  $('#s-export').onclick=()=>{
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([JSON.stringify(shelf)],{type:'application/json'}));
    a.download='gget-collection.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),5000);
  };
  $('#s-import').onchange=async e=>{
    try {
      const f=e.target.files[0]; if(f.size>3000000) throw Error();
      const rows=JSON.parse(await f.text()), merged=[...shelf];
      for(const x of rows){
        if(!Object.hasOwn(names,x.kind)||!/^\d{1,16}$/.test(x.id)||typeof x.name!=='string') throw Error();
        if(!merged.some(s=>s.kind===x.kind&&String(s.id)===String(x.id))) merged.push(x);
      }
      writeShelf(merged);shelfPage();
    } catch {alert('无法读取收藏文件');}
  };
}
function starRows(selector,kind,rows){
  document.querySelectorAll(selector+' .list-row').forEach((row,i)=>{
    const x=rows[i], btn=document.createElement('button');
    btn.className='gg-star';
    const match=s=>s.kind===kind&&String(s.id)===String(x.id);
    const paint=()=>{btn.textContent=shelf.some(match)?'★':'☆';btn.setAttribute('aria-label',shelf.some(match)?'取消收藏':'加入收藏');};
    paint();
    btn.onclick=e=>{
      e.stopPropagation();
      const remembered=planMem[planKeyOf(kind,x.id)]||'想要';
      const entry={kind,id:x.id,name:x.name,form:state[kind].form||'默认',plan:remembered};
      for(const k in metrics) if(x[k]!=null) entry[k]=x[k];
      if(shelf.some(match)){
        shelf.filter(match).forEach(s=>rememberPlan(s.kind,s.id,s.plan));
        writeShelf(shelf.filter(s=>!match(s)));
      }else writeShelf([...shelf,entry]);
      paint();
    };
    row.querySelector('.name').prepend(btn);
  });
  renderDeck(selector,kind,rows);
}
async function guidePage(term=''){
  const root=$('#tab-guide');
  root.innerHTML='<h2>机体获取指南</h2><p>按开发图、关卡或补给归类。补给记录包含历史卡池，开发图仅显示所属机体。</p><div class="gg-tools"><input type="search" placeholder="机体、作品、关卡或卡池" id="gg-q"><select id="gg-kind"><option>开发图</option><option>关卡</option><option>补给</option></select></div><div id="gg-groups">正在整理资料…</div>';
  const q=$('#gg-q'),kind=$('#gg-kind'),groups=$('#gg-groups');q.value=term;
  try {
    const data=await guideData();
    function draw(){
      const map=new Map();
      for(const [id,x] of Object.entries(data)) for(const [type,label] of x.sources){
        if(type!==kind.value||!(label+x.name).normalize('NFKC').toLowerCase().includes(q.value.trim().normalize('NFKC').toLowerCase()))continue;
        if(!map.has(label))map.set(label,[]);
        map.get(label).push('<button class="cond-btn" data-id="'+id+'">'+esc(x.name)+'</button>');
      }
      groups.innerHTML=[...map].map(([label,items])=>'<details '+(map.size<5?'open':'')+'><summary>'+esc(label)+' · '+items.length+'</summary>'+items.join(' ')+'</details>').join('')||'没有匹配记录';
    }
    groups.onclick=e=>{if(e.target.dataset.id)openUnit(e.target.dataset.id);};
    q.oninput=kind.onchange=draw;draw();
  } catch {groups.textContent='获取资料失败，请重新进入该页面';}
}
// Only visible thumbnails enter the queue. Never subscribe to pointer movement.
const pictures = new Set();
let inFlight = 0;
function drainPictures(){
  while(inFlight<3 && pictures.size){
    const img=pictures.values().next().value;
    pictures.delete(img);
    if(!img.isConnected || !img.getClientRects().length) continue;
    observer.unobserve(img);
    inFlight++;
    img.onload=img.onerror=e=>{
      img.hidden=e.type==='error';
      inFlight--;
      drainPictures();
    };
    img.src=img.dataset.url;
  }
}
const observer=new IntersectionObserver(entries=>{
  for(const entry of entries){
    if(entry.isIntersecting) pictures.add(entry.target);
    else pictures.delete(entry.target);
  }
  drainPictures();
});
function renderDeck(selector,kind,rows){
  const list=$(selector), tab=list.closest('.tab'), head=tab.querySelector('.list-head');
  let tools=tab.querySelector('.display-tools');
  if(!tools){
    tools=document.createElement('div');
    tools.className='display-tools';
    tools.innerHTML='<strong>'+names[kind]+'图鉴</strong><button data-mode="cards">卡片</button><button data-mode="table">无图表格</button>';
    head.before(tools);
    list.insertAdjacentHTML('afterend','<div class="deck"></div>');
  }
  const grid=tab.querySelector('.deck');
  const originals=list.querySelectorAll('.list-row');
  function switchMode(mode){
    const cards=mode==='cards';
    grid.querySelectorAll('img').forEach(img=>{observer.unobserve(img);pictures.delete(img);});
    grid.replaceChildren();
    for(const el of [head,list])el.classList.toggle('deck-off',cards);
    grid.classList.toggle('deck-off',!cards);
    tools.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.mode===mode)));
    if(!cards)return;
    if(!rows.length){grid.textContent='没有匹配结果，请调整筛选条件';return;}
    const fields=kind==='units'?[['攻击','atk_f'],['防御','def_f'],['机动','mob_f']]:
      kind==='characters'?[['射击','ranged_f'],['格斗','melee_f'],['觉醒','awaken_f']]:
      [['攻击加成','max_attack_addition_value'],['HP 加成','max_hp_addition_value']];
    grid.innerHTML=rows.map((r,i)=>{
      const thumb=/^[a-z0-9_-]+$/i.test(r.icon||'') ? '<img width="112" height="112" alt="" decoding="async" fetchpriority="low" referrerpolicy="no-referrer" data-url="https://img.kusoge.xyz/ggenet/thumb/thum_'+r.icon+'.webp">' : '';
      const sub=r.role_label || r.active_skill || r.series_name || names[kind];
      return '<article data-i="'+i+'" class="dcard rank-'+Number(r.rarity)+'"><button class="d-open">'+
        '<span class="d-art"><span aria-hidden="true">'+esc(names[kind])+'</span>'+thumb+rarityBadge(r.rarity)+'</span>'+
        '<strong>'+esc(r.name)+'</strong><small>'+esc(sub)+'</small><span class="d-stats">'+
        fields.map(([label,key])=>'<span>'+label+'<b>'+esc(fmtNum(r[key])??'—')+'</b></span>').join('')+
        '</span></button><button class="d-save" aria-label="收藏 '+esc(r.name)+'">'+originals[i].querySelector('.gg-star').textContent+'</button></article>';
    }).join('');
    grid.querySelectorAll('img').forEach(img=>observer.observe(img));
  }
  grid.onclick=e=>{
    const card=e.target.closest('article');
    if(!card)return;
    const original=originals[card.dataset.i], save=e.target.closest('.d-save');
    if(save){
      const star=original.querySelector('.gg-star');
      star.click();save.textContent=star.textContent;
    }else original.click();
  };
  tools.onclick=e=>{
    const mode=e.target.dataset.mode;
    if(!mode)return;
    try{localStorage.setItem('gge.display',mode);}catch{}
    switchMode(mode);
  };
  let mode='cards';
  try{mode=localStorage.getItem('gge.display')||(navigator.connection?.saveData?'table':'cards');}catch{}
  switchMode(mode);
}

for(const prefix of ['unit','char','sup']){
  const bar=document.getElementById(prefix+'-q').parentElement;
  const toggle=document.createElement('button');
  toggle.type='button';
  toggle.textContent='更多筛选 ＋';
  toggle.setAttribute('aria-expanded','false');
  for(const field of bar.children){
    if(!['q','rarity','search','reset'].some(key=>field.id===prefix+'-'+key))field.classList.add('advanced');
  }
  bar.classList.add('compact');
  toggle.onclick=()=>{
    const closed=bar.classList.toggle('compact');
    toggle.setAttribute('aria-expanded',String(!closed));
    toggle.textContent=closed?'更多筛选 ＋':'收起筛选 −';
  };
  bar.append(toggle);
}
