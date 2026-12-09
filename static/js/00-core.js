/* ============================================================
   0. 常量与工具
   ============================================================ */
const KEY_CN = {temperature:'温度', humidity:'湿度', co2:'CO₂', light:'光照',
                N:'氮', P:'磷', K:'钾'};
const OP_CN  = {'>':'高于','>=':'不低于','<':'低于','<=':'不高于','==':'等于',
                'outside':'不在区间内','inside':'在区间内'};
const KIND_CN= {manual:'人工操作', linkage:'联动', config:'配置', status:'状态巡检'};

let ST = null;         // /api/status
let CFG = null;        // /api/config 里的 config
let META = null;       // /api/rules/meta
let RULES = [];        // /api/rules 的 rules
let UNIT = {};         // key -> 单位
let VIEW = '#/sensors';
let RDEV = '';         // 规则链页当前传感器
let RFIELD = 'all';    // 规则链页当前字段筛选
let LOGS = [];
let PLATE = null;        // /api/plate/status
let PLATETIMER = null;   // 车牌页 5 秒轮询
let _busy = false;

function el(id){ return document.getElementById(id); }
function esc(s){
  return String(s==null?'':s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;',
    '>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function setText(id, v){ const e = el(id); if(e) e.textContent = v; }
function num(v, dft){ const n = Number(v); return Number.isFinite(n) ? n : (dft||0); }
function keyName(k){ return KEY_CN[k] || k; }
function unitOf(k){ return UNIT[k] || ''; }
function cssq(s){ return (window.CSS && CSS.escape) ? CSS.escape(s) : String(s).replace(/"/g,''); }

let _t;
function toast(msg, bad){
  const e = el('toast');
  e.textContent = msg;
  e.classList.toggle('bad', !!bad);
  e.classList.add('show');
  clearTimeout(_t);
  _t = setTimeout(()=>e.classList.remove('show'), 2400);
}

async function jget(url){
  const r = await fetch(url, {cache:'no-store'});
  if(r.status === 401){ location.href = '/login'; throw new Error('未登录'); }
  if(!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}
async function jpost(url, body){
  const r = await fetch(url, {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body || {})});
  let j = null;
  try{ j = await r.json(); }catch(e){ j = {ok:false, error:'HTTP ' + r.status}; }
  if(r.status === 401){ location.href = '/login'; throw new Error('未登录'); }
  if(r.status === 403 && j && j.need_face){
    // 门锁开锁失败 → 重新弹"门锁模式"的人脸框；其他接口 → 强制验证
    if(typeof faceOpen === 'function'){
      if(j.door) faceOpen(false, 'door');
      else faceOpen(true);
    }
    throw new Error(j.error || '需要人脸验证');
  }
  if(!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
  return j;
}

