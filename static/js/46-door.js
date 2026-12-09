/* ============================================================
   门锁（默认 DO7）：点开锁 → 人脸验证 → 开锁 5 秒 → 自动上锁
   数据来自 /api/status 的 ST.door
   ============================================================ */
function doorInfo(){
  if(ST && ST.door && ST.door.enabled) return ST.door;
  // 首次渲染时 /api/status 可能还没到，先用 /api/config 里的 door 段占位
  const c = (typeof CFG === 'object' && CFG) ? CFG.door : null;
  if(c && c.enabled){
    return {enabled: true, channel: Number(c.channel), on: false, remain: 0,
            invert: !!c.invert, pulse_seconds: Number(c.pulse_seconds || 5),
            name: '门锁'};
  }
  return null;
}

/* 执行器页里替换普通开关卡片 */
function doorCardHtml(i, fallback){
  const d = doorInfo() || {};
  const on = !!d.on;
  const nm = d.name || fallback || '门锁';
  return '<div class="actcard lock' + (on ? ' on' : '') + '" id="do-' + i + '">'
    + '<span class="led"></span>'
    + '<div class="meta"><div class="nm">🔒 ' + esc(nm) + '</div>'
    + '<div class="ad" id="door-state">' + (on
      ? '已开锁 · <b id="door-remain">' + (d.remain || 0) + '</b> 秒后自动上锁'
      : '已上锁') + '</div></div>'
    + '<div class="doorbtns">'
    + '<button class="btn sm on" id="door-open-btn" onclick="doorOpen()"'
    + (on ? ' disabled' : '') + '>🔓 开锁</button>'
    + '<button class="btn sm" onclick="doorLock()">🔒 上锁</button>'
    + '<label class="doorinv"><input type="checkbox" id="door-invert"'
    + (d.invert ? ' checked' : '') + ' onchange="doorInvert(this)"> 电平反相</label>'
    + '</div></div>';
}

/* 点「开锁」：先刷脸，不直接开 */
function doorOpen(){
  if(typeof faceOpen !== 'function'){ toast('人脸模块未加载', true); return; }
  faceOpen(false, 'door');
}

/* 刷脸通过后的回调（60-face.js 调） */
async function doorAfterFace(r){
  try{
    const res = await jpost('/api/door/unlock', {});
    if(typeof toast === 'function'){
      toast('门已开锁，' + (res.pulse_seconds || 5) + ' 秒后自动上锁');
    }
    if(typeof faceClose === 'function') faceClose();
    doorRefresh();
  }catch(e){
    if(typeof faceEl === 'function' && faceEl('face-msg')){
      faceEl('face-msg').textContent = '开锁失败：' + (e.message || e);
    }
  }
}

async function doorLock(){
  try{
    await jpost('/api/door/lock', {});
    toast('门已上锁');
    doorRefresh();
  }catch(e){
    toast('上锁失败：' + (e.message || e), true);
  }
}

async function doorInvert(cb){
  const want = !!cb.checked;
  try{
    await jpost('/api/door/invert', {invert: want});
    toast('门锁电平已' + (want ? '反相' : '恢复正常'));
    doorRefresh();
  }catch(e){
    cb.checked = !want;
    toast('设置失败：' + (e.message || e), true);
  }
}

function doorRefresh(){
  if(typeof refresh === 'function') refresh();
}

/* 实时刷新门锁卡片（applyLive 末尾调用） */
function doorLive(){
  const d = doorInfo();
  const box = el('door-state');
  if(!box) return;
  if(!d){ box.textContent = '未启用'; return; }
  if(d.on){
    const left = Number(d.remain || 0);
    box.innerHTML = left > 0
      ? '已开锁 · <b id="door-remain">' + left + '</b> 秒后自动上锁'
      : '已开锁 · 正在自动上锁…';
  }else{
    box.textContent = '已上锁';
  }
  const b = el('door-open-btn');
  if(b) b.disabled = !!d.on;
  const inv = el('door-invert');
  if(inv && document.activeElement !== inv) inv.checked = !!d.invert;
  const card = el('do-' + d.channel);
  if(card) card.classList.toggle('on', !!d.on);
}
