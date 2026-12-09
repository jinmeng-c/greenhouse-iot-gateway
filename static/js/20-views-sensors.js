/* ============================================================
   3. 页面：传感器数据
   ============================================================ */
function renderSensors(){
  const c = el('content');
  const ss = serialSensors();
  const nTcp = tcpDevs().length;
  let h = '<div class="viewhead"><h2>传感器数据</h2>'
        + '<span class="sub">共 ' + ss.length + ' 台串口设备 · 每秒刷新'
        + (nTcp ? '（另有 ' + nTcp + ' 台 TCP 设备在「TCP 监控」页）' : '') + '</span>'
        + '<button class="btn sm" style="margin-left:auto" '
        + 'onclick="openCfg(\'sensor\')">➕ 添加传感器</button></div>';

  h += '<div class="panel"><div class="ttl">实 时 读 数</div><div class="grid wide" id="sensor-grid">';
  if(!ss.length){
    h += '<div class="emptybox">还没有串口传感器。点顶栏「⚙ 设备配置」添加一台'
       + (nTcp ? '；TCP 传感器请去「TCP 监控」页查看' : '') + '</div>';
  }
  ss.forEach(d=>{
    const fields = d.telemetry_key || [];
    h += '<div class="scard" id="sn-' + esc(d.device_name) + '">'
       + '<h3>' + esc(d.display_name)
       + '<span class="addr">从站 ' + d.slave_addr + ' · reg ' + d.reg_addr
       + (d.combine ? ' · 32位' : '') + '</span></h3>'
       + '<div class="vals" id="snv-' + esc(d.device_name) + '">';
    fields.forEach(k=>{
      h += '<div class="val"><div class="n">' + esc(keyName(k)) + '</div>'
         + '<div class="v"><span id="snvv-' + esc(d.device_name) + '-' + esc(k) + '">--</span>'
         + '<span class="u">' + esc(unitOf(k)) + '</span></div></div>';
    });
    h += '</div><div class="fr" id="snf-' + esc(d.device_name) + '">等待首轮采集…</div>'
       + '<div id="sne-' + esc(d.device_name) + '"></div></div>';
  });
  h += '</div></div>';

  h += '<div class="panel"><div class="ttl">控 制 器 状 态 报 文'
     + '<span class="cnt2" id="frame-ts"></span></div>'
     + '<div id="frame-box" style="font:12px ui-monospace,Consolas,monospace;'
     + 'color:var(--txt2);word-break:break-all">等待首轮采集…</div></div>';

  h += footerHtml();
  c.innerHTML = h;
  applyLive();
}

function footerHtml(){
  return '<div class="panel" style="margin-bottom:0"><div class="ttl">运 行 统 计</div>'
    + '<div class="btnrow" style="gap:18px;font-size:12px;color:var(--dim)">'
    + '<span>轮次 <b id="st-rounds" style="color:var(--txt)">0</b></span>'
    + '<span>成功 <b id="st-ok" style="color:var(--txt)">0</b></span>'
    + '<span>丢帧 <b id="st-stale" style="color:var(--txt)">0</b></span>'
    + '<span>CRC 错 <b id="st-crc" style="color:var(--txt)">0</b></span>'
    + '<span>TX <b id="st-tx" style="color:var(--txt)">0</b> B</span>'
    + '<span>RX <b id="st-rx" style="color:var(--txt)">0</b> B</span>'
    + '<span style="margin-left:auto">' + APP_META.version + ' · 启动于 ' + APP_META.started + '</span>'
    + '</div></div>';
}

/* ============================================================
   4. 页面：执行器（手动控制）
   ============================================================ */
function renderActuators(){
  const c = el('content');
  const ctl = serialCoilDev();
  const ls = serialLights();
  const nDo = ctl ? ctl.reg_count : 0;
  const nCh = ls.reduce((a, d) => a + (d.reg_count || 0), 0);
  const nTcp = tcpDevs().length;

  let h = '<div class="viewhead"><h2>执行器</h2>'
        + '<span class="sub">' + nDo + ' 路线圈 + ' + nCh + ' 个寄存器通道（串口）'
        + (nTcp ? ' · TCP 设备在「TCP 监控」页' : '') + '</span></div>';

  h += '<div class="panel"><div class="ttl">线 圈 输 出（ADAM-4150）'
     + '<span class="cnt2">' + esc(ctl ? ('从站 ' + ctl.slave_addr + ' · 基址 ' + ctl.reg_addr) : '未配置') + '</span></div>';
  h += '<div class="btnrow" style="margin-bottom:12px">'
     + '<button class="btn on" id="btn-all-on" onclick="allSet(true)">⚡ 一键全开</button>'
     + '<button class="btn off" id="btn-all-off" onclick="allSet(false)">⏹ 一键全关</button>'
     + '</div><div class="grid" id="do-grid">';
  if(ctl){
    const dd = (typeof doorInfo === 'function') ? doorInfo() : null;
    for(let i = 0; i < ctl.reg_count; i++){
      const nm = (ctl.display_names && ctl.display_names[i]) ? ctl.display_names[i] : ('DO' + i);
      if(dd && dd.channel === i){
        // 门锁单独一张卡片：开锁必须先刷脸，不走普通开关
        h += doorCardHtml(i, nm);
        continue;
      }
      h += '<div class="actcard" id="do-' + i + '">'
         + '<span class="led"></span>'
         + '<div class="meta"><div class="nm">' + esc(nm) + '</div>'
         + '<div class="ad">DO' + i + ' · 线圈 0x'
         + (ctl.reg_addr + i).toString(16).toUpperCase().padStart(2, '0') + '</div></div>'
         + '<label class="sw" id="swdo-' + i + '">'
         + '<input type="checkbox" onchange="toggleDo(' + i + ', this)">'
         + '<span class="track"></span><span class="swtxt">关</span></label></div>';
    }
  }else{
    h += '<div class="emptybox">配置里没有线圈型执行器</div>';
  }
  h += '</div></div>';

  if(ls.length){
    ls.forEach(d=>{ h += lightPanelHtml(d); });
  }

  h += '<div class="panel" style="margin-bottom:0"><div class="btnrow">'
     + '<button class="btn" onclick="openCfg(\'light\')">➕ 添加执行器</button>'
     + '<span style="font-size:11.5px;color:var(--dim)">'
     + '灯带这类寄存器设备按通道展开，每个通道都能单独被规则当目标；'
     + 'TCP 执行器在「TCP 监控」页</span></div></div>';

  c.innerHTML = h;
  applyLive();
}

/* 灯带（寄存器型执行器）面板：执行器页和 TCP 页共用 */
function lightPanelHtml(d){
  const rng = d.write_range || [0, 255];
  const chans = d.write_channels || [];
  const isTcp = isTcpDev(d);
  const where = isTcp
    ? ('TCP ' + esc(d.ip || '?') + ':' + (d.port || 502) + ' · unit ' + d.slave_addr)
    : ('从站 ' + d.slave_addr);
  let h = '<div class="panel"><div class="ttl">' + esc(d.display_name)
     + (isTcp ? ' <span class="ptag tcp">TCP</span>' : '')
     + '<span class="cnt2">' + where + ' · reg ' + d.reg_addr
     + '~' + (d.reg_addr + (d.reg_count || 1) - 1) + ' · 范围 ' + rng[0] + '~' + rng[1]
     + '</span>'
     + (isTcp ? '<button class="btn sm" onclick="openTcpEdit(\''
         + esc(d.device_name) + '\')">✏️ 编辑</button>' : '')
     + '</div>';
  if(d.enable_reg !== undefined && d.enable_reg !== null){
    h += '<div class="formrow" style="margin-bottom:12px">'
       + '<span class="lab">总开关</span>'
       + '<span style="font:11px ui-monospace,monospace;color:var(--dim)">reg '
       + d.enable_reg + '</span>'
       + '<span id="en-' + esc(d.device_name) + '" style="font-size:12px;color:var(--dim)">—</span>'
       + '<button class="btn sm on" onclick="setEnable(\'' + esc(d.device_name) + '\',true)">打开</button>'
       + '<button class="btn sm off" onclick="setEnable(\'' + esc(d.device_name) + '\',false)">关闭</button>'
       + '</div>';
  }
  for(let i = 0; i < (d.reg_count || 0); i++){
    const cn = (chans[i] !== undefined) ? chans[i] : ('通道' + (i + 1));
    h += '<div class="chrow">'
       + '<span class="cname">' + esc(cn) + '</span>'
       + '<span class="creg">reg ' + (d.reg_addr + i) + '</span>'
       + '<input type="range" id="rs-' + esc(d.device_name) + '-' + i + '" min="' + rng[0]
       + '" max="' + rng[1] + '" value="0" oninput="regInput(\'' + esc(d.device_name)
       + '\',' + i + ',this)">'
       + '<input type="number" class="num" id="ri-' + esc(d.device_name) + '-' + i
       + '" min="' + rng[0] + '" max="' + rng[1] + '" value="0" oninput="regInput(\''
       + esc(d.device_name) + '\',' + i + ',this)">'
       + '<button class="btn sm on" onclick="sendReg(\'' + esc(d.device_name) + '\',' + i
       + ')">发送</button></div>';
  }
  h += '<div class="btnrow" style="margin-top:12px">'
     + '<button class="btn sm" onclick="sendRegAll(\'' + esc(d.device_name) + '\','
     + rng[1] + ')">全部全亮</button>'
     + '<button class="btn sm off" onclick="sendRegAll(\'' + esc(d.device_name) + '\',0)">全部关闭</button>'
     + '</div></div>';
  return h;
}

