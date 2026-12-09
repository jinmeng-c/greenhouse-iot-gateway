# -*- coding: utf-8 -*-
"""Web 层共用的小工具"""
import base64
import re

import cv2
import numpy as np
from flask import jsonify, redirect, request, session

import auth

# 播放器直连的路径：/api/media/hls/<ch>/index.m3u8、/media/live/<ch>/seg_00001.ts
_PLAY_PATH = re.compile(r'^/(?:api/media/hls|media/live)/([^/]+)/')

# 网关单例由 app.py 创建后注册到这里。蓝图（如 auth_api）通过 gateway() 取用，
# 避免蓝图反过来 import app（会循环导入）。
_GW = None


def bind_gateway(obj):
    """app.py 启动时调用一次：把 Greenhouse 实例交给 Web 层共用"""
    global _GW
    _GW = obj


def gateway():
    if _GW is None:
        raise RuntimeError('网关还没初始化：app.py 里要先 bind_gateway(gh)')
    return _GW


def b64_to_img(text):
    """data:image/jpeg;base64,... 或纯 base64 -> BGR ndarray"""
    s = str(text or "")
    if "," in s and s.strip().lower().startswith("data:"):
        s = s.split(",", 1)[1]
    try:
        buf = np.frombuffer(base64.b64decode(s), dtype=np.uint8)
    except Exception:
        return None
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def install_guard(app, readonly_post=()):
    """挂全局权限闸门：没登录 → 401/跳登录页；pending 只能读，写请求 403

    readonly_post：登录即可、不需要人脸验证的 POST 路径。
    从 app.py 抽出来，单独测试权限规则时不用启动串口/MQTT。
    """
    readonly = set(readonly_post)

    @app.before_request
    def _guard():
        p = request.path
        if p.startswith('/static') or p in ('/login', '/api/login'):
            return None
        # App 用令牌登录：请求头带 X-App-Token（或 query app_token）时按令牌恢复身份。
        # 注意：App 登录时也会拿到一个 pending 的 session cookie，
        # 所以「已登录」不代表令牌没用 —— 令牌是 admin 时必须提权，
        # 否则 App 端所有 admin 接口（拉 m3u8 / 截图 / 录像）都会 403。
        tok = auth.token_of(request)
        if tok and (not auth.is_logged(session)
                    or (not auth.is_admin(session) and auth.token_role(tok) == 'admin')):
            auth.apply_token(session, tok)
        # 播放器（AVPlayer / hls.js）直连 m3u8 和分片，只会带上地址里的签名播放钥匙 k：
        # 这类请求必须在这里放行，否则会被下面的 401 / 302 拦下 ——
        # 播放器读到的其实是登录页 JSON/HTML，一帧数据都没有，App 只报 5400102 黑屏。
        # 带 k 但校验不过 = 钥匙过期/被改过，要在 guard 就报出这个原因，
        # 不能落到下面的"未登录"，否则客户端只会看到一条误导性的 401。
        m = _PLAY_PATH.match(p)
        if m:
            k = request.args.get('k') or ''
            if auth.play_key_ok(m.group(1), k):
                return None
            if k:
                return jsonify({'ok': False, 'bad_key': True,
                                'error': '播放钥匙无效或已过期，请重新取播放地址'}), 403
        if not auth.is_logged(session):
            if p.startswith('/api/'):
                return jsonify({'ok': False, 'error': '未登录', 'need_login': True}), 401
            return redirect('/login')
        if (request.method != 'GET' and p not in readonly and p != '/logout'
                and not auth.is_admin(session)):
            return jsonify({'ok': False, 'error': '需要人脸验证', 'need_face': True}), 403
        return None

    @app.after_request
    def _no_store_html(resp):
        """HTML 页面一律不缓存

        否则浏览器里那份"未验证时的锁屏页面"会被复用：人脸验证通过后
        新标签打开 /media 仍然显示没有权限，刷新也一样。
        静态资源（js/css/hls 分片）不碰，保持正常缓存。
        """
        if not request.path.startswith('/static') and resp.mimetype == 'text/html':
            resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            resp.headers['Pragma'] = 'no-cache'
            resp.headers['Expires'] = '0'
        return resp

