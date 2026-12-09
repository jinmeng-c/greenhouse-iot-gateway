# -*- coding: utf-8 -*-
"""音视频监控 —— HTTP 接口层

规则（与《音视频监控实现方案.md》§10 一致）：
- 监控「按需启停」：只有 admin（人脸验证通过）能 start/stop/record/reload；
- 人脸优先：人脸/车牌接口进来前由 auth_api / plate_api 调 media_hub.stop_if_running()；
- 分片/m3u8 走播放地址签名：App 端先取 /api/media/play-url 拿带 k 的地址，
  AVPlayer 自己拉流也能过鉴权（不依赖内存令牌，网关重启不掉）。
"""
import json
import os
import re
import threading
import time

from flask import Blueprint, Response, jsonify, render_template, request, send_file

import auth
import media_hub

bp = Blueprint('media_api', __name__)

SEG_RE = re.compile(r'^seg_\d{5}\.ts$')
MP4_RE = re.compile(r'^[A-Za-z0-9_\-]+\.mp4$')


# ---------------------------------------------------------------- 小工具
def _j(payload, code=200):
    resp = Response(json.dumps(payload, ensure_ascii=False),
                    status=code, mimetype='application/json')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _deny_admin():
    """写接口再兜一层：guard 已经管了，这里防以后有人把路径加进 readonly_post"""
    sess = session_proxy()
    if auth.is_admin(sess):
        return None
    return _j({'ok': False, 'error': '需要人脸验证', 'need_face': True,
               'need_login': not auth.is_logged(sess)}, 403)


def session_proxy():
    from flask import session
    return session


def _body():
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict() or {}


def _hub():
    return media_hub.hub()


def _pick_ch(data=None, default_first=True):
    data = data or {}
    ch = str(data.get('ch') or request.args.get('ch') or '')
    if ch:
        return ch
    chs = list(_hub().channels.keys())
    return chs[0] if (default_first and chs) else ''


# ---------------------------------------------------------------- 会话
def _with_role(st):
    """把当前会话身份一起下发

    页面的锁屏/解锁以这个字段为准（每次轮询都刷新），
    不再只依赖服务端渲染 HTML 时的那一个常量 —— 那样一旦页面是旧的
    （缓存、或在另一个标签里刚验证完），就会一直锁着。
    """
    sess = session_proxy()
    st = dict(st)
    st['role'] = auth.role_name(sess)
    st['is_admin'] = auth.is_admin(sess)
    st['face_name'] = sess.get('face_name', '') if auth.is_admin(sess) else ''
    return st


def _state(probe=False):
    """统一的频道状态

    自动开启（拉起摄像头 + ffmpeg）要几秒且 start() 全程持锁，
    这时不能阻塞在 status() 上，先给一份「启动中」的短期状态，
    页面立刻能显示「已开启 / 启动中」，出画面后轮询自动切到真实状态。
    """
    hub = _hub()
    if getattr(hub, 'auto_starting', False) and not hub.running:
        return {'ok': True, 'running': True, 'starting': True,
                'started_by': '', 'started_at': '', 'stop_reason': '',
                'ffmpeg': media_hub.CONF['ffmpeg'], 'autostart': False,
                'idle_stop_seconds': int(media_hub.CONF.get('idle_stop_seconds') or 0),
                'channels': []}
    return hub.status(probe_camera=probe)


@bp.route('/api/media/channels')
def api_channels():
    st = _state(probe=str(request.args.get('probe') or '') == '1')
    return _j(_with_role(st))


@bp.route('/api/media/status')
def api_status():
    st = _state(probe=str(request.args.get('probe') or '') == '1')
    ch = request.args.get('ch')
    if ch:
        for c in st.get('channels', []):
            if c.get('id') == ch:
                st['channel'] = c
                break
    return _j(_with_role(st))


@bp.route('/api/media/start', methods=['POST'])
def api_start():
    deny = _deny_admin()
    if deny:
        return deny
    data = _body()
    ch = str(data.get('ch') or '')
    user = session_proxy().get('face_name') or session_proxy().get('user') or 'admin'
    res = _hub().start([ch] if ch and ch != 'all' else None, user=user)
    return _j(res, 200 if res.get('ok') else 409)


@bp.route('/api/media/stop', methods=['POST'])
def api_stop():
    deny = _deny_admin()
    if deny:
        return deny
    user = session_proxy().get('face_name') or session_proxy().get('user') or 'admin'
    res = _hub().stop(reason='explicit', user=user)
    return _j(res)


@bp.route('/api/media/reload', methods=['POST'])
def api_reload():
    deny = _deny_admin()
    if deny:
        return deny
    data = _body()
    user = session_proxy().get('face_name') or session_proxy().get('user') or 'admin'
    res = _hub().reload(str(data.get('ch') or '') or None, user=user)
    return _j(res, 200 if res.get('ok') else 409)


# ---------------------------------------------------------------- 播放
@bp.route('/api/media/play-url')
def api_play_url():
    """App 端取播放地址：网关签一把无状态播放钥匙塞进 query

    AVPlayer 拉 m3u8 / 分片时只会带上地址里的参数（没有 Cookie、没有 X-App-Token），
    所以不能依赖内存里的 App 令牌 —— 网关一重启令牌就没了，播放器拿到 401，
    分片一帧都读不到，App 只会报 5400102。签名钥匙只依赖持久化的 secret_key。
    """
    deny = _deny_admin()
    if deny:
        return deny
    ch = _pick_ch()
    if not ch or ch not in _hub().channels:
        return _j({'ok': False, 'error': '通道不存在'}, 404)
    base = request.host_url.rstrip('/')
    return _j({'ok': True, 'ch': ch, 'expires_in': auth.PLAY_TTL,
               'url': '%s/api/media/hls/%s/index.m3u8?k=%s' % (base, ch, auth.play_key(ch))})


@bp.route('/api/media/hls/<ch>/index.m3u8')
def api_playlist(ch):
    hub = _hub()
    # 两条鉴权路：浏览器带 Cookie（Flask session）走 is_admin；
    # 播放器只能靠地址里的签名钥匙 k。钥匙无效时按未授权处理，别放行。
    key = str(request.args.get('k') or '')
    signed = bool(key) and auth.play_key_ok(ch, key)
    if not signed and not auth.is_admin(session_proxy()):
        # 钥匙无效的情况 guard 已经先返回 403 bad_key，这里只剩"没登录/没验证"
        if not auth.is_logged(session_proxy()):
            return _j({'ok': False, 'error': '未登录', 'need_login': True}, 401)
        return _j({'ok': False, 'error': '需要人脸验证后才能观看监控',
                   'need_face': True}, 403)
    c = hub.channels.get(ch)
    if c is None:
        return _j({'ok': False, 'error': '通道不存在'}, 404)
    if not os.path.isfile(c.playlist):
        return _j({'ok': False, 'reason': 'not_started',
                   'error': '监控未开启，请先点「开始监控」'}, 409)
    try:
        with open(c.playlist, encoding='utf-8') as f:
            text = f.read()
    except OSError as e:
        return _j({'ok': False, 'error': '读取播放列表失败：%s' % e}, 500)

    hub.touch_playlist()
    base = request.host_url.rstrip('/') + '/media/live/%s/' % ch
    token = auth.token_of(request)
    # 延迟控制：m3u8 只下发最后几片。
    # 磁盘上仍按 list_size 保留分片，播放器多回看几片也不会 404；
    # 头部（TARGETDURATION / MEDIA-SEQUENCE）必须原样保留，播放器靠它们判活。
    # App/AVPlayer 从列表头起播，窗口越短起播越接近直播边缘，所以签名路只给 3 片
    # （HLS 直播列表低于 3 片，部分播放器会判定列表过短不播）；
    # 网页 hls.js 已配低延迟，仍按 serve_segments 来。
    if signed:
        keep = 3
    else:
        keep = max(2, int(media_hub.CONF.get('serve_segments') or 4))
    header, entries = [], []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith('#EXTINF'):
            entries.append([line, ''])
        elif entries and s and not s.startswith('#'):
            entries[-1][1] = s
        elif not entries:
            header.append(line)
    lines = list(header)
    if signed:
        # 支持的播放器会直接从直播边缘起播，不必再看窗口里最旧的那一片
        lines.append('#EXT-X-START:TIME-OFFSET=-1.000000')
    q = ('k=' + key) if signed else (('app_token=' + token) if token else '')
    for extinf, seg in entries[-keep:]:
        if not seg:
            continue
        lines.append(extinf)
        url = base + seg + (('?' + q) if q else '')
        lines.append(url)
    resp = Response('\n'.join(lines) + '\n', mimetype='application/vnd.apple.mpegurl')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@bp.route('/media/live/<ch>/<name>')
def media_segment(ch, name):
    c = _hub().channels.get(ch)
    if c is None or not SEG_RE.match(name):
        return _j({'ok': False, 'error': '分片不存在'}, 404)
    path = os.path.join(c.live_dir, name)
    if not os.path.isfile(path):
        return _j({'ok': False, 'error': '分片不存在'}, 404)
    return send_file(path, mimetype='video/mp2t', conditional=True,
                     max_age=3600)


@bp.route('/api/media/snapshot/<ch>')
def api_snapshot(ch):
    if not auth.is_admin(session_proxy()):
        return _j({'ok': False, 'error': '需要人脸验证', 'need_face': True}, 403)
    c = _hub().channels.get(ch)
    if c is None or not os.path.isfile(c.snapshot):
        return _j({'ok': False, 'error': '当前没有画面'}, 404)
    resp = send_file(c.snapshot, mimetype='image/jpeg', conditional=True)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@bp.route('/api/media/snapshot/save', methods=['POST'])
def api_snapshot_save():
    deny = _deny_admin()
    if deny:
        return deny
    res = _hub().save_snapshot(_pick_ch(_body()))
    return _j(res, 200 if res.get('ok') else 409)


# ---------------------------------------------------------------- 录像
@bp.route('/api/media/record/start', methods=['POST'])
def api_record_start():
    deny = _deny_admin()
    if deny:
        return deny
    res = _hub().record_start(_pick_ch(_body()))
    return _j(res, 200 if res.get('ok') else 409)


@bp.route('/api/media/record/stop', methods=['POST'])
def api_record_stop():
    deny = _deny_admin()
    if deny:
        return deny
    res = _hub().record_stop(_pick_ch(_body()))
    return _j(res, 200 if res.get('ok') else 409)


@bp.route('/api/media/recordings')
def api_recordings():
    deny = _deny_admin()
    if deny:
        return deny
    ch = str(request.args.get('ch') or '')
    items = _hub().recordings(ch)
    return _j({'ok': True, 'recordings': items})


@bp.route('/media/recordings/<name>')
def media_recording(name):
    if not auth.is_admin(session_proxy()):
        return _j({'ok': False, 'error': '需要人脸验证', 'need_face': True}, 403)
    if not MP4_RE.match(name):
        return _j({'ok': False, 'error': '文件名不合法'}, 404)
    path = os.path.join(media_hub.CONF['record_dir'], name)
    if not os.path.isfile(path):
        return _j({'ok': False, 'error': '录像不存在'}, 404)
    as_file = str(request.args.get('download') or '') == '1'
    return send_file(path, mimetype='video/mp4', conditional=True,
                     as_attachment=as_file, download_name=name)


# ---------------------------------------------------------------- 排障/页面
@bp.route('/api/media/devices')
def api_devices():
    return _j({'ok': True, 'devices': media_hub.probe_devices(media_hub.CONF['ffmpeg']),
               'camera_free': media_hub.camera_free(media_hub.CONF['camera_index'])})


def _auto_start(hub, user):
    """页面进来时的自动开启（放后台线程，别把页面加载卡住）"""
    hub.auto_starting = True
    try:
        res = hub.start(user=user)
        if not res.get('ok'):
            print('[media] 自动开启失败：%s' % (res.get('message') or res.get('reason')))
    except Exception as e:                                   # noqa: BLE001
        print('[media] 自动开启异常：%s' % e)
    finally:
        hub.auto_starting = False


@bp.route('/media')
def media_page():
    hub = _hub()
    sess = session_proxy()
    admin = auth.is_admin(sess)
    # 人脸验证通过（admin）打开本页 = 明确要看监控：自动 start，不用再手点
    if admin and not hub.running:
        user = sess.get('face_name') or sess.get('user') or 'admin'
        hub.auto_starting = True
        threading.Thread(target=_auto_start, args=(hub, user),
                         daemon=True, name='media-autostart').start()
    st = _state()
    return render_template('media.html', state=st, is_admin=admin,
                           role=auth.role_name(sess),
                           idle_stop=int(st.get('idle_stop_seconds') or 0))
