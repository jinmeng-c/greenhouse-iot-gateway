/* ============================================================
   5. 车牌识别 / 停车场
   ============================================================ */
async function jpostRaw(url, body){
  /* 和 jpost 一样处理 401/403，但业务失败(ok:false)不抛异常，
     这样"车位已满"这类结果也能把抓拍图和记录显示出来 */
  const r = await fetch(url, {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body || {})});
  let j = null;
  try{ j = await r.json(); }catch(e){ j = {ok:false, error:'HTTP ' + r.status}; }
  if(r.status === 401){ location.href = '/login'; throw new Error('未登录'); }
  if(r.status === 403 && j && j.need_face){
    if(typeof faceOpen === 'function') faceOpen(true);
    throw new Error(j.error || '需要人脸验证');
  }
  return j;
}

function platePollStop(){
  if(PLATETIMER){ clearTimeout(PLATETIMER); PLATETIMER = null; }
}
function platePollStart(){
  platePollStop();
  PLATETIMER = setTimeout(async ()=>{
    PLATETIMER = null;
    if(VIEW === '#/plate'){ await plateRefresh(); platePollStart(); }
  }, 5000);
}

async function plateRefresh(){
  try{
    const s = await jget('/api/plate/status');
    PLATE = s;
    platePaint(s);
    const b = el('plate-badge');
    if(b) b.textContent = s.free + '/' + s.total_slots;
  }catch(e){ /* 轮询失败静默，下一轮再试 */ }
}

function renderPlatePage(){
  const c = el('content');
  c.innerHTML = '<div class="viewhead"><h2>车牌识别</h2>'
    + '<span class="sub">一个摄像头自动判定进场 / 出场 · 识别成功自动记账</span></div>'
    + '<div class="panel"><div class="ttl">识 别</div>'
    + '<div class="btnrow">'
    + '<button class="btn on" id="plate-snap" onclick="plateSnap()">📷 抓拍识别</button>'
    + '<label class="btn" style="cursor:pointer;display:inline-block;margin:0">'
    + '🖼 选择图片<input type="file" accept="image/*" style="display:none" '
    + 'onchange="plateUpload(this)"></label>'
    + '<span style="font-size:11.5px;color:var(--dim)">'
    + '抓拍会连取 6 帧投票；无人脸验证时点按钮会先弹人脸框</span>'
    + '</div><div id="plate-result" style="margin-top:12px"></div></div>'
    + '<div id="plate-body"><div class="emptybox">加载中…</div></div>';
  plateRefresh();
  platePollStart();
}

function plateResult(j){
  const box = el('plate-result');
  if(!box) return;
  let h = '';
  const rec = j.record || {};
  if(j.best && j.best.code){
    h += '<div class="platepick"><div>'
      + '<span class="platenum">' + esc(j.best.code) + '</span>'
      + ' <span class="tag2' + (rec.registered ? ' ok' : '') + '">'
      + (rec.registered ? '已登记' + (rec.owner ? '·' + esc(rec.owner) : '') : '未登记')
      + '</span> <span class="tag2 blue">' + esc(rec.action || '—') + '</span>'
      + '<div style="margin-top:8px;font-size:12px;color:var(--dim)">'
      + '置信度 ' + Number(j.best.conf || 0).toFixed(3)
      + (j.votes ? ' · 命中 ' + j.votes + '/' + (j.frames || 0) + ' 帧' : '')
      + (rec.stay ? ' · 本次停留 ' + esc(rec.stay) : '')
      + '</div>'
      + (j.error ? '<div class="badmsg">' + esc(j.error) + '</div>' : '')
      + (rec.message ? '<div class="okmsg">' + esc(rec.message) + '</div>' : '')
      + '</div>';
    if(j.image) h += '<img src="data:image/jpeg;base64,' + j.image + '">';
    h += '</div>';
  }else{
    h += '<div class="badmsg">' + esc(j.error || '没有识别到车牌') + '</div>';
    if(j.image) h += '<div class="platepick" style="margin-top:8px">'
      + '<img src="data:image/jpeg;base64,' + j.image + '"></div>';
  }
  box.innerHTML = h;
}

async function plateSnap(){
  const b = el('plate-snap');
  el('plate-result').innerHTML = '<div class="okmsg">正在抓拍并识别（约 2~3 秒）…</div>';
  if(b){ b.classList.add('busy'); b.textContent = '识别中…'; }
  try{
    const j = await jpostRaw('/api/plate/recognize', {});
    plateResult(j);
    if(j.status) platePaint(j.status);
  }catch(e){
    el('plate-result').innerHTML = '<div class="badmsg">' + esc(e.message) + '</div>';
  }finally{
    if(b){ b.classList.remove('busy'); b.textContent = '📷 抓拍识别'; }
  }
}

async function plateUpload(inp){
  const f = inp.files && inp.files[0];
  if(!f) return;
  const fd = new FormData();
  fd.append('file', f);
  el('plate-result').innerHTML = '<div class="okmsg">正在识别图片…</div>';
  try{
    const r = await fetch('/api/plate/upload', {method:'POST', body: fd});
    let j = null;
    try{ j = await r.json(); }catch(e){ j = {ok:false, error:'HTTP ' + r.status}; }
    if(r.status === 401){ location.href = '/login'; return; }
    if(r.status === 403 && j && j.need_face){
      if(typeof faceOpen === 'function') faceOpen(true);
      el('plate-result').innerHTML = '<div class="badmsg">需要先通过人脸验证</div>';
      return;
    }
    plateResult(j);
    if(j.status) platePaint(j.status);
  }catch(e){
    el('plate-result').innerHTML = '<div class="badmsg">' + esc(e.message) + '</div>';
  }finally{
    inp.value = '';
  }
}

function platePaint(s){
  const box = el('plate-body');
  if(!box) return;
  let h = '';

  /* ---- 车位 ---- */
  h += '<div class="panel"><div class="ttl">车 位'
    + '<span class="cnt2">' + (s.available ? '识别模型就绪'
        : esc(s.available_error || '识别模型未就绪')) + '</span></div>'
    + '<div class="btnrow" style="align-items:flex-end;gap:26px">'
    + '<div class="val"><div class="n">在场 / 总车位</div><div class="v">'
    + s.used + '<span class="u">/ ' + s.total_slots + '</span></div></div>'
    + '<div class="val"><div class="n">剩余车位</div><div class="v" style="color:'
    + (s.free > 0 ? 'var(--ok)' : 'var(--bad)') + '">' + s.free + '</div></div>'
    + '<div class="val"><div class="n">今日进场</div><div class="v">' + s.today_in + '</div></div>'
    + '<div class="val"><div class="n">今日出场</div><div class="v">' + s.today_out + '</div></div>'
    + '<div class="btnrow" style="margin-left:auto">'
    + '<span style="font-size:12px;color:var(--dim)">总车位</span>'
    + '<input id="plate-slots" type="number" class="num-sm" min="1" max="200" value="'
    + s.total_slots + '"><button class="btn sm" onclick="plateSetSlots()">保存</button>'
    + '</div></div>';

  if(s.in_park && s.in_park.length){
    h += '<div class="tblwrap" style="margin-top:14px"><table class="rtbl"><thead><tr>'
      + '<th style="width:150px">车牌</th><th>车主</th>'
      + '<th style="width:180px">进场时间</th><th style="width:90px">已停</th>'
      + '<th style="width:90px">状态</th></tr></thead><tbody>';
    s.in_park.forEach(p=>{
      h += '<tr><td><b>' + esc(p.plate) + '</b></td>'
        + '<td>' + esc(p.owner || '—') + '</td>'
        + '<td style="font:11.5px ui-monospace,Consolas,monospace;color:var(--dim)">'
        + esc(p.in_time) + '</td>'
        + '<td>' + esc(p.stay) + '</td>'
        + '<td><span class="tag2' + (p.registered ? ' ok' : '') + '">'
        + (p.registered ? '已登记' : '未登记') + '</span></td></tr>';
    });
    h += '</tbody></table></div>';
  }else{
    h += '<div class="emptybox">当前没有在场车辆</div>';
  }
  h += '</div>';

  /* ---- 白名单 ---- */
  h += '<div class="panel"><div class="ttl">车 辆 白 名 单'
    + '<span class="cnt2">' + (s.vehicles || []).length + ' 辆</span></div>'
    + '<div class="btnrow" style="margin-bottom:11px">'
    + '<input id="plate-new" type="text" placeholder="车牌号，如 粤B12345" style="width:175px">'
    + '<input id="plate-owner" type="text" placeholder="车主" style="width:110px">'
    + '<input id="plate-note" type="text" placeholder="备注" style="width:130px">'
    + '<button class="btn on" onclick="plateAddVeh()">➕ 添加</button></div>';
  if((s.vehicles || []).length){
    h += '<div class="tblwrap"><table class="rtbl"><thead><tr>'
      + '<th style="width:150px">车牌</th><th>车主</th><th>备注</th>'
      + '<th style="width:170px">录入时间</th><th style="width:80px">操作</th>'
      + '</tr></thead><tbody>';
    s.vehicles.forEach(v=>{
      h += '<tr><td><b>' + esc(v.plate) + '</b></td>'
        + '<td>' + esc(v.owner || '—') + '</td>'
        + '<td style="color:var(--txt2)">' + esc(v.note || '—') + '</td>'
        + '<td style="font:11.5px ui-monospace,Consolas,monospace;color:var(--dim)">'
        + esc(v.created || '—') + '</td>'
        + '<td><button class="btn sm del" onclick="plateDelVeh(\''
        + esc(v.plate).replace(/'/g, "\\'") + '\')">删除</button></td></tr>';
    });
    h += '</tbody></table></div>';
  }else{
    h += '<div class="emptybox">白名单为空；不在白名单里的车也能识别，只是会标成「未登记」</div>';
  }
  h += '</div>';

  /* ---- 停车日志 ---- */
  h += '<div class="panel" style="margin-bottom:0"><div class="ttl">停 车 日 志'
    + '<span class="cnt2">最近 ' + (s.log || []).length + ' 条</span></div>';
  if((s.log || []).length){
    h += '<div class="tblwrap"><table class="rtbl"><thead><tr>'
      + '<th style="width:170px">时间</th><th style="width:140px">车牌</th>'
      + '<th style="width:110px">动作</th><th>车主</th>'
      + '<th style="width:100px">停留时长</th><th style="width:120px">备注</th>'
      + '</tr></thead><tbody>';
    s.log.forEach(r=>{
      const bad = (r.note || '').indexOf('未登记') >= 0;
      h += '<tr' + (bad ? ' style="color:#ff9d96"' : '') + '>'
        + '<td style="font:11.5px ui-monospace,Consolas,monospace;color:var(--dim)">'
        + esc(r.time) + '</td>'
        + '<td><b>' + esc(r.plate) + '</b></td>'
        + '<td>' + esc(r.action) + '</td>'
        + '<td>' + esc(r.owner || '—') + '</td>'
        + '<td>' + esc(r.stay || '—') + '</td>'
        + '<td>' + esc(r.note || '—') + '</td></tr>';
    });
    h += '</tbody></table></div>';
  }else{
    h += '<div class="emptybox">还没有进出记录</div>';
  }
  h += '</div>';

  box.innerHTML = h;
}

async function plateSetSlots(){
  const v = el('plate-slots');
  if(!v) return;
  try{
    const j = await jpost('/api/plate/slots', {total_slots: Number(v.value)});
    toast('总车位已改为 ' + j.result.total_slots);
    platePaint(j.status);
  }catch(e){ toast('保存失败：' + e.message, true); }
}

async function plateAddVeh(){
  const p = el('plate-new'), o = el('plate-owner'), n = el('plate-note');
  if(!p || !p.value.trim()){ toast('车牌号不能为空', true); return; }
  try{
    const j = await jpost('/api/plate/vehicle', {plate:p.value.trim(),
      owner: o ? o.value.trim() : '', note: n ? n.value.trim() : ''});
    toast('已加入白名单：' + j.result.plate);
    platePaint(j.status);
  }catch(e){ toast('添加失败：' + e.message, true); }
}

async function plateDelVeh(plate){
  if(!confirm('把「' + plate + '」移出白名单？\n（已经进场的话不会被清掉，下次识别就变成未登记）')) return;
  try{
    const j = await jpost('/api/plate/vehicle/remove', {plate: plate});
    toast('已移出：' + j.result.plate);
    platePaint(j.status);
  }catch(e){ toast('删除失败：' + e.message, true); }
}
