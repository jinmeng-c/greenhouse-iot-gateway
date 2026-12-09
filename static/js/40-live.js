/* ============================================================
   6. 实时刷新（只改数值/状态，不重建 DOM，不打断输入）
   ============================================================ */
function applyLive(){
  if(!ST) return;
  setText('ts', ST.ts || '--:--:--');
  setText('conn', ST.online ? '在线' : '离线');
  const dot = el('dot'); if(dot) dot.classList.toggle('on', !!ST.online);
  const srcEl = el('src');
  if(srcEl){
    if(ST.from_snapshot){
      srcEl.textContent = '历史快照';
      srcEl.style.color = 'var(--warn)';
    }else{
      srcEl.textContent = '实时';
      srcEl.style.color = 'var(--ok)';
    }
  }

  /* 执行器汇总 */
  const list = ST.do || [];
  const onN = list.filter(d => d.on).length;
  setText('do-sum', onN + '/' + list.length);
  const pd = el('pill-do'); if(pd) pd.classList.toggle('hot', onN > 0);

  /* 传感器数值 */
  (ST.sensors || []).forEach(s=>{
    const box = el('sn-' + s.key);
    if(box){
      (s.values || []).forEach(v=>{
        const vv = el('snvv-' + s.key + '-' + v.ch);
        if(vv) vv.textContent = v.value;
      });
      const f = el('snf-' + s.key);
      if(f) f.textContent = s.frame ? ('帧 ' + s.frame) : (s.note || '—');
      const e = el('sne-' + s.key);
      if(e){
        if(!s.ok && s.error){
          e.innerHTML = '<div class="badmsg">✕ ' + esc(s.error) + '</div>';
        }else if(s.note){
          e.innerHTML = '<div class="okmsg">' + esc(s.note) + '</div>';
        }else{
          e.innerHTML = '';
        }
      }
    }
  });

  /* 状态报文 */
  const fb = el('frame-box');
  if(fb){
    const sf = ST.status_frame;
    if(sf && sf.rx){
      fb.innerHTML = '<b style="color:var(--ok)">RX</b> ' + esc(sf.rx)
        + ' <span style="color:var(--dim)">← TX ' + esc(sf.tx) + '</span>';
    }else{
      fb.textContent = '等待控制器应答…';
    }
  }

  /* 执行器开关 */
  list.forEach(d=>{
    const card = el('do-' + d.ch);
    if(card){
      card.classList.toggle('on', !!d.on);
      const swl = el('swdo-' + d.ch);
      if(swl){
        const cb = swl.querySelector('input');
        if(cb && document.activeElement !== cb) cb.checked = !!d.on;
        const tx = swl.querySelector('.swtxt');
        if(tx) tx.textContent = d.on ? '开' : '关';
      }
    }
  });

  /* TCP 线圈（独立链路）：只更新 TCP 页的 tcpdo-/tcpswdo- 卡片 */
  const tcpMap = ST.tcp_do || {};
  Object.keys(tcpMap).forEach(dev=>{
    const st = tcpMap[dev] || {};
    const errBox = el('tcperr-' + dev);
    if(errBox){
      if(st.ok){
        errBox.textContent = '在线 · ' + (st.ms || 0) + ' ms';
        errBox.style.color = 'var(--ok)';
      }else{
        errBox.textContent = '离线：' + (st.error || '无应答');
        errBox.style.color = 'var(--bad)';
      }
    }
    (st.chs || []).forEach(d=>{
      const card = el('tcpdo-' + dev + '-' + d.ch);
      if(!card) return;
      card.classList.toggle('on', !!d.on);
      const swl = el('tcpswdo-' + dev + '-' + d.ch);
      if(swl){
        const cb = swl.querySelector('input');
        if(cb && document.activeElement !== cb) cb.checked = !!d.on;
        const tx = swl.querySelector('.swtxt');
        if(tx) tx.textContent = d.on ? '开' : '关';
      }
    });
  });

  /* 灯带记忆值 */
  const rv = ST.reg_values || {};
  Object.keys(rv).forEach(dev=>{
    Object.keys(rv[dev]).forEach(ch=>{
      const k = dev + '-' + ch;
      if(REGDIRTY.has(k)) return;
      const nEl = el('ri-' + k), rEl = el('rs-' + k);
      const v = rv[dev][ch];
      if(nEl && document.activeElement !== nEl) nEl.value = v;
      if(rEl && document.activeElement !== rEl) rEl.value = v;
    });
  });

  /* 灯带总开关 */
  const en = ST.enables || {};
  Object.keys(en).forEach(dev=>{
    const e = el('en-' + dev);
    if(!e) return;
    e.textContent = en[dev] ? '已打开' : '已关闭';
    e.style.color = en[dev] ? 'var(--ok)' : 'var(--dim)';
  });

  /* 全局自动控制（在「规则链」总览页） */
  const auto = ST.auto_control !== false;
  const swA = el('sw-auto');
  if(swA){
    const cb = swA.querySelector('input');
    if(cb && document.activeElement !== cb) cb.checked = auto;
    setText('auto-txt', auto ? '开' : '关');
  }

  /* 当前传感器的独立开关（在单个传感器的规则链页） */
  const sa = ST.sensor_auto || {};
  const swS = el('sw-sensor');
  if(swS && RDEV){
    const on = sa[RDEV] !== false;
    const cb = swS.querySelector('input');
    if(cb && document.activeElement !== cb) cb.checked = on;
    setText('sensor-auto-txt', on ? '开' : '关');
    // 总开关关了 → 各传感器的开关也停用（灰掉，点不动），层级关系一眼看出
    swS.classList.toggle('dis', !auto);
  }

  /* 运行统计 */
  const st = ST.stats || {};
  setText('st-rounds', st.rounds || 0);
  setText('st-ok', st.ok_rounds || 0);
  setText('st-stale', st.stale || 0);
  setText('st-crc', st.crc_err || 0);
  setText('st-tx', st.tx || 0);
  setText('st-rx', st.rx || 0);

  /* 规则触发状态 */
  syncRuleStates();

  /* 操作记录抽屉 */
  const drawerOpen = el('drawer') && el('drawer').classList.contains('show');
  if(drawerOpen){
    loadLogs(false);          // 抽屉开着就顺带刷新（4 秒节流）
  }else{
    LOGS = ST.log || [];
  }

  /* 门锁卡片（开锁倒计时） */
  if(typeof doorLive === 'function') doorLive();
}

function syncRuleStates(){
  const rows = ST && ST.rules ? ST.rules : [];
  document.querySelectorAll('[data-rstate]').forEach(tag=>{
    const nm = tag.dataset.rstate;
    const row = rows.find(r => r.name === nm);
    const active = row ? !!row.active : false;
    const enabled = row ? row.enabled !== false : true;
    tag.textContent = !enabled ? '已停用' : (active ? '已触发' : '待触发');
    tag.classList.toggle('ok', enabled && active);
    const card = tag.closest('.rcard');
    if(card){
      card.classList.toggle('hit', enabled && active);
      card.classList.toggle('off', !enabled);
    }
  });
}

/* ============================================================
   7. 动作
   ============================================================ */
const REGDIRTY = new Set();

async function toggleDo(ch, cb){
  const sw = el('swdo-' + ch);
  if(sw) sw.classList.add('busy');
  try{
    await jpost('/api/control', {ch: ch, on: !!cb.checked});
    toast('DO' + ch + ' 已' + (cb.checked ? '开启' : '关闭'));
  }catch(e){
    cb.checked = !cb.checked;
    toast('下发失败：' + e.message, true);
  }finally{
    if(sw) sw.classList.remove('busy');
    refresh();
  }
}

async function allSet(on){
  const a = el('btn-all-on'), b = el('btn-all-off');
  if(a) a.classList.add('busy'); if(b) b.classList.add('busy');
  try{
    const j = await jpost('/api/all', {on: !!on});
    const st = (j.result && j.result.states) || {};
    const vals = Object.values(st);
    const hit = vals.filter(v => v === on).length;
    toast('已全部' + (on ? '开启' : '关闭') + ' ' + hit + '/' + vals.length + ' 路'
      + (j.result && j.result.mode ? ' · ' + j.result.mode : ''));
  }catch(e){
    toast('批量指令失败：' + e.message, true);
  }finally{
    if(a) a.classList.remove('busy'); if(b) b.classList.remove('busy');
    refresh();
  }
}

function regInput(dev, ch, input){
  const k = dev + '-' + ch;
  REGDIRTY.add(k);
  const nEl = el('ri-' + k), rEl = el('rs-' + k);
  if(input === nEl && rEl) rEl.value = input.value;
  if(input === rEl && nEl) nEl.value = input.value;
}

async function sendReg(dev, ch){
  const nEl = el('ri-' + dev + '-' + ch);
  if(!nEl) return;
  const v = Number(nEl.value);
  if(!Number.isFinite(v)){ toast('请输入数字', true); return; }
  try{
    const j = await jpost('/api/register', {device: dev, channel: ch, value: v});
    REGDIRTY.delete(dev + '-' + ch);
    const r = j.result || {};
    toast((r.channel_name || ('通道' + ch)) + ' → ' + v + '（reg ' + r.reg + '）');
  }catch(e){
    toast('写入失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function sendRegAll(dev, value){
  try{
    const j = await jpost('/api/register/all', {device: dev, value: value});
    const r = j.result || {};
    toast(dev + ' 全部通道 → ' + value + '（成功 ' + r.ok_channels + ' 路）');
  }catch(e){
    toast('批量写入失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function setEnable(dev, on){
  try{
    await jpost('/api/register/enable', {device: dev, on: !!on});
    toast(dev + ' 总开关已' + (on ? '打开' : '关闭'));
  }catch(e){
    toast('总开关操作失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function toggleAuto(cb){
  const want = !!cb.checked;
  try{
    await jpost('/api/auto', {enabled: want});
    toast('自动控制总开关已' + (want ? '开启' : '关闭'));
  }catch(e){
    cb.checked = !want;
    toast('切换失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function toggleSensorAuto(dev, cb){
  const want = !!cb.checked;
  try{
    await jpost('/api/sensor/auto', {device: dev, enabled: want});
    toast('「' + devLabel(dev) + '」自动控制已' + (want ? '开启' : '关闭'));
  }catch(e){
    cb.checked = !want;
    toast('切换失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function toggleRule(name, cb){
  const want = !!cb.checked;
  try{
    await jpost('/api/rule/toggle', {name: name, enabled: want});
    toast('规则「' + name + '」已' + (want ? '启用' : '停用'));
    const txt = cb.parentNode.querySelector('.swtxt');
    if(txt) txt.textContent = want ? '启用' : '停用';
    await loadRules();
  }catch(e){
    cb.checked = !want;
    toast('切换失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function testRule(name){
  try{
    const j = await jpost('/api/rules/test', {name: name});
    const r = j.result || {};
    toast(r.value !== undefined ? ('测试成功：输出 ' + r.value) : '测试成功：已下发指令');
  }catch(e){
    toast('测试失败：' + e.message, true);
  }finally{
    refresh();
  }
}

async function delRule(name){
  if(!confirm('确定删除规则「' + name + '」吗？\n（会同时写回 config.yaml，旧配置自动备份）')) return;
  try{
    await jpost('/api/rules/delete', {name: name});
    toast('已删除规则：' + name);
    await loadRules();
    buildNav();
    if(VIEW === '#/chain'){
      renderChainPage();
    }else if(VIEW.indexOf('#/rules/') === 0){
      renderChain();
    }
  }catch(e){
    toast('删除失败：' + e.message, true);
  }
}

async function addThresholdRule(){
  readNrConds();
  readNrTgts();
  if(!NR.conds.length){ toast('至少加一个条件', true); return; }
  if(!NR.tgts.length){ toast('至少加一个目标', true); return; }

  for(let i = 0; i < NR.conds.length; i++){
    const c = NR.conds[i];
    if(!c.key){ toast('第 ' + (i + 1) + ' 个条件还没选字段', true); return; }
    if(c.shape === 'range'){
      if(num(c.tLo) >= num(c.tHi)){
        toast('第 ' + (i + 1) + ' 个条件：触发区间的下限要小于上限', true); return;
      }
      if(num(c.rLo) >= num(c.rHi)){
        toast('第 ' + (i + 1) + ' 个条件：解除区间的下限要小于上限', true); return;
      }
    }
  }

  const conditions = NR.conds.map((c, i)=>{
    const o = {source_key: c.key, join: (i === 0 ? 'or' : c.join), neg: !!c.neg};
    if(c.shape === 'range'){
      o.trigger = {op: c.tOp, lo: num(c.tLo), hi: num(c.tHi)};
      o.release = {op: c.rOp, lo: num(c.rLo), hi: num(c.rHi)};
    }else{
      o.trigger = {op: c.tOp, value: num(c.tVal)};
      o.release = {op: c.rOp, value: num(c.rVal)};
    }
    return o;
  });

  const targets = [];
  for(const t of NR.tgts){
    if(t.kind === 'coil'){
      targets.push({kind: 'coil', channel: num(t.coil), on: !!t.on});
    }else{
      const p = (t.reg || '').split(':');
      if(p.length !== 2){ toast('有目标还没选寄存器通道', true); return; }
      targets.push({kind: 'register', device: p[0], channel: Number(p[1]), on: !!t.on});
    }
  }

  const payload = {
    conditions: conditions,
    targets: targets,
    min_interval: num(el('nr-int').value, 10)
  };
  const nm = el('nr-name') ? el('nr-name').value.trim() : '';
  if(nm) payload.name = nm;
  await postNewRule(payload);
}

async function addMapRule(){
  const parts = (el('nr-light').value || '').split(':');
  if(parts.length !== 2){ toast('请选择映射目标', true); return; }
  const inLo = num(el('nr-inlo').value), inHi = num(el('nr-inhi').value);
  if(inHi <= inLo){ toast('"起"必须小于"止"（输入值小的那个填第一行）', true); return; }
  const payload = {
    mode: 'map',
    source_key: el('nr-key').value,
    target: {device: parts[0], channel: Number(parts[1])},
    input: [inLo, inHi],
    output: [num(el('nr-outlo').value), num(el('nr-outhi').value)],
    cooldown: num(el('nr-cool').value, 3),
    change_threshold: num(el('nr-chg').value, 5)
  };
  await postNewRule(payload);
}

async function postNewRule(payload){
  try{
    const j = await jpost('/api/rules/add', payload);
    toast('已新增规则：' + j.name);
    await loadRules();
    buildNav();
    // 加完把表单清空，免得连点两次加出两条一样的
    if(VIEW.indexOf('#/rules/') === 0){
      resetNR();
      renderNrConds();
      renderNrTgts();
    }
    renderChain();
  }catch(e){
    toast('新增失败：' + e.message, true);
  }
}

/* 把卡片里改过的数字写回 config.yaml（只提交本传感器的规则，别的不动） */
async function saveRuleEdits(){
  const mine = rulesOfSensor(RDEV);
  if(!mine.length){ toast('这条传感器还没有规则'); return; }
  const payload = [];
  mine.forEach(r=>{
    const nm = r.name;
    const q = 'input[data-r="' + cssq(nm) + '"]';
    const get = (k, gi)=>{
      const sel = q + (gi === undefined || gi === null ? '' : '[data-g="' + gi + '"]')
                + '[data-k="' + k + '"]';
      const e = document.querySelector(sel);
      return e ? Number(e.value) : null;
    };
    if(r.mode === 'map'){
      payload.push({
        name: nm, mode: 'map', enabled: r.enabled !== false,
        input: [get('in0'), get('in1')],
        output: [get('out0'), get('out1')],
        cooldown: get('cool'),
        change_threshold: get('chg')
      });
      return;
    }
    const groups = (r.groups || []).map((g, gi)=>{
      const trig = Object.assign({}, g.trigger);
      const rel = g.release ? Object.assign({}, g.release) : null;
      if(trig.op === 'outside' || trig.op === 'inside'){
        const a = get('lo', gi), b = get('hi', gi);
        if(a !== null) trig.lo = a;
        if(b !== null) trig.hi = b;
      }else{
        const v = get('value', gi);
        if(v !== null) trig.value = v;
      }
      if(rel){
        if(rel.op === 'outside' || rel.op === 'inside'){
          const a = get('rlo', gi), b = get('rhi', gi);
          if(a !== null) rel.lo = a;
          if(b !== null) rel.hi = b;
        }else{
          const v = get('rvalue', gi);
          if(v !== null) rel.value = v;
        }
      }
      return {trigger: trig, release: rel};
    });
    const iv = get('int');
    payload.push({name: nm, enabled: r.enabled !== false,
                  min_interval: (iv === null ? 10 : iv), groups: groups});
  });
  try{
    await jpost('/api/rules', {rules: payload});
    toast('已保存 ' + payload.length + ' 条规则的修改');
    await loadRules();
    renderChain();
  }catch(e){
    toast('保存失败：' + e.message, true);
  }
}

/* ============================================================
   7.5 设备配置弹窗
   ============================================================ */
const KINDS = {sensor: '传感器', coil: '线圈执行器', light: '寄存器灯具'};
let EDIT = null;          // 正在编辑的设备数组（含 _kind / _new 临时标记）
let CFG_OPEN = -1;        // 设备配置里当前展开的那台（一次只展开一台）

function kindOfDev(d){
  if(d.type === 'coil') return 'coil';
  if(d.category === 'light' || (d.type === 'register' && d.controllable)) return 'light';
  return 'sensor';
}

async function openCfg(hintKind){
  try{
    const j = await jget('/api/config');
    CFG = j.config || CFG;
    EDIT = JSON.parse(JSON.stringify(CFG.devices || []));
    EDIT.forEach(d=>{ d._kind = kindOfDev(d); d._new = false; });
    CFG_OPEN = -1;
    el('cfg-port').value = CFG.serial.port;
    el('cfg-baud').value = CFG.serial.baudrate;
    el('cfg-interval').value = CFG.serial.poll_interval;
    el('cfg-heartbeat').value = CFG.status.heartbeat_seconds;
    el('cfg-err').classList.remove('show');
    el('cfg-err').textContent = '';
    el('scan-out').classList.remove('show');
    const bks = j.backups || [];
    el('cfg-backup').textContent = bks.length
      ? ('最近备份：' + bks[0].time + '（' + bks[0].name + '）') : '暂无备份';
    renderCfgTable();
    el('cfgMask').classList.add('show');
    if(hintKind) toast('点下面「➕ ' + KINDS[hintKind] + '」新增一个，填完记得保存');
  }catch(e){
    toast('读取配置失败：' + e.message, true);
  }
}

function closeCfg(){ el('cfgMask').classList.remove('show'); }

function renderCfgTable(){
  const tb = el('cfg-body');
  if(!tb) return;
  if(!EDIT || !EDIT.length){
    tb.innerHTML = '<div class="emptybox">还没有设备，点下面的「➕」加一个</div>';
    return;
  }
  tb.innerHTML = EDIT.map((d, i)=>cfgRowHtml(d, i)).join('');
}

/* 展开/收起某台设备（一次只展开一台，切换前先把已改的值收回 EDIT） */
function toggleDev(i){
  syncCfgInputs();
  CFG_OPEN = (CFG_OPEN === i) ? -1 : i;
  renderCfgTable();
}

/* 紧凑列表行：一台一行，点「⚙ 配置」才展开字段 */
function cfgRowHtml(d, i){
  const proto = (String(d.protocol || 'serial').toLowerCase() === 'tcp') ? 'tcp' : 'serial';
  const open = (CFG_OPEN === i);
  const port = (CFG && CFG.serial && CFG.serial.port) ? CFG.serial.port : 'COM';
  const info = (proto === 'tcp')
    ? (d.ip || '?') + ':' + (d.port || 502) + ' · unit ' + num(d.slave_addr, 1)
    : port + ' · 从站 ' + num(d.slave_addr, 1);
  return '<div class="devrow' + (proto === 'tcp' ? ' tcp' : '') + (open ? ' open' : '') + '">'
    + '<div class="dr-head" onclick="toggleDev(' + i + ')">'
    + '<span class="dc-tag' + (proto === 'tcp' ? ' tcp' : '') + '">'
    + (proto === 'tcp' ? 'TCP' : '串口') + '</span>'
    + '<b>' + esc(d.display_name || d.device_name || ('新设备' + (i + 1))) + '</b>'
    + '<span class="dc-name">' + esc(d.device_name || '') + '</span>'
    + '<span class="dr-info">' + esc(info) + '</span>'
    + '<span class="dr-acts">'
    + '<button class="btn sm' + (open ? ' on' : '') + '" '
    + 'onclick="event.stopPropagation();toggleDev(' + i + ')">'
    + (open ? '收 起' : '⚙ 配置') + '</button>'
    + '<button class="btn sm del" onclick="event.stopPropagation();delDev(' + i
    + ')">删 除</button>'
    + '</span></div>'
    + (open ? '<div class="dr-body"><div class="dc-grid">' + cfgFieldsHtml(d, i)
        + '</div></div>' : '')
    + '</div>';
}

/* 展开后的字段网格（一次只渲染当前这台） */
function cfgFieldsHtml(d, i){
  const k = d._kind || kindOfDev(d);
  const proto = (String(d.protocol || 'serial').toLowerCase() === 'tcp') ? 'tcp' : 'serial';
  const fcs = (d.func_code || [3]).filter(x => x === 1 || x === 3 || x === 4);
  const fc = fcs[0] || (k === 'coil' ? 1 : 3);
  const wmax = (d.write_range && d.write_range[1]) || 255;
  const kindSel = ['sensor', 'coil', 'light'].map(x =>
    '<option value="' + x + '"' + (x === k ? ' selected' : '') + '>'
    + KINDS[x] + '</option>').join('');
  const protoSel = '<option value="serial"' + (proto === 'serial' ? ' selected' : '')
    + '>串口 RTU</option><option value="tcp"' + (proto === 'tcp' ? ' selected' : '')
    + '>Modbus TCP</option>';
  const fcSel = (k === 'coil')
    ? '<option value="1" selected>1 线圈</option>'
    : [3, 4].map(x => '<option value="' + x + '"' + (x === fc ? ' selected' : '')
        + '>' + x + (x === 3 ? ' 保持' : ' 输入') + '</option>').join('');
  const combSel = ['', 'hi_lo', 'lo_hi'].map(x =>
    '<option value="' + x + '"' + ((d.combine || '') === x ? ' selected' : '') + '>'
    + (x === '' ? '无' : (x === 'hi_lo' ? '高→低' : '低→高')) + '</option>').join('');
  const F = (label, inner, wide) =>
    '<label class="dc-f' + (wide ? ' wide' : '') + '"><span>' + label + '</span>'
    + inner + '</label>';
  let h = F('设备名', d._new
        ? '<input data-i="' + i + '" data-f="device_name" value="' + esc(d.device_name) + '">'
        : '<input value="' + esc(d.device_name) + '" disabled>')
    + F('显示名', '<input data-i="' + i + '" data-f="display_name" value="'
        + esc(d.display_name || '') + '">')
    + F('用途', '<select data-i="' + i + '" data-f="kind" onchange="onKindChange()">'
        + kindSel + '</select>')
    + F('通讯方式', '<select data-i="' + i + '" data-f="protocol" onchange="onProtoChange()">'
        + protoSel + '</select>');
  if(proto === 'tcp'){
    h += F('IP 地址', '<input data-i="' + i + '" data-f="ip" value="'
        + esc(d.ip || '') + '" placeholder="如 10.201.73.77">')
      + F('端口', '<input data-i="' + i + '" data-f="port" value="' + (d.port || 502) + '">')
      + F('Unit / 从站', '<input data-i="' + i + '" data-f="slave_addr" value="'
          + num(d.slave_addr, 1) + '">');
  }else{
    h += F('从站地址', '<input data-i="' + i + '" data-f="slave_addr" value="'
        + num(d.slave_addr, 1) + '">');
  }
  h += F('读功能码', '<select data-i="' + i + '" data-f="func0">' + fcSel + '</select>')
    + F(k === 'coil' ? '线圈起始地址' : '寄存器起始地址',
        '<input data-i="' + i + '" data-f="reg_addr" value="' + num(d.reg_addr) + '">')
    + F('数量', '<input data-i="' + i + '" data-f="reg_count" value="' + num(d.reg_count, 1) + '">')
    + F('换算除数', '<input data-i="' + i + '" data-f="scale" value="' + num(d.scale, 1) + '">')
    + F('通道 key（逗号）', '<input data-i="' + i + '" data-f="telemetry_key" value="'
        + esc((d.telemetry_key || []).join(',')) + '">', true)
    + F('32位合并', '<select data-i="' + i + '" data-f="combine">' + combSel + '</select>');
  if(k === 'light'){
    h += F('写入上限', '<input data-i="' + i + '" data-f="wmax" value="' + wmax + '">');
  }
  return h;
}

/* 「通讯方式」改了 → 收一遍输入 → 重渲（显隐 IP/端口栏） */
function onProtoChange(){ syncCfgInputs(); renderCfgTable(); }
/* 「用途」改了 → applyKind 重置结构字段 → 重渲让功能码/写入上限跟着变 */
function onKindChange(){ syncCfgInputs(); renderCfgTable(); }

/* 改用途时重置结构字段（现有设备不动就没人调这里） */
function applyKind(d, kind){
  if(kind === 'sensor'){
    d.type = 'register'; d.func_code = [3]; d.controllable = false; d.category = 'sensor';
    delete d.write_func; delete d.write_range; delete d.write_channels;
    delete d.enable_reg; delete d.enable_value; delete d.enable_always;
  }else if(kind === 'coil'){
    d.type = 'coil'; d.func_code = [1, 5, 15]; d.controllable = true; d.category = 'actuator';
    delete d.write_func; delete d.write_range; delete d.write_channels;
    delete d.enable_reg; delete d.enable_value; delete d.enable_always;
  }else{
    d.type = 'register'; d.controllable = true; d.category = 'light';
    if(!(d.func_code || []).includes(3)) d.func_code = [3, 6];
    d.write_func = 6;
    if(!d.write_range) d.write_range = [0, 255];
  }
}

/* 把表格里改过的值写回 EDIT（按 data-i 对应，行可能增删过） */
function syncCfgInputs(){
  document.querySelectorAll('#cfg-body input, #cfg-body select').forEach(elx=>{
    const i = Number(elx.dataset.i), f = elx.dataset.f;
    const d = EDIT && EDIT[i];
    if(!d || !f) return;
    const v = (elx.value !== undefined ? String(elx.value) : '').trim();
    if(f === 'device_name'){ d.device_name = v; return; }
    if(f === 'display_name'){ d.display_name = v; return; }
    if(f === 'kind'){
      if(v !== d._kind){ d._kind = v; applyKind(d, v); }
      return;
    }
    if(f === 'func0'){
      const n = Number(v);
      const cur = ((d.func_code || [3]).filter(x => x === 1 || x === 3 || x === 4))[0];
      if(n !== cur){
        if(n === 1){
          d.type = 'coil'; d.func_code = [1, 5, 15];
          d.controllable = true; d.category = 'actuator';
        }else{
          d.type = 'register'; d.func_code = [n];
          if(d.category === 'actuator') d.category = 'sensor';
        }
      }
      return;
    }
    if(f === 'combine'){ d.combine = v; return; }
    if(f === 'protocol'){ d.protocol = (v === 'tcp') ? 'tcp' : 'serial'; return; }
    if(f === 'ip'){ d.ip = v; return; }
    if(f === 'port'){ d.port = Number(v) || 502; return; }
    if(f === 'wmax'){ d.write_range = [0, Math.max(1, Number(v) || 255)]; return; }
    if(f === 'telemetry_key'){
      if(v) d.telemetry_key = v.split(',').map(s => s.trim()).filter(Boolean);
      return;
    }
    if(f === 'slave_addr' || f === 'reg_addr' || f === 'reg_count'){ d[f] = Number(v); return; }
    if(f === 'scale'){ d.scale = Number(v); return; }
  });
  /* 补齐长度：单位、通道 key、线圈通道名 */
  (EDIT || []).forEach(d=>{
    const n = Math.max(1, Number(d.reg_count) || 1);
    const units = d.units || [];
    d.units = Array.from({length: n}, (_, k) => units[k] || '');
    if(d.type === 'coil'){
      const dn = d.display_names || [];
      d.display_names = Array.from({length: n}, (_, k) => dn[k] || ('通道' + (k + 1)));
    }else{
      delete d.display_names;
    }
    const keys = d.telemetry_key || [];
    d.telemetry_key = Array.from({length: n}, (_, k) => keys[k] || ('v' + (k + 1)));
  });
}

function addDev(kind){
  syncCfgInputs();
  let n = EDIT.length + 1, name = 'device' + n;
  while(EDIT.some(d => d.device_name === name)){ n++; name = 'device' + n; }
  const d = {device_name: name, display_name: KINDS[kind] + n,
             protocol: 'serial', slave_addr: 1, reg_addr: 0, reg_count: 1, scale: 1,
             combine: '', telemetry_key: ['v1'], units: [''], _new: true, _kind: kind};
  if(kind === 'coil'){
    Object.assign(d, {type: 'coil', func_code: [1, 5, 15], controllable: true,
                      category: 'actuator', display_names: ['通道1']});
  }else if(kind === 'light'){
    Object.assign(d, {type: 'register', func_code: [3, 6], controllable: true,
                      category: 'light', write_func: 6, write_range: [0, 255],
                      readable: false});
  }else{
    Object.assign(d, {type: 'register', func_code: [3], controllable: false,
                      category: 'sensor', readable: true});
  }
  EDIT.push(d);
  CFG_OPEN = EDIT.length - 1;          // 新增的直接展开，省得再点一次
  renderCfgTable();
  const row = document.querySelector('.devrow.open');
  if(row && row.scrollIntoView) row.scrollIntoView({block: 'nearest'});
  toast('已新增（' + KINDS[kind] + '），填好参数后点「保存并生效」');
}

function delDev(i){
  const d = EDIT && EDIT[i];
  if(!d) return;
  if(!confirm('删除设备「' + (d.display_name || d.device_name) + '」（' + d.device_name + '）？\n\n'
    + '保存后才真正写进 config.yaml；如果还有规则引用它，服务端会拒绝保存并告诉你哪条规则。')) return;
  syncCfgInputs();
  EDIT.splice(i, 1);
  if(CFG_OPEN === i) CFG_OPEN = -1;
  else if(CFG_OPEN > i) CFG_OPEN--;
  renderCfgTable();
}

async function scanSlaves(){
  const out = el('scan-out');
  out.classList.add('show');
  out.textContent = '正在扫描 1~16 号从站（每台最多试 3 次，最长约 20 秒，期间采集会暂停）…';
  try{
    const j = await jget('/api/scan?start=1&end=16');
    if(!j.ok) throw new Error(j.error || '扫描失败');
    if(!j.found.length){
      out.textContent = '1~16 号都没有应答 —— 检查：①仿真「模拟实验」是否开启 '
        + '②串口是否被别的程序占着 ③设备是否上电/接线';
      return;
    }
    out.textContent = j.found.map(f=>{
      let s = '0x' + f.slave_addr.toString(16).toUpperCase().padStart(2, '0')
            + ' (' + f.slave_addr + ')';
      if(f.registers) s += '   寄存器03 → ' + JSON.stringify(f.registers);
      if(f.coils) s += '   线圈01(基址' + f.coil_base + ') → ' + JSON.stringify(f.coils);
      return s + '\n   帧 ' + (f.frame || '-');
    }).join('\n');
  }catch(e){
    out.textContent = '扫描失败：' + e.message;
  }
}

async function saveCfg(){
  const err = el('cfg-err');
  err.classList.remove('show');
  syncCfgInputs();
  let cfg;
  try{
    // 保存前重新拉一次配置，免得把别人后加的规则/开关覆盖掉
    const fresh = await jget('/api/config');
    cfg = fresh.config;
    cfg.serial = Object.assign({}, cfg.serial, {
      port: el('cfg-port').value.trim(),
      baudrate: Number(el('cfg-baud').value),
      poll_interval: Number(el('cfg-interval').value)
    });
    cfg.status = Object.assign({}, cfg.status, {
      heartbeat_seconds: Number(el('cfg-heartbeat').value)
    });
    cfg.devices = EDIT.map(d=>{
      const o = {};
      Object.keys(d).forEach(k=>{
        if(k === '_kind' || k === '_new' || k === '_origKind') return;
        o[k] = d[k];
      });
      if(!o.device_name) throw new Error('有设备没填设备名');
      if(String(o.protocol || 'serial').toLowerCase() === 'tcp'){
        if(!String(o.ip || '').trim())
          throw new Error('TCP 设备「' + o.device_name + '」没填 IP 地址');
        o.port = Number(o.port) || 502;
      }
      return o;
    });
  }catch(e){
    err.textContent = e.message;
    err.classList.add('show');
    return;
  }
  try{
    await jpost('/api/config', {config: cfg});
    toast('设备配置已保存并热生效');
    closeCfg();
    await reloadAll();
  }catch(e){
    err.textContent = e.message;
    err.classList.add('show');
  }
}

async function restoreCfg(){
  if(!confirm('恢复最近一次备份的配置？\n\n（当前配置会先自动备份成 _before_restore）')) return;
  const err = el('cfg-err');
  err.classList.remove('show');
  try{
    const j = await jpost('/api/config/restore', {});
    toast('已恢复备份：' + (j.restored || ''));
    closeCfg();
    await reloadAll();
  }catch(e){
    err.textContent = e.message;
    err.classList.add('show');
  }
}

/* ---------------- TCP 设备快速编辑（卡片上的 ✏️） ---------------- */
let TCPEDIT_NAME = '';

function openTcpEdit(name){
  const d = ((CFG && CFG.devices) || []).find(x => x.device_name === name);
  if(!d){ toast('没找到设备 ' + name, true); return; }
  TCPEDIT_NAME = name;
  el('te-name').textContent = d.device_name + '（' + (d.display_name || d.device_name) + '）';
  el('te-disp').value = d.display_name || '';
  el('te-ip').value = d.ip || '';
  el('te-port').value = d.port || 502;
  el('te-unit').value = d.slave_addr || 1;
  el('te-addr').value = (d.reg_addr !== undefined ? d.reg_addr : 0);
  el('te-count').value = d.reg_count || 1;
  el('te-scale').value = (d.scale !== undefined ? d.scale : 1);
  el('te-keys').value = (d.telemetry_key || []).join(',');
  const isCoil = d.type === 'coil';
  el('te-func-row').style.display = isCoil ? 'none' : '';
  el('te-func').value = String(((d.func_code || [3]).filter(x => x === 3 || x === 4)[0]) || 3);
  const e = el('te-err');
  e.classList.remove('show'); e.textContent = '';
  el('tcpMask').classList.add('show');
}

async function saveTcpEdit(){
  const err = el('te-err');
  err.classList.remove('show');
  try{
    const fresh = await jget('/api/config');   // 基于最新配置改，避免覆盖别人加的规则
    const cfg = fresh.config;
    const d = (cfg.devices || []).find(x => x.device_name === TCPEDIT_NAME);
    if(!d) throw new Error('设备已不存在：' + TCPEDIT_NAME);
    d.display_name = el('te-disp').value.trim() || d.display_name;
    d.protocol = 'tcp';
    d.ip = el('te-ip').value.trim();
    if(!d.ip) throw new Error('IP 地址不能为空');
    d.port = Number(el('te-port').value) || 502;
    d.slave_addr = Number(el('te-unit').value) || 1;
    d.reg_addr = Number(el('te-addr').value) || 0;
    d.reg_count = Math.max(1, Number(el('te-count').value) || 1);
    d.scale = Number(el('te-scale').value) || 1;
    const keys = el('te-keys').value.split(',').map(s => s.trim()).filter(Boolean);
    if(keys.length) d.telemetry_key = keys;
    if(d.type !== 'coil'){                     // 线圈固定 [1,5,15]，不动
      const f = Number(el('te-func').value);
      const wf = (d.func_code || []).filter(x => x !== 1 && x !== 3 && x !== 4);
      d.func_code = [f].concat(wf.length ? wf : (d.controllable ? [6] : []));
    }
    await jpost('/api/config', {config: cfg});
    toast('已保存并热生效');
    el('tcpMask').classList.remove('show');
    await reloadAll();
  }catch(e){
    err.textContent = e.message;
    err.classList.add('show');
  }
}

/* 配置变了之后：重拉 config / meta / 规则，重建左侧栏和当前页面 */
async function reloadAll(){
  try{
    const c = await jget('/api/config');
    CFG = c.config || CFG;
  }catch(e){ /* 忽略 */ }
  try{
    META = await jget('/api/rules/meta');
    (META.sources || []).forEach(s => { UNIT[s.key] = s.unit || ''; });
  }catch(e){ /* 忽略 */ }
  await loadRules();
  buildNav();
  route();
}

/* ============================================================
   8. 操作记录抽屉
   ============================================================ */
let LOG_FILTER = 'all';
let _logAt = 0;

async function loadLogs(force){
  if(!force && Date.now() - _logAt < 4000) return;
  _logAt = Date.now();
  try{
    const arr = await jget('/api/log');
    if(Array.isArray(arr)) LOGS = arr;
  }catch(e){ /* 拿不到就保持原样 */ }
  renderDrawer();
}

function openDrawer(){
  el('drawer').classList.add('show');
  renderDrawer();
  loadLogs(true);
}
function closeDrawer(){ el('drawer').classList.remove('show'); }

function setLogFilter(k){
  LOG_FILTER = k;
  document.querySelectorAll('#drawer-filter .ftab').forEach(b=>{
    b.classList.toggle('on', b.dataset.f === k);
  });
  renderDrawer();
}

function renderDrawer(){
  const box = el('drawer-body');
  if(!box) return;
  const all = LOGS || [];
  const list = all.filter(r => LOG_FILTER === 'all'
                            || (r.kind || 'other') === LOG_FILTER);
  if(!list.length){
    box.innerHTML = '<div class="emptybox">'
      + (all.length ? '这个分类下暂时没有记录' : '暂无记录') + '</div>';
    return;
  }
  box.innerHTML = list.map(r=>{
    return '<div class="logrow">'
      + '<span class="t">' + esc(r.time) + '</span>'
      + '<span class="a">' + esc(r.action) + '</span>'
      + '<span class="tag2">' + esc(r.target) + '</span>'
      + '<span class="m">' + esc(r.detail) + '</span>'
      + '<span class="tag2 ' + (r.ok ? 'ok' : '') + '">' + (r.ok ? '成功' : '失败') + '</span>'
      + '</div>';
  }).join('');
}

/* ============================================================
   9. 串口重连
   ============================================================ */
async function reopenSerial(){
  const b = el('btn-reopen');
  if(b) b.classList.add('busy');
  try{
    const j = await jpost('/api/serial/reopen', {});
    toast('串口已重连：' + (j.port || ''));
  }catch(e){
    toast('重连失败：' + e.message, true);
  }finally{
    if(b) b.classList.remove('busy');
    refresh();
  }
}

/* ============================================================
   10. 数据加载与轮询
   ============================================================ */
async function loadRules(){
  try{
    const j = await jget('/api/rules');
    RULES = j.rules || [];
  }catch(e){ RULES = RULES || []; }
}

async function refresh(){
  try{
    ST = await jget('/api/status');
  }catch(e){
    setText('conn', '服务断开');
    const dot = el('dot'); if(dot) dot.classList.remove('on');
    return;
  }
  applyLive();
}

async function pollLoop(){
  if(_busy){ setTimeout(pollLoop, 500); return; }
  _busy = true;
  try{ await refresh(); }
  finally{ _busy = false; setTimeout(pollLoop, 1000); }
}

async function boot(){
  try{
    const c = await jget('/api/config');
    CFG = c.config || {};
  }catch(e){
    CFG = {devices: [], rules: []};
    toast('读取配置失败：' + e.message + '（页面可能不完整）', true);
  }
  try{
    META = await jget('/api/rules/meta');
    (META.sources || []).forEach(s => { UNIT[s.key] = s.unit || ''; });
  }catch(e){ META = {sources: [], targets: [], lights: []}; }

  await loadRules();
  buildNav();
  if(!location.hash) location.hash = '#/sensors';
  route();
  pollLoop();
}
