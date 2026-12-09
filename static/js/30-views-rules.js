/* ============================================================
   5. 页面：规则链（按传感器）
   ============================================================ */
function renderRulesPage(devName){
  const c = el('content');
  const dev = (CFG && CFG.devices ? CFG.devices : [])
    .find(d => d.device_name === devName);
  if(!dev){
    c.innerHTML = '<div class="viewhead"><h2>规则链</h2></div>'
      + '<div class="emptybox">找不到传感器「' + esc(devName) + '」</div>';
    return;
  }
  const fields = dev.telemetry_key || [];

  let h = '<div class="viewhead"><h2>规则链 · ' + esc(dev.display_name) + '</h2>'
        + '<span class="sub">从站 ' + dev.slave_addr + ' · reg ' + dev.reg_addr
        + ' · 共 ' + ruleCountOf(devName) + ' 条规则</span></div>';

  /* 顶部：这个传感器自己的自动控制开关（全局总开关在「规则链」总览页） */
  h += '<div class="autobar">'
     + '<span class="lab">' + esc(dev.display_name) + ' 自动控制</span>'
     + '<label class="sw" id="sw-sensor">'
     + '<input type="checkbox" onchange="toggleSensorAuto(\'' + esc(dev.device_name)
     + '\', this)">'
     + '<span class="track"></span><span class="swtxt" id="sensor-auto-txt">—</span></label>'
     + '<span class="hint">关掉 = 这个传感器的规则停手，'
     + '并把它的规则打开的执行器收回关闭（你手动动过的不动）</span>'
     + '</div>';

  /* 字段筛选：多通道传感器才显示 */
  if(fields.length > 1){
    h += '<div class="fieldtabs" id="ftabs">';
    fields.forEach(k=>{
      h += '<button class="ftab" data-f="' + esc(k) + '" onclick="setField(\'' + esc(k)
         + '\')">' + esc(keyName(k)) + '</button>';
    });
    h += '<button class="ftab on" data-f="all" onclick="setField(\'all\')">全部</button>';
    h += '</div>';
  }

  /* 规则链 */
  h += '<div class="panel"><div class="ttl">规 则 链'
     + '<button class="btn sm on" style="margin-left:auto" onclick="saveRuleEdits()">'
     + '保存修改</button>'
     + '<span class="cnt2" id="chain-cnt" style="margin-left:10px"></span>'
     + '</div><div id="chain"></div></div>';

  /* 添加规则 */
  h += '<div class="panel" style="margin-bottom:0"><div class="ttl">➕ 添 加 规 则</div>'
     + '<div class="addbox">'
     + '<div class="formrow"><span class="lab">方式</span>'
     + '<span class="seg" id="seg-mode">'
     + '<button data-m="threshold" class="on" onclick="setMode(\'threshold\')">阈值开关</button>'
     + '<button data-m="map" onclick="setMode(\'map\')">线性映射</button></span>'
     + '<span class="lab">规则名</span>'
     + '<input id="nr-name" placeholder="不填就自动起名" style="width:220px">'
     + '</div>'
     + '<div id="form-threshold">' + thresholdFormHtml() + '</div>'
     + '<div id="form-map" style="display:none">' + mapFormHtml() + '</div>'
     + '</div></div>';

  c.innerHTML = h;
  resetNR();
  renderNrConds();
  renderNrTgts();
  setField('all', true);
  applyLive();
}

/* ---------- 添加规则表单的状态（条件列表 + 目标列表） ---------- */
let NR = null;

function defaultCond(){
  const src = ((META && META.sources) || [])[0] || {};
  return {join: 'or', neg: false, key: src.key || '', shape: 'single',
          tOp: '<', tVal: 0, tLo: 0, tHi: 100,
          rOp: '>', rVal: 0, rLo: 0, rHi: 100};
}
function defaultTgt(){
  const t = {kind: 'coil', coil: 0, reg: '', on: true};
  const lights = (META && META.lights) || [];
  if(lights.length) t.reg = lights[0].device + ':' + lights[0].channel;
  return t;
}
function resetNR(){
  NR = {conds: [defaultCond()], tgts: [defaultTgt()]};
  const nm = el('nr-name');
  if(nm) nm.value = '';
}

/* 字段下拉：按传感器分组，可以跨传感器选（第 3 题要靠这个） */
function fieldOptionsHtml(sel){
  const byDev = {};
  ((META && META.sources) || []).forEach(s=>{
    (byDev[s.device] = byDev[s.device] || []).push(s);
  });
  let h = '';
  Object.keys(byDev).forEach(dev=>{
    h += '<optgroup label="' + esc(devLabel(dev)) + '">';
    byDev[dev].forEach(s=>{
      h += '<option value="' + esc(s.key) + '"' + (s.key === sel ? ' selected' : '') + '>'
         + esc(keyName(s.key)) + (s.unit ? '（' + esc(s.unit) + '）' : '') + '</option>';
    });
    h += '</optgroup>';
  });
  return h;
}

/* 数字框一改就同步进 NR 并刷新表达式（不重建 DOM，输入焦点不丢） */
function onNrInput(){
  readNrConds();
  renderNrExpr();
}

/* 单个条件里"触发/解除"那半截的输入框 */
function condInputsHtml(c, i, w, label){
  if(c.shape === 'range'){
    const op = (w === 't') ? c.tOp : c.rOp;
    const lo = (w === 't') ? c.tLo : c.rLo;
    const hi = (w === 't') ? c.tHi : c.rHi;
    const ops = (w === 't') ? [['outside', '不在'], ['inside', '在']]
                            : [['inside', '在'], ['outside', '不在']];
    return '<span class="cond">' + label + ' <select data-ci="' + i + '" data-cf="' + w
      + 'Op">'
      + ops.map(o => '<option value="' + esc(o[0]) + '"'
          + (op === o[0] ? ' selected' : '') + '>' + o[1] + '</option>').join('')
      + '</select>区间 <input type="number" class="num-sm" data-ci="' + i
      + '" data-cf="' + w + 'Lo" value="' + lo + '" oninput="onNrInput()">'
      + '<span class="u">~</span>'
      + '<input type="number" class="num-sm" data-ci="' + i + '" data-cf="' + w
      + 'Hi" value="' + hi + '" oninput="onNrInput()"></span>';
  }
  const op = (w === 't') ? c.tOp : c.rOp;
  const v = (w === 't') ? c.tVal : c.rVal;
  const ops = (w === 't')
    ? [['<', '低于'], ['>', '高于'], ['<=', '不高于'], ['>=', '不低于']]
    : [['>', '高于'], ['<', '低于'], ['>=', '不低于'], ['<=', '不高于']];
  return '<span class="cond">' + label + ' <select data-ci="' + i + '" data-cf="' + w + 'Op">'
    + ops.map(o => '<option value="' + esc(o[0]) + '"'
        + (op === o[0] ? ' selected' : '') + '>' + o[1] + '</option>').join('')
    + '</select><input type="number" class="num" data-ci="' + i + '" data-cf="' + w
    + 'Val" value="' + v + '" oninput="onNrInput()"></span>';
}

function renderNrConds(){
  const box = el('nr-conds');
  if(!box) return;
  box.innerHTML = NR.conds.map((c, i)=>{
    const joinSel = (i === 0)
      ? '<span class="jtag">若</span>'
      : '<select data-ci="' + i + '" data-cf="join" onchange="onCondChange()">'
        + '<option value="or"' + (c.join === 'or' ? ' selected' : '') + '>或</option>'
        + '<option value="and"' + (c.join === 'and' ? ' selected' : '') + '>且</option>'
        + '</select>';
    return '<div class="crow">'
      + joinSel
      + '<select data-ci="' + i + '" data-cf="key" onchange="onCondChange()">'
      + fieldOptionsHtml(c.key) + '</select>'
      + '<label class="chk"><input type="checkbox" data-ci="' + i + '" data-cf="neg"'
      + (c.neg ? ' checked' : '') + ' onchange="onCondChange()"> 非</label>'
      + '<select data-ci="' + i + '" data-cf="shape" onchange="onCondChange()">'
      + '<option value="single"' + (c.shape === 'single' ? ' selected' : '') + '>单个值</option>'
      + '<option value="range"' + (c.shape === 'range' ? ' selected' : '') + '>区间</option>'
      + '</select>'
      + '<button class="btn sm del" style="margin-left:auto" onclick="delCondRow('
      + i + ')">🗑</button>'
      + '<div class="crow2">' + condInputsHtml(c, i, 't', '触发')
      + '  ' + condInputsHtml(c, i, 'r', '解除') + '</div>'
      + '</div>';
  }).join('');
  renderNrExpr();
}

function readNrConds(){
  document.querySelectorAll('#nr-conds [data-ci]').forEach(e=>{
    const i = Number(e.dataset.ci), f = e.dataset.cf;
    const c = NR && NR.conds[i];
    if(!c) return;
    if(f === 'neg'){ c.neg = !!e.checked; return; }
    if(f === 'join'){ c.join = e.value; return; }
    if(f === 'key'){ c.key = e.value; return; }
    if(f === 'shape'){ c.shape = e.value; return; }
    const m = f.match(/^([tr])(Op|Val|Lo|Hi)$/);
    if(!m) return;
    const pre = m[1], suf = m[2];
    if(suf === 'Op') c[pre + 'Op'] = e.value;
    else c[pre + suf] = Number(e.value) || 0;
  });
}

function onCondChange(){ readNrConds(); renderNrConds(); }
function addCondRow(){
  readNrConds();
  NR.conds.push(defaultCond());
  renderNrConds();
}
function delCondRow(i){
  readNrConds();
  NR.conds.splice(i, 1);
  if(!NR.conds.length) NR.conds.push(defaultCond());
  renderNrConds();
}

function condText(c){
  const nm = keyName(c.key) + (c.neg ? '(非)' : '');
  if(c.shape === 'range') return nm + ' ' + (OP_CN[c.tOp] || c.tOp) + ' ' + num(c.tLo) + '~' + num(c.tHi);
  return nm + ' ' + (OP_CN[c.tOp] || c.tOp) + ' ' + num(c.tVal);
}

/* 表达式预览：先且后或 */
function renderNrExpr(){
  const box = el('nr-expr');
  if(!box || !NR) return;
  const blocks = [];
  let cur = [];
  NR.conds.forEach((c, i)=>{
    if(i > 0 && c.join === 'or'){ blocks.push(cur); cur = []; }
    cur.push(c);
  });
  if(cur.length) blocks.push(cur);
  const txt = blocks.map(blk => (blk.length > 1)
    ? '(' + blk.map(condText).join(' 且 ') + ')'
    : condText(blk[0])).join('  或  ');
  box.textContent = '表达式：' + (txt || '—');
}

/* ---------- 目标列表（右板） ---------- */
function renderNrTgts(){
  const box = el('nr-tgts');
  if(!box) return;
  if(!NR.tgts.length){
    box.innerHTML = '<div class="emptybox">至少要有 1 个目标</div>';
    return;
  }
  box.innerHTML = NR.tgts.map((t, i)=>{
    const kindSel = '<select data-ti="' + i + '" data-tf="kind" onchange="onTgtChange()">'
      + '<option value="coil"' + (t.kind === 'coil' ? ' selected' : '') + '>线圈 DO</option>'
      + '<option value="register"' + (t.kind === 'register' ? ' selected' : '') + '>寄存器</option>'
      + '</select>';
    let chSel = '';
    if(t.kind === 'coil'){
      const ctl = coilDev();
      if(ctl){
        for(let k = 0; k < ctl.reg_count; k++){
          const nm = (ctl.display_names && ctl.display_names[k]) ? ctl.display_names[k]
                                                                 : ('DO' + k);
          chSel += '<option value="' + k + '"' + (Number(t.coil) === k ? ' selected' : '')
                 + '>' + esc(nm) + ' (DO' + k + ')</option>';
        }
      }
    }else{
      ((META && META.lights) || []).forEach(l=>{
        const v = l.device + ':' + l.channel;
        chSel += '<option value="' + esc(v) + '"' + (t.reg === v ? ' selected' : '')
               + '>' + esc(l.name) + '</option>';
      });
    }
    const actSel = '<select data-ti="' + i + '" data-tf="on" onchange="onTgtChange()">'
      + '<option value="1"' + (t.on ? ' selected' : '') + '>'
      + (t.kind === 'coil' ? '打开' : '写满值') + '</option>'
      + '<option value="0"' + (t.on ? '' : ' selected') + '>'
      + (t.kind === 'coil' ? '关闭' : '归零') + '</option></select>';
    return '<div class="crow">' + kindSel
      + '<select data-ti="' + i + '" data-tf="ch" onchange="onTgtChange()">' + chSel + '</select>'
      + actSel
      + '<button class="btn sm del" style="margin-left:auto" onclick="delTgtRow('
      + i + ')">🗑</button></div>';
  }).join('');
}

function readNrTgts(){
  document.querySelectorAll('#nr-tgts [data-ti]').forEach(e=>{
    const i = Number(e.dataset.ti), f = e.dataset.tf;
    const t = NR && NR.tgts[i];
    if(!t) return;
    if(f === 'kind'){ t.kind = e.value; return; }
    if(f === 'on'){ t.on = (e.value === '1'); return; }
    if(f === 'ch'){
      if(t.kind === 'coil') t.coil = Number(e.value) || 0;
      else t.reg = e.value;
    }
  });
}

function onTgtChange(){ readNrTgts(); renderNrTgts(); }
function addTgtRow(){
  readNrTgts();
  NR.tgts.push(defaultTgt());
  renderNrTgts();
}
function delTgtRow(i){
  readNrTgts();
  NR.tgts.splice(i, 1);
  renderNrTgts();
}

/* 添加规则表单的骨架：左边条件、右边目标 */
function thresholdFormHtml(){
  return '<div class="addgrid">'
    + '<div class="addcol">'
    + '<div class="colhead">触发条件'
    + '<span class="colhint">行首选 且/或，"非"=取反；先算且再算或；字段可跨传感器</span></div>'
    + '<div id="nr-conds"></div>'
    + '<button class="btn sm on" onclick="addCondRow()">＋ 加一个条件</button>'
    + '<div class="exprline" id="nr-expr"></div>'
    + '</div>'
    + '<div class="addcol">'
    + '<div class="colhead">控制目标'
    + '<span class="colhint">一个条件可以同时控制多个执行器 / 寄存器</span></div>'
    + '<div id="nr-tgts"></div>'
    + '<button class="btn sm on" onclick="addTgtRow()">＋ 加一个目标</button>'
    + '</div>'
    + '</div>'
    + '<div class="formrow" style="margin-top:12px">'
    + '<span class="lab">防抖</span>'
    + '<input type="number" class="num-sm" id="nr-int" value="10"> 秒'
    + '<span style="font-size:11.5px;color:var(--dim)">'
    + '两次动作的最小间隔，防止在阈值附近来回跳</span></div>'
    + '<div class="formrow" style="margin-bottom:0">'
    + '<button class="btn on" onclick="addThresholdRule()">➕ 添加这条规则</button>'
    + '<span style="font-size:11.5px;color:var(--dim)">'
    + '触发成立就动作；所有条件的解除都满足才恢复；中间地带保持不动</span></div>';
}

function mapFormHtml(){
  let opts = '';
  (META && META.lights ? META.lights : []).forEach(l=>{
    opts += '<option value="' + esc(l.device) + ':' + l.channel + '">'
         + esc(l.name) + '</option>';
  });
  return '<div class="formrow"><span class="lab">映射字段</span>'
    + '<select id="nr-key" onchange="mapPreview()">' + fieldOptionsHtml('') + '</select>'
    + '<span class="lab">目标</span><select id="nr-light" onchange="mapPreview()">'
    + opts + '</select></div>'
    + '<div class="formrow"><span class="lab">映射</span>'
    + '<span class="cond">当值为 <input type="number" class="num" id="nr-inlo" value="0" '
    + 'oninput="mapPreview()"></span>'
    + '<span class="cond">时，输出 <input type="number" class="num" id="nr-outlo" value="255" '
    + 'oninput="mapPreview()"></span></div>'
    + '<div class="formrow"><span class="lab"></span>'
    + '<span class="cond">当值为 <input type="number" class="num" id="nr-inhi" value="100" '
    + 'oninput="mapPreview()"></span>'
    + '<span class="cond">时，输出 <input type="number" class="num" id="nr-outhi" value="0" '
    + 'oninput="mapPreview()"></span>'
    + '<span id="nr-dir" style="font-size:11.5px;color:var(--dim)"></span></div>'
    + '<div class="formrow"><span class="lab"></span>'
    + '<span class="lab" style="min-width:auto">变化≥</span>'
    + '<input type="number" class="num-sm" id="nr-chg" value="5">'
    + '<span class="lab" style="min-width:auto">冷却</span>'
    + '<input type="number" class="num-sm" id="nr-cool" value="3"> 秒</div>'
    + '<div class="formrow"><span id="nr-preview" class="preview">试算：—</span></div>'
    + '<div class="formrow" style="margin-bottom:0">'
    + '<button class="btn on" onclick="addMapRule()">➕ 添加这条规则</button>'
    + '<span style="font-size:11.5px;color:var(--dim)">'
    + '输出填大→小就是"值越大越小"，填小→大就是"值越大越大"</span></div>';
}

let RMODE = 'threshold';
function setMode(m){
  RMODE = m;
  document.querySelectorAll('#seg-mode button').forEach(b=>{
    b.classList.toggle('on', b.dataset.m === m);
  });
  el('form-threshold').style.display = (m === 'threshold') ? '' : 'none';
  el('form-map').style.display = (m === 'map') ? '' : 'none';
  if(m === 'map') mapPreview();
}

function curSensorValue(){
  const dev = sensors().find(d => d.device_name === RDEV);
  if(!dev || !ST) return null;
  const item = (ST.sensors || []).find(s => s.key === RDEV);
  if(!item || !item.ok) return null;
  const k = el('nr-key') ? el('nr-key').value : (dev.telemetry_key || [])[0];
  const v = (item.values || []).find(x => x.ch === k);
  return v ? v.value : null;
}

function mapPreview(){
  const inLo = num(el('nr-inlo') && el('nr-inlo').value);
  const inHi = num(el('nr-inhi') && el('nr-inhi').value);
  const outLo = num(el('nr-outlo') && el('nr-outlo').value);
  const outHi = num(el('nr-outhi') && el('nr-outhi').value);
  const d = el('nr-dir');
  if(d) d.textContent = (inHi === inLo) ? '输入上下限不能相同'
    : (outHi >= outLo ? '值越大 → 输出越大' : '值越大 → 输出越小');
  const p = el('nr-preview');
  if(!p) return;
  if(inHi === inLo){ p.textContent = '试算：输入范围无效'; return; }
  const v = curSensorValue();
  if(v === null){ p.textContent = '试算：当前没有该字段的数据'; return; }
  let ratio = (v - inLo) / (inHi - inLo);
  ratio = Math.max(0, Math.min(1, ratio));
  const out = Math.round(outLo + ratio * (outHi - outLo));
  p.textContent = '试算：当前 ' + v + ' → 输出 ' + out;
}

function setField(f, silent){
  RFIELD = f;
  document.querySelectorAll('#ftabs .ftab').forEach(b=>{
    b.classList.toggle('on', b.dataset.f === f);
  });
  renderChain();
  if(!silent) mapPreview();
}

function rulesOfSensor(devName){
  const out = [];
  RULES.forEach(r=>{
    if(r.mode === 'map'){
      const k = (r.source_text || '').split(',')[0];
      if(deviceOfKey(k) === devName) out.push(r);
      return;
    }
    const gs = r.groups || [];
    if(gs.some(g => g.device === devName)) out.push(r);
  });
  return out;
}

function ruleKeys(r){
  if(r.mode === 'map') return (r.source_text || '').split(',').filter(Boolean);
  const s = new Set();
  (r.groups || []).forEach(g => (g.keys || []).forEach(k => s.add(k)));
  return Array.from(s);
}

function renderChain(){
  const box = el('chain');
  if(!box) return;
  const all = rulesOfSensor(RDEV);
  const list = (RFIELD === 'all') ? all
    : all.filter(r => ruleKeys(r).includes(RFIELD));
  setText('chain-cnt', list.length + ' 条' + (RFIELD === 'all' ? '' : '（已按字段筛选）'));
  if(!list.length){
    box.innerHTML = '<div class="emptybox">这个传感器还没有规则，在下面添加第一条</div>';
    return;
  }
  box.innerHTML = list.map(r => ruleCardHtml(r)).join('');
  syncRuleStates();
}

function ruleCardHtml(r){
  const isMap = r.mode === 'map';
  const nm = esc(r.name);
  let body = '';

  if(isMap){
    const k = (r.source_text || '').split(',')[0];
    body += '<div class="rline"><span class="lk">映射</span>'
      + '<span class="cond">当 ' + esc(keyName(k)) + ' = '
      + '<input type="number" class="num" data-r="' + nm + '" data-k="in0" value="'
      + num(r.input && r.input[0]) + '"> 时输出 '
      + '<input type="number" class="num" data-r="' + nm + '" data-k="out0" value="'
      + num(r.output && r.output[0]) + '"></span></div>'
      + '<div class="rline"><span class="lk"></span>'
      + '<span class="cond">当 ' + esc(keyName(k)) + ' = '
      + '<input type="number" class="num" data-r="' + nm + '" data-k="in1" value="'
      + num(r.input && r.input[1]) + '"> 时输出 '
      + '<input type="number" class="num" data-r="' + nm + '" data-k="out1" value="'
      + num(r.output && r.output[1]) + '"></span></div>';
  }else{
    (r.groups || []).forEach((g, gi)=>{
      const src = (g.keys || []).map(keyName).join('/');
      const u = unitOf((g.keys || [])[0]);
      const joinTxt = (gi === 0) ? '若' : ((g.join === 'and') ? '且' : '或');
      const negTag = g.neg ? '<span class="tag2" style="margin-right:4px">非</span>' : '';
      body += '<div class="rline"><span class="lk">' + joinTxt + '</span>'
        + negTag + condHtml(g.trigger, nm, gi, 'trigger', src, u) + '</div>';
    });
  }

  /* 动作：一条规则可能有多个目标 */
  let acts = '';
  if(Array.isArray(r.targets) && r.targets.length){
    acts = r.targets.map(t => (t.kind === 'coil')
      ? ((t.on ? '打开 ' : '关闭 ') + esc(t.name || ('DO' + t.channel)))
      : ('写 ' + esc(t.name || ('通道' + t.channel)) + ' = ' + num(t.value))).join('、');
  }else{
    acts = esc(r.action || r.target || '');
  }
  body += '<div class="rline"><span class="lk">动作</span>'
       + '<span style="color:var(--txt)">' + acts + '</span></div>';

  if(isMap){
    body += '<div class="rline"><span class="lk">参数</span>'
      + '<span class="cond">变化≥ <input type="number" class="num-sm" data-r="' + nm
      + '" data-k="chg" value="' + num(r.change_threshold) + '"></span>'
      + '<span class="cond">冷却 <input type="number" class="num-sm" data-r="' + nm
      + '" data-k="cool" value="' + num(r.cooldown) + '"> 秒</span></div>';
  }else{
    let rels = '';
    (r.groups || []).forEach((g, gi)=>{
      const src = (g.keys || []).map(keyName).join('/');
      const u = unitOf((g.keys || [])[0]);
      if(g.release){
        rels += '<span class="cond" style="margin-right:14px">' + esc(src) + ' '
          + condHtml(g.release, nm, gi, 'release', '', u, true) + '</span>';
      }else{
        rels += '<span class="cond" style="margin-right:14px">' + esc(src)
          + ' 恢复正常</span>';
      }
    });
    body += '<div class="rline"><span class="lk">解除</span>' + rels + '</div>';
    body += '<div class="rline"><span class="lk">防抖</span>'
      + '<span class="cond"><input type="number" class="num-sm" data-r="' + nm
      + '" data-k="int" value="' + num(r.min_interval) + '"> 秒</span></div>';
  }

  const foot = '<div class="rfoot">'
    + '<span class="tag2" data-rstate="' + nm + '">—</span>'
    + '<label class="sw" id="swr-' + esc(r.name) + '">'
    + '<input type="checkbox" ' + (r.enabled ? 'checked' : '')
    + ' onchange="toggleRule(\'' + esc(r.name).replace(/'/g, "\\'") + '\', this)">'
    + '<span class="track"></span><span class="swtxt">' + (r.enabled ? '启用' : '停用') + '</span>'
    + '</label>'
    + '<span class="grow"></span>'
    + '<button class="btn sm" onclick="testRule(\'' + esc(r.name).replace(/'/g, "\\'") + '\')">测试</button>'
    + '<button class="btn sm del" onclick="delRule(\'' + esc(r.name).replace(/'/g, "\\'") + '\')">删除</button>'
    + '</div>';

  return '<div class="rcard ' + (isMap ? 'map' : '') + (r.enabled ? '' : ' off')
    + '" data-rcard="' + nm + '">'
    + '<div class="rhead"><span class="rname">' + nm + '</span>'
    + (isMap ? '<span class="tag2 blue">线性映射</span>' : '<span class="tag2">阈值开关</span>')
    + '</div>' + body + foot + '</div>';
}

/* 条件渲染：区间用两个框 + 中间 ~，整体 nowrap，绝不会竖排 */
function condHtml(t, rname, gi, kind, src, unit, noLabel){
  if(!t) return '<span style="color:var(--dim)">—</span>';
  const pre = noLabel ? '' : (esc(src) + ' ');
  if(t.op === 'outside' || t.op === 'inside'){
    const a = (kind === 'trigger') ? 'lo' : 'rlo';
    const b = (kind === 'trigger') ? 'hi' : 'rhi';
    return '<span class="cond">' + pre + esc(OP_CN[t.op] || t.op)
      + ' <input type="number" class="num-sm" data-r="' + rname + '" data-g="' + gi
      + '" data-k="' + a + '" value="' + num(t.lo) + '">'
      + '<span class="u">~</span>'
      + '<input type="number" class="num-sm" data-r="' + rname + '" data-g="' + gi
      + '" data-k="' + b + '" value="' + num(t.hi) + '">'
      + '<span class="u">' + esc(unit) + '</span></span>';
  }
  const key = (kind === 'trigger') ? 'value' : 'rvalue';
  return '<span class="cond">' + pre + esc(OP_CN[t.op] || t.op)
    + ' <input type="number" class="num" data-r="' + rname + '" data-g="' + gi
    + '" data-k="' + key + '" value="' + num(t.value) + '">'
    + '<span class="u">' + esc(unit) + '</span></span>';
}

/* ============================================================
   5.5 页面：规则链总览（传感器清单 + 所有规则）
   ============================================================ */
function renderChainPage(){
  const c = el('content');
  if(!c) return;
  const ss = sensors();
  const chain = chainNames();
  const rest = ss.filter(d => !chain.includes(d.device_name));

  let h = '<div class="viewhead"><h2>规则链总览</h2>'
        + '<span class="sub">' + chain.length + ' 个传感器 · ' + RULES.length + ' 条规则</span></div>';

  /* ---- 全局自动控制总开关（放这里，各传感器页面只管自己） ---- */
  h += '<div class="autobar">'
     + '<span class="lab">自动控制总开关</span>'
     + '<label class="sw" id="sw-auto">'
     + '<input type="checkbox" onchange="toggleAuto(this)">'
     + '<span class="track"></span><span class="swtxt" id="auto-txt">—</span></label>'
     + '<span class="hint">关掉 = 所有传感器的规则全部停手，'
     + '并把由规则打开的执行器收回到关闭（你手动动过的不动）；'
     + '开的时候还要看各传感器自己的开关</span>'
     + '</div>';

  /* ---- 上半：传感器清单 ---- */
  h += '<div class="panel"><div class="ttl">已 纳 入 规 则 链'
     + '<span class="cnt2">' + chain.length + ' 个传感器</span></div>';
  if(!chain.length){
    h += '<div class="emptybox">规则链里还没有传感器，用下面的下拉添加</div>';
  }
  chain.forEach(nm=>{
    const d = ss.find(x => x.device_name === nm);
    if(!d) return;
    h += '<div class="actcard" style="margin-bottom:8px">'
      + '<span class="led" style="background:var(--blue)"></span>'
      + '<div class="meta"><div class="nm">' + esc(d.display_name) + '</div>'
      + '<div class="ad">从站 ' + d.slave_addr + ' · reg ' + d.reg_addr + ' · '
      + (d.telemetry_key || []).length + ' 个字段 · ' + ruleCountOf(nm) + ' 条规则</div></div>'
      + '<button class="btn sm" onclick="go(\'#/rules/' + encodeURIComponent(nm)
      + '\')">进入配置</button>'
      + '<button class="btn sm del" onclick="chainRemove(\'' + esc(nm) + '\')">移出</button>'
      + '</div>';
  });
  h += '<div class="formrow" style="margin-top:12px;margin-bottom:0">'
     + '<span class="lab">添加传感器</span>';
  if(rest.length){
    h += '<select id="chain-add">'
       + rest.map(d => '<option value="' + esc(d.device_name) + '">'
           + esc(d.display_name) + '</option>').join('')
       + '</select>'
       + '<button class="btn on" onclick="chainAdd()">➕ 加入规则链</button>'
       + '<span style="font-size:11.5px;color:var(--dim)">'
       + '下拉里只有「设备配置里已有、还没加进来」的传感器</span>';
  }else{
    h += '<span style="font-size:12px;color:var(--dim)">'
       + '设备配置里的传感器都已经加进来了（要加新设备请去顶栏「⚙ 设备配置」）</span>';
  }
  h += '</div></div>';

  /* ---- 下半：所有规则 ---- */
  h += '<div class="panel" style="margin-bottom:0"><div class="ttl">所 有 规 则'
     + '<span class="cnt2">' + RULES.length + ' 条</span></div>';
  if(!RULES.length){
    h += '<div class="emptybox">还没有任何规则</div>';
  }else{
    h += '<div class="tblwrap"><table class="rtbl"><thead><tr>'
       + '<th style="width:150px">创建时间</th>'
       + '<th>规则名称</th>'
       + '<th style="width:140px">所属传感器</th>'
       + '<th style="width:120px">状态</th>'
       + '<th style="width:160px">操作</th>'
       + '</tr></thead><tbody>';
    RULES.forEach(r=>{
      const stt = ((ST && ST.rules) ? ST.rules.find(x => x.name === r.name) : null) || {};
      const enabled = (stt.enabled !== undefined) ? stt.enabled : (r.enabled !== false);
      const active = !!stt.active;
      const dev = ruleSourceDev(r);
      const tag = !enabled ? '已停用' : (active ? '已触发' : '待触发');
      h += '<tr>'
        + '<td style="font:11.5px ui-monospace,Consolas,monospace;color:var(--dim)">'
        + esc(r.created_at || '—') + '</td>'
        + '<td><b>' + esc(r.name) + '</b> '
        + (r.mode === 'map' ? '<span class="tag2 blue">映射</span>'
                            : '<span class="tag2">阈值</span>') + '</td>'
        + '<td style="color:var(--txt2)">' + esc(devLabel(dev)) + '</td>'
        + '<td><span class="tag2' + (enabled && active ? ' ok' : '') + '">' + tag + '</span></td>'
        + '<td><div class="btnrow">'
        + '<button class="btn sm" onclick="go(\'#/rules/' + encodeURIComponent(dev)
        + '\')">查看</button>'
        + '<button class="btn sm del" onclick="delRule(\''
        + esc(r.name).replace(/'/g, "\\'") + '\')">删除</button>'
        + '</div></td></tr>';
    });
    h += '</tbody></table></div>'
       + '<div style="margin-top:10px;font-size:11.5px;color:var(--dim)">'
       + '删除会立刻写回 config.yaml，旧配置自动备份到 config_backups/</div>';
  }
  h += '</div>';

  c.innerHTML = h;
}

async function chainAdd(){
  const s = el('chain-add');
  if(!s || !s.value){ toast('没有可添加的传感器', true); return; }
  const nm = s.value;
  try{
    const j = await jpost('/api/chain/sensors', {action: 'add', device: nm});
    CFG.rule_chain_sensors = j.chain;
    toast('已加入规则链：' + devLabel(nm));
    buildNav();
    renderChainPage();
  }catch(e){
    toast('添加失败：' + e.message, true);
  }
}

async function chainRemove(nm){
  if(!confirm('把「' + devLabel(nm) + '」移出规则链？\n\n'
    + '移出后左侧不再显示它（不会删除设备，也不会删掉它的规则）。\n'
    + '注意：它下面还有规则的话，服务端会拒绝移出，得先删掉规则。')) return;
  try{
    const j = await jpost('/api/chain/sensors', {action: 'remove', device: nm});
    CFG.rule_chain_sensors = j.chain;
    toast('已移出规则链：' + devLabel(nm));
    buildNav();
    renderChainPage();
  }catch(e){
    toast('移出失败：' + e.message, true);
  }
}

/* ============================================================
   5.8 页面：Modbus TCP 监控（TCP 独立链路）
   ============================================================ */

function renderTcpPage(){
  let h = '<div class="viewhead"><h2>TCP 监控</h2>'
        + '<span class="sub">配置里 protocol: tcp 的设备 · 随主链路每轮自动采集</span></div>';

  h += renderTcpDevices();   // ← TCP 传感器 / 线圈 / 灯带卡片

  el('content').innerHTML = h;
  applyLive();   // TCP 设备卡片立刻填上最新数据（sn-/snvv-/tcpdo- 等 id）
}

/* ---------------- TCP 设备区（配置里 protocol: tcp 的设备） ---------------- */
function renderTcpDevices(){
  const ds = tcpDevs();
  let h = '<div class="panel"><div class="ttl">TCP 设 备'
        + '<span class="cnt2">' + ds.length + ' 台 · 随主链路每轮自动采集</span></div>';
  if(!ds.length){
    return h + '<div class="emptybox">还没有 TCP 设备。点右上角「⚙ 设备配置」添加，'
         + '通讯方式选「Modbus TCP」</div></div>';
  }
  const cards = ds.filter(d =>
    d.type === 'coil'
    || (d.type === 'register' && d.category !== 'light'));
  h += '<div class="grid wide">';
  cards.forEach(d=>{
    if(d.type === 'coil') h += tcpCoilCard(d);
    else h += tcpSensorCard(d);
  });
  h += '</div></div>';
  ds.filter(d => d.type === 'register' && d.category === 'light')
    .forEach(d=>{ h += lightPanelHtml(d); });
  return h;
}

/* TCP 传感器卡片：id 规则与串口卡片一致，applyLive 自动填值/报错 */
function tcpSensorCard(d){
  const fields = d.telemetry_key || [];
  let h = '<div class="scard tcp" id="sn-' + esc(d.device_name) + '">'
     + '<h3>' + esc(d.display_name)
     + '<span class="ptag tcp">TCP</span>'
     + '<span class="addr">' + esc(d.ip || '?') + ':' + (d.port || 502)
     + ' · unit ' + d.slave_addr + ' · reg ' + d.reg_addr
     + (d.combine ? ' · 32位' : '') + '</span>'
     + '<button class="btn sm editbtn" onclick="openTcpEdit(\''
     + esc(d.device_name) + '\')">✏️ 编辑</button></h3>'
     + '<div class="vals" id="snv-' + esc(d.device_name) + '">';
  fields.forEach(k=>{
    h += '<div class="val"><div class="n">' + esc(keyName(k)) + '</div>'
       + '<div class="v"><span id="snvv-' + esc(d.device_name) + '-' + esc(k) + '">--</span>'
       + '<span class="u">' + esc(unitOf(k)) + '</span></div></div>';
  });
  h += '</div><div class="fr" id="snf-' + esc(d.device_name) + '">等待首轮采集…</div>'
     + '<div id="sne-' + esc(d.device_name) + '"></div></div>';
  return h;
}

/* TCP 线圈设备：独立链路，直接在卡片上开关（不经过门锁/规则/TB） */
function tcpCoilCard(d){
  const dev = esc(d.device_name);
  let h = '<div class="scard tcp"><h3>' + esc(d.display_name)
     + '<span class="ptag tcp">TCP</span>'
     + '<span class="addr">' + esc(d.ip || '?') + ':' + (d.port || 502)
     + ' · unit ' + d.slave_addr + ' · 基址 ' + d.reg_addr + '</span>'
     + '<button class="btn sm editbtn" onclick="openTcpEdit(\''
     + dev + '\')">✏️ 编辑</button></h3>'
     + '<div class="fr" id="tcperr-' + dev + '">等待首轮采集…</div>'
     + '<div class="btnrow" style="margin:2px 0 10px">'
     + '<button class="btn sm on" onclick="tcpAllSet(\'' + dev + '\', true)">全开</button>'
     + '<button class="btn sm off" onclick="tcpAllSet(\'' + dev + '\', false)">全关</button></div>'
     + '<div class="grid">';
  for(let i = 0; i < d.reg_count; i++){
    const nm = (d.display_names && d.display_names[i]) ? d.display_names[i] : ('DO' + i);
    h += '<div class="actcard" id="tcpdo-' + dev + '-' + i + '">'
       + '<span class="led"></span>'
       + '<div class="meta"><div class="nm">' + esc(nm) + '</div>'
       + '<div class="ad">DO' + i + ' · 线圈 0x'
       + (d.reg_addr + i).toString(16).toUpperCase().padStart(2, '0') + '</div></div>'
       + '<label class="sw" id="tcpswdo-' + dev + '-' + i + '">'
       + '<input type="checkbox" onchange="tcpToggleDo(\'' + dev + '\', ' + i + ', this)">'
       + '<span class="track"></span><span class="swtxt">关</span></label></div>';
  }
  h += '</div></div>';
  return h;
}

/* 单路开关：走 TCP 独立接口，不经过 /api/control（门锁/规则都不参与） */
async function tcpToggleDo(dev, ch, cb){
  const want = cb ? cb.checked : true;
  try{
    await jpost('/api/tcp/coil', {device: dev, ch: ch, on: want});
    toast(want ? '已写入 ON' : '已写入 OFF');
    refresh();
  }catch(e){
    if(cb) cb.checked = !want;
    toast('TCP 写入失败：' + e.message, true);
  }
}

async function tcpAllSet(dev, on){
  if(!confirm((on ? '全部开' : '全部关') + '「' + dev + '」的所有线圈？')) return;
  try{
    await jpost('/api/tcp/coil/all', {device: dev, on: on});
    toast(on ? '已全部开启' : '已全部关闭');
    refresh();
  }catch(e){
    toast('TCP 写入失败：' + e.message, true);
  }
}

