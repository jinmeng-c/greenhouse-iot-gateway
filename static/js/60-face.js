/* ============================================================
   人脸验证：登录后强制弹窗，5 秒内不开始验证就退出登录
   ============================================================ */
const FACE = {status:null, forced:false, purpose:'admin', timer:null, left:5};

function faceEl(id){ return document.getElementById(id); }

function faceBadge(st){
  const b = faceEl('face-badge');
  if(!b) return;
  if(st && st.role === 'admin'){
    b.textContent = st.face_name || '管理员';
    b.style.color = 'var(--blue)';
  }else{
    b.textContent = '未验证';
    b.style.color = '';
  }
}

async function faceCheck(){
  try{
    const st = await jget('/api/face/status');
    FACE.status = st;
    faceBadge(st);
    if(st.role !== 'admin') faceOpen(true);
  }catch(e){ /* jget 已处理 401 跳转 */ }
}

function faceOpen(forced, purpose){
  FACE.forced = !!forced;
  FACE.purpose = purpose || 'admin';
  const isDoor = FACE.purpose === 'door';
  FACE.left = Number((FACE.status && FACE.status.grace_seconds) || 5);
  faceEl('facemask').classList.add('show');
  faceEl('face-title').textContent = isDoor ? '🔒 开锁需要人脸验证'
    : (forced ? '🔒 登录后需要人脸验证' : '👤 人脸验证');
  faceEl('face-sub').textContent = isDoor
    ? '验证通过后门锁打开，5 秒后自动上锁；验证失败不会退出登录。'
    : (forced ? '登录后只有查看权限。5 秒内未开始验证将自动退出登录。'
              : '验证通过后可下发指令、修改配置；管理员还可以录入新的人脸。');
  faceEl('face-msg').textContent = '请正对摄像头';
  faceEl('face-img').style.display = 'none';
  faceEl('face-start').disabled = false;
  faceEl('face-later').disabled = false;
  faceEl('face-start').textContent = '立即验证';
  faceEl('face-start').onclick = faceStart;
  const kick = forced && !isDoor;
  faceEl('face-later').style.display = kick ? '' : 'none';
  faceEl('face-close').style.display = kick ? 'none' : '';
  faceEl('face-enroll').style.display =
    (!isDoor && FACE.status && FACE.status.role === 'admin') ? '' : 'none';
  if(kick) faceTick();
  else faceEl('face-count').textContent = '';
}

function faceTick(){
  clearInterval(FACE.timer);
  faceEl('face-count').textContent = FACE.left > 0 ? FACE.left : '';
  FACE.timer = setInterval(()=>{
    FACE.left -= 1;
    faceEl('face-count').textContent = FACE.left > 0 ? FACE.left : '';
    if(FACE.left <= 0){
      clearInterval(FACE.timer);
      faceKick();
    }
  }, 1000);
}

function faceLater(){          // 再给 5 秒，倒计时结束自动退出
  FACE.left = Number((FACE.status && FACE.status.grace_seconds) || 5);
  faceEl('face-msg').textContent = '5 秒后仍未验证将退出登录';
  faceTick();
}

function faceKick(){
  faceEl('face-msg').textContent = '未在规定时间内完成验证，正在退出登录…';
  setTimeout(()=>{ location.href = '/logout'; }, 600);
}

async function faceStart(){
  clearInterval(FACE.timer);
  faceEl('face-count').textContent = '';
  faceEl('face-start').disabled = true;
  faceEl('face-later').disabled = true;
  faceEl('face-msg').textContent = '正在抓拍识别，请正对摄像头…';
  try{
    const r = await jpost('/api/face/verify', {purpose: FACE.purpose});
    if(r.image){
      const im = faceEl('face-img');
      im.src = 'data:image/jpeg;base64,' + r.image;
      im.style.display = '';
    }
    if(r.known){
      FACE.status = Object.assign({}, FACE.status, {role:'admin', face_name:r.name});
      faceBadge(FACE.status);
      faceEl('face-title').textContent = '✅ 验证通过';
      faceEl('face-msg').textContent = FACE.purpose === 'door'
        ? '欢迎，' + (r.name || '管理员') + '，正在开锁…'
        : '欢迎，' + (r.name || '管理员');
      faceEl('face-enroll').style.display = '';
      faceEl('face-close').style.display = '';
      faceEl('face-close').textContent = '关闭';
      if(FACE.purpose === 'door'){
        if(typeof doorAfterFace === 'function') doorAfterFace(r);
        return;
      }
      if(typeof toast === 'function') toast('已解锁管理员权限');
      setTimeout(()=>faceEl('facemask').classList.remove('show'), 800);
      return;
    }
    faceFail(r.error || '未识别到已录入的人脸',
             (r.alarm && r.alarm.on) ? '陌生面孔：所有警报灯和灯带已打开' : '');
  }catch(e){
    faceFail(e.message || '验证失败');
  }finally{
    faceEl('face-start').disabled = false;
    faceEl('face-later').disabled = false;
  }
}

function faceFail(msg, extra){
  faceEl('face-title').textContent = '❌ 验证未通过';
  if(FACE.purpose === 'door'){
    // 开门失败不踢人：门锁不动，允许重试或直接关闭
    faceEl('face-msg').textContent = (extra ? extra + '。' : '') + msg + '，请重试或关闭';
    faceEl('face-start').textContent = '重试';
    faceEl('face-start').onclick = faceStart;
    faceEl('face-count').textContent = '';
    return;
  }
  faceEl('face-msg').textContent = (extra ? extra + '。' : '') + msg + '（5 秒后自动退出登录）';
  faceEl('face-start').textContent = '重试';
  faceEl('face-start').onclick = faceStart;
  FACE.left = Number((FACE.status && FACE.status.grace_seconds) || 5);
  faceTick();
}

async function faceEnroll(){
  const name = (faceEl('face-name').value || '').trim();
  if(!name){ faceEl('face-msg').textContent = '请先输入姓名'; return; }
  faceEl('face-msg').textContent = '抓拍中：正脸 → 略左转 → 略右转…';
  const imgs = [];
  try{
    for(let i = 0; i < 3; i++){
      const c = await jpost('/api/face/capture', {});
      if(!c.face || !c.image){
        faceEl('face-msg').textContent = '第 ' + (i + 1) + ' 张没检测到人脸，请调整位置重试';
        return;
      }
      imgs.push('data:image/jpeg;base64,' + c.image);
      faceEl('face-msg').textContent = '已完成 ' + (i + 1) + '/3 张…';
      await new Promise(res => setTimeout(res, 600));
    }
    const r = await jpost('/api/face/enroll', {name:name, images:imgs});
    faceEl('face-msg').textContent = '录入成功：' + name +
      '（保存 ' + r.result.saved + ' 张，预检跳过 ' + r.result.skipped + ' 张）';
    FACE.status.gallery = r.result.gallery;
  }catch(e){
    faceEl('face-msg').textContent = '录入失败：' + e.message;
  }
}

function faceClose(){ faceEl('facemask').classList.remove('show'); }

window.addEventListener('load', ()=>{ faceCheck(); });
