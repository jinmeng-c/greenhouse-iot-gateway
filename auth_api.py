# -*- coding: utf-8 -*-
"""登录 / 退出 / 人脸验证 / 认证日志 —— HTTP 接口层

所有路由都在这里，app.py 只负责创建 Flask、注册蓝图、启动网关。
以后加"身份相关"的接口，改这个文件就够了。
"""
import base64
import functools
import time

from flask import Blueprint, jsonify, redirect, render_template, request, session

import auth
import door_api
import media_hub
from web_common import b64_to_img, gateway

# 人脸识别依赖较重（opencv + numpy + torch + facenet_pytorch）。
# 没装或装不上时不让整个网关起不来：这里降级，人脸相关接口返回 503，其余功能照常。
try:
    import cv2
    import numpy as np
    import face_auth
    FACE_OK = True
    FACE_ERR = ''
except Exception as _e:                                     # noqa: BLE001
    cv2 = None
    np = None
    face_auth = None
    FACE_OK = False
    FACE_ERR = str(_e)


def _need_face(fn):
    """人脸接口统一守卫：模块不可用时返回 503，而不是 500。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not FACE_OK:
            return jsonify({'ok': False, 'available': False,
                            'error': '人脸模块未安装：%s' % FACE_ERR}), 503
        return fn(*args, **kwargs)
    return wrapper

bp = Blueprint('auth_api', __name__)

# 陌生人脸：连续 2 次检测到"有人脸但不在库"才告警，触发后 10 秒内不重复触发
_ALARM_NEED = 2
_ALARM_COOLDOWN = 10.0
_alarm_hits = {'miss': 0, 'next': 0.0}


# ---------------------------------------------------------------- 登录 / 退出
@bp.get('/login')
def login_page():
    if auth.is_logged(session):
        return redirect('/')
    return render_template('login.html')


@bp.post('/login')
def login_post():
    data = request.form or (request.get_json(silent=True) or {})
    user = str(data.get('username') or '').strip()
    pwd = str(data.get('password') or '')
    if auth.check_password(user, pwd):
        auth.start_session(session, user)
        auth.log('登录', '成功', '密码登录', user=user, ip=request.remote_addr)
        return redirect('/')
    auth.log('登录', '失败', '账号或密码错误 user=%s' % (user or '-'),
             ip=request.remote_addr)
    return render_template('login.html', error='账号或密码错误', username=user), 401


@bp.post('/api/login')
def api_login():
    """App 用的 JSON 登录（表单版 /login 保持不变）

    成功时 Flask 会自动下发 session cookie，App 侧保存 Cookie 后带在后续请求里。
    """
    data = request.get_json(silent=True) or request.form or {}
    user = str(data.get('username') or '').strip()
    pwd = str(data.get('password') or '')
    if auth.check_password(user, pwd):
        auth.start_session(session, user)
        token = auth.issue_token(user)
        auth.log('登录', '成功', 'App 密码登录', user=user, ip=request.remote_addr)
        return jsonify({'ok': True, 'user': user, 'role': auth.role_name(session),
                        'token': token})
    auth.log('登录', '失败', 'App 账号或密码错误 user=%s' % (user or '-'),
             ip=request.remote_addr)
    return jsonify({'ok': False, 'error': '账号或密码错误'}), 401


@bp.get('/logout')
@bp.post('/logout')
def logout():
    user = session.get('user', '')
    auth.revoke_token(auth.token_of(request))
    auth.log('退出', '成功', '主动退出', user=user, ip=request.remote_addr)
    auth.revoke(session)
    return redirect('/login')




# ---------------------------------------------------------------- 人脸验证
@bp.get('/api/face/status')
def api_face_status():
    """当前权限 + 人脸库状态（前端据此显示锁/解锁徽章）"""
    if not FACE_OK:
        return jsonify({
            'ok': True, 'available': False, 'error': '人脸模块未安装：%s' % FACE_ERR,
            'role': auth.role_name(session),
            'user': session.get('user', ''),
            'face_name': session.get('face_name', ''),
            'gallery': [],
        })
    ok, why = face_auth.available()
    conf = auth.load()
    return jsonify({
        'ok': True, 'available': ok, 'error': why,
        'role': auth.role_name(session),
        'user': session.get('user', ''),
        'face_name': session.get('face_name', ''),
        'gallery': face_auth.gallery_info(),
        'grace_seconds': conf.get('grace_seconds'),
        'verify_window': conf.get('verify_window'),
    })


@bp.post('/api/face/verify')
@_need_face
def api_face_verify():
    """抓拍一次摄像头做识别；识别通过就把当前会话升级为 admin

    purpose=door 时额外记一个"刚刷过脸"的时间戳，door_api 开锁要检查它，
    防止绕过人脸直接调 /api/door/unlock。
    """
    if not auth.is_logged(session):
        return jsonify({'ok': False, 'error': '未登录', 'need_login': True}), 401
    data = request.get_json(silent=True) or {}
    purpose = str(data.get('purpose') or 'admin').strip().lower()
    gh = gateway()
    conf = auth.load()
    # 人脸优先：视频监控若在跑，先停掉让出摄像头，否则这里必 503
    media_stopped = bool(media_hub.hub().stop_if_running(reason='face_verify'))
    try:
        r = face_auth.verify_camera(
            int(conf.get('camera_index') or 0),
            float(conf.get('threshold') or face_auth.DEFAULT_THRESHOLD),
            tries=6, interval=0.5,
            deadline=time.time() + float(conf.get('verify_window') or 30))
    except face_auth.FaceError as e:
        auth.log('人脸验证', '失败', str(e),
                 user=session.get('user'), ip=request.remote_addr)
        return jsonify({'ok': False, 'error': str(e), 'face': False}), 503

    if r.get('known'):
        auth.grant_admin(session, r.get('name'))
        auth.token_upgrade(auth.token_of(request), 'admin', r.get('name'))
        _alarm_hits['miss'] = 0
        if purpose == 'door':
            # 门锁专用：30 秒内允许调一次 /api/door/unlock
            session['door_verified_at'] = time.time()
            auth.log('门锁', '人脸通过', '为开锁而验证 姓名=%s' % r.get('name'),
                     user=session.get('user'), ip=request.remote_addr)
        # 识别成功 → 解除告警，按识别前的快照恢复灯/执行器
        if gh.alarm_view().get('on'):
            try:
                gh.exit_alarm()
            except Exception as e:
                auth.log('解除告警', '失败', str(e),
                         user=session.get('user'), ip=request.remote_addr)
        # 联动：刷脸成功 → 门锁开 → 1~2 秒后自动关回（异步，失败不影响验证）
        door_auto = {'queued': False}
        try:
            door_auto = door_api.start_face_unlock(gh, r.get('name'))
        except Exception as e:                               # noqa: BLE001
            auth.log('门锁', '联动异常', str(e),
                     user=session.get('user'), ip=request.remote_addr)
        auth.log('人脸验证', '成功', '姓名=%s 距离=%s' % (r.get('name'), r.get('distance')),
                 user=session.get('user'), ip=request.remote_addr)
        return jsonify({'ok': True, 'known': True, 'face': True,
                        'name': r.get('name'), 'distance': r.get('distance'),
                        'image': r.get('image', ''), 'role': 'admin',
                        'media_stopped': media_stopped,
                        'door_verified': purpose == 'door',
                        'door_auto': door_auto,
                        'alarm': gh.alarm_view()})

    # 有人脸但不在库（连续 N 次）→ 打开所有警报灯 + 灯带，直到有人识别成功
    alarm = gh.alarm_view()
    if r.get('face'):
        now = time.time()
        _alarm_hits['miss'] += 1
        if _alarm_hits['miss'] >= _ALARM_NEED and now >= _alarm_hits['next']:
            _alarm_hits['miss'] = 0
            _alarm_hits['next'] = now + _ALARM_COOLDOWN
            try:
                alarm = gh.enter_alarm('检测到未录入的人脸（距离 %s）' % r.get('distance'))
                auth.log('人脸告警', '已触发', '陌生面孔，警报灯 + 灯带已打开',
                         user=session.get('user'), ip=request.remote_addr)
            except Exception as e:
                auth.log('人脸告警', '失败', str(e),
                         user=session.get('user'), ip=request.remote_addr)

    auth.log('人脸验证', '失败',
             '未识别 face=%s 距离=%s' % (r.get('face'), r.get('distance')),
             user=session.get('user'), ip=request.remote_addr)
    return jsonify({'ok': False, 'known': False, 'face': bool(r.get('face')),
                    'name': r.get('name', ''), 'distance': r.get('distance'),
                    'image': r.get('image', ''),
                    'media_stopped': media_stopped,
                    'alarm': alarm,
                    'error': '未识别到已录入的人脸'})


@bp.post('/api/face/capture')
@_need_face
def api_face_capture():
    """抓一张当前画面给录入用（admin），顺带告诉前端有没有检测到人脸"""
    conf = auth.load()
    # 人脸优先：抓拍同样要独占摄像头
    media_stopped = bool(media_hub.hub().stop_if_running(reason='face_capture'))
    try:
        frame = face_auth.grab_frame(int(conf.get('camera_index') or 0))
    except face_auth.FaceError as e:
        return jsonify({'ok': False, 'error': str(e)}), 503
    try:
        r = face_auth.embed(frame)
    except face_auth.FaceError as e:
        return jsonify({'ok': False, 'error': str(e)}), 503
    ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    img = base64.b64encode(buf.tobytes()).decode('ascii') if ok else ''
    return jsonify({'ok': True, 'face': bool(r.get('face')),
                    'media_stopped': media_stopped,
                    'count': r.get('count', 0), 'image': img})


@bp.post('/api/face/enroll')
@_need_face
def api_face_enroll():
    """录入人脸（admin）：{"name":"张三","images":["data:image/jpeg;base64,...", ...]}"""
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    imgs = [b64_to_img(x) for x in (data.get('images') or [])]
    for f in request.files.getlist('images'):
        try:
            buf = np.frombuffer(f.read(), dtype=np.uint8)
            imgs.append(cv2.imdecode(buf, cv2.IMREAD_COLOR))
        except Exception:
            imgs.append(None)
    try:
        info = face_auth.enroll(name, imgs)
    except face_auth.FaceError as e:
        auth.log('录入人脸', '失败', str(e), user=session.get('user'), ip=request.remote_addr)
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        auth.log('录入人脸', '失败', str(e), user=session.get('user'), ip=request.remote_addr)
        return jsonify({'ok': False, 'error': str(e)}), 500
    auth.log('录入人脸', '成功', '姓名=%s 保存=%d 跳过=%d'
             % (info['name'], info['saved'], info['skipped']),
             user=session.get('user'), ip=request.remote_addr)
    return jsonify({'ok': True, 'result': info})


@bp.get('/api/auth/log')
def api_auth_log():
    """单独的身份认证日志（和操作日志分开）"""
    return jsonify({'ok': True, 'log': auth.recent(100)})


