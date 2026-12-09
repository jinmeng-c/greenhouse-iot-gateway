/* ============================================================
   1. 左侧栏（按 config.yaml 动态生成，加设备自动多一项）
   ============================================================ */
function sensors(){ return (CFG && CFG.devices ? CFG.devices : [])
  .filter(d => d.type === 'register' && d.category !== 'light' && d.readable !== false); }

function coils(){ return (CFG && CFG.devices ? CFG.devices : [])
  .filter(d => d.type === 'coil'); }

function lights(){ return (CFG && CFG.devices ? CFG.devices : [])
  .filter(d => d.type === 'register' && d.category === 'light'); }

function coilDev(){ const c = coils().find(d => d.controllable); return c || coils()[0] || null; }

/* ---- 协议过滤：传感器/执行器页只放串口设备；TCP 设备统一去「TCP 监控」页 ----
   注意：sensors()/lights()/coils()/coilDev() 保持全协议不过滤——
   规则链页面要靠它们找到 TCP 传感器当规则源，coilDev() 要和后端
   controller_dev()（第一台可控线圈设备，不分协议）保持一致。 */
function isTcpDev(d){ return String(d.protocol || 'serial').toLowerCase() === 'tcp'; }
function serialSensors(){ return sensors().filter(d => !isTcpDev(d)); }
function serialLights(){ return lights().filter(d => !isTcpDev(d)); }
function serialCoils(){ return coils().filter(d => !isTcpDev(d)); }
function serialCoilDev(){ const c = serialCoils().find(d => d.controllable);
  return c || serialCoils()[0] || null; }
function tcpDevs(){ return (CFG && CFG.devices ? CFG.devices : [])
  .filter(d => isTcpDev(d)); }

function ruleCountOf(devName){
  let n = 0;
  RULES.forEach(r=>{
    if(r.mode === 'map'){
      const d = deviceOfKey((r.source_text || '').split(',')[0]);
      if(d === devName) n++;
    }else{
      const gs = r.groups || [];
      if(gs.some(g => g.device === devName)) n++;
    }
  });
  return n;
}
function deviceOfKey(k){
  const s = (META && META.sources ? META.sources : []).find(x => x.key === k);
  return s ? s.device : '';
}

function buildNav(){
  const box = el('side');
  if(!box) return;
  const ss = serialSensors();
  const sctl = serialCoilDev();
  const sch = serialLights().reduce((a, d) => a + (d.reg_count || 0), 0);
  let h = '';
  h += '<div class="grp"><button class="navitem" data-v="#/sensors" onclick="go(\'#/sensors\')">'
     + '<span class="ic">🌡</span>传感器<span class="cnt">' + ss.length + '</span></button></div>';
  h += '<div class="grp"><button class="navitem" data-v="#/actuators" onclick="go(\'#/actuators\')">'
     + '<span class="ic">⚡</span>执行器<span class="cnt">'
     + (sctl ? sctl.reg_count : 0) + '+' + sch + '</span></button></div>';
  h += '<div class="grp"><button class="navitem" data-v="#/tcp" onclick="go(\'#/tcp\')">'
     + '<span class="ic">🌐</span>TCP 监控<span class="cnt">'
     + tcpDevs().length + '</span></button></div>';
  h += '<div class="grp"><button class="navitem" data-v="#/chain" onclick="go(\'#/chain\')">'
     + '<span class="ic">🔗</span>规则链<span class="cnt">' + chainNames().length + '</span></button>'
     + '<div class="navsub">';
  const chain = chainNames();
  if(!chain.length){
    h += '<div class="navsub-empty">规则链里还没有传感器</div>';
  }
  chain.forEach(nm=>{
    const d = ss.find(x => x.device_name === nm);
    if(!d) return;
    const n = ruleCountOf(nm);
    h += '<button class="navitem" data-v="#/rules/' + encodeURIComponent(nm) + '" '
       + 'onclick="go(\'#/rules/' + encodeURIComponent(nm) + '\')">'
       + '<span class="ic">·</span>' + esc(d.display_name)
       + '<span class="cnt">' + n + '</span></button>';
  });
  h += '</div></div>';
  h += '<div class="grp bottom">'
     + '<button class="navitem" id="nav-media" onclick="openMedia()" '
     + 'title="音视频监控：需人脸验证（管理员）后才能观看">'
     + '<span class="ic">📹</span>视频监控<span class="cnt">需验证</span></button>'
     + '<div class="navsub"><div class="navsub-empty">人脸验证通过后可看画面</div></div>'
     + '<button class="navitem" id="nav-face" onclick="faceOpen(false)">'
     + '<span class="ic">🔒</span>人脸验证<span class="cnt" id="face-badge">未验证</span></button>'
     + '<button class="navitem" data-v="#/plate" onclick="go(\'#/plate\')">'
     + '<span class="ic">🚗</span>车牌识别<span class="cnt" id="plate-badge">—</span></button>'
     + '</div>';
  box.innerHTML = h;
  markNav(VIEW);
}

function chTotal(){
  return lights().reduce((a, d) => a + (d.reg_count || 0), 0);
}

/* 左侧「规则链」下面挂哪些传感器（来自 config.yaml 的 rule_chain_sensors） */
function chainNames(){
  const all = sensors().map(d => d.device_name);
  let keep = (CFG && CFG.rule_chain_sensors);
  if(!Array.isArray(keep)) keep = all;
  return keep.filter(n => all.includes(n));
}

/* 一条规则属于哪个传感器（设备名） */
function ruleSourceDev(r){
  if(r.mode === 'map'){
    return deviceOfKey((r.source_text || '').split(',')[0]);
  }
  const g = (r.groups || [])[0];
  return g ? g.device : '';
}
function devLabel(nm){
  const d = sensors().find(x => x.device_name === nm);
  return d ? d.display_name : (nm || '—');
}

function markNav(v){
  document.querySelectorAll('#side .navitem').forEach(b=>{
    b.classList.toggle('on', b.dataset.v === v);
  });
}

function go(v){
  if(location.hash === v){ route(); return; }
  location.hash = v;
}

/* 视频监控是独立页面（不进 SPA 路由），新开标签页；需 admin 才能看到画面 */
function openMedia(){
  window.open('/media', '_blank');
}

/* ============================================================
   2. 路由
   ============================================================ */
function route(){
  VIEW = location.hash || '#/sensors';
  markNav(VIEW);
  const m = VIEW.match(/^#\/rules\/(.+)$/);
  if(VIEW !== '#/plate') platePollStop();
  if(VIEW === '#/plate'){
    renderPlatePage();
  }else if(VIEW === '#/chain'){
    renderChainPage();
  }else if(VIEW === '#/actuators'){
    renderActuators();
  }else if(VIEW === '#/tcp'){
    renderTcpPage();
  }else if(m){
    RDEV = decodeURIComponent(m[1]);
    RFIELD = 'all';
    renderRulesPage(RDEV);
  }else{
    renderSensors();
  }
  if(ST) applyLive();
}
window.addEventListener('hashchange', route);

