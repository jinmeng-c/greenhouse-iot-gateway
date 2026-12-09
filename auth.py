# -*- coding: utf-8 -*-
"""登录会话与权限（网页端）

两级权限：
- pending：密码登录后、还没通过人脸验证 —— 只能看，所有写请求 403
- admin  ：人脸验证通过 —— 全部权限

配置在 auth.yaml（密码只存 sha256，改密码直接改这里）；
登录、验证、超时、踢出、录入人脸都单独写 auth_log.csv，不混进操作日志。
"""
import csv
import functools
import hashlib
import hmac
import os
import secrets
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE, 'auth.yaml')
LOG_PATH = os.path.join(BASE, 'auth_log.csv')
LOG_HEADER = ['时间', '用户', 'IP', '动作', '结果', '详情']

_PWD_DEFAULT = hashlib.sha256('greenhouse123'.encode('utf-8')).hexdigest()

DEFAULT = {
    'username': 'admin',
    'password_sha256': _PWD_DEFAULT,
    'grace_seconds': 5,        # 登录后 5 秒内必须点「开始验证」
    'verify_window': 30,       # 验证过程最长 30 秒
    'threshold': 0.8,          # 人脸欧氏距离阈值
    'camera_index': 0,         # 0 = 电脑自带摄像头
    'secret_key': '',
    'session_ttl': 12 * 3600,  # 登录会话有效期（秒）：期间刷新不掉线
    'admin_ttl': 12 * 3600,    # 人脸验证通过后 admin 身份有效期（秒）
}

_lock = threading.RLock()
_conf = None


# ========================================================= 配置
def _yaml():
    try:
        import yaml
        return yaml
    except Exception:
        return None


def _save_conf(conf):
    y = _yaml()
    if y is None:
        return
    with open(CONF_PATH, 'w', encoding='utf-8') as f:
        y.safe_dump(conf, f, allow_unicode=True, sort_keys=False)


def load(force=False):
    """读 auth.yaml；缺字段用默认值补，secret_key 没有就生成并写回"""
    global _conf
    with _lock:
        if _conf is not None and not force:
            return _conf
        conf = dict(DEFAULT)
        y = _yaml()
        if y is not None and os.path.isfile(CONF_PATH):
            try:
                with open(CONF_PATH, encoding='utf-8') as f:
                    conf.update(y.safe_load(f) or {})
            except Exception:
                pass
        changed = False
        if not conf.get('secret_key'):
            conf['secret_key'] = secrets.token_hex(32)
            changed = True
        if changed and y is not None:
            try:
                _save_conf(conf)
            except Exception:
                pass
        _conf = conf
        return _conf


def secret_key():
    return load()['secret_key']


def _ttl(name):
    try:
        v = float(load().get(name) or DEFAULT[name])
    except (TypeError, ValueError):
        v = float(DEFAULT[name])
    return v if v > 0 else float(DEFAULT[name])


def session_ttl():
    """登录会话有效期（秒）"""
    return _ttl('session_ttl')


def admin_ttl():
    """人脸验证后 admin 有效期（秒）"""
    return _ttl('admin_ttl')


def sha256(text):
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()


def check_password(username, password):
    conf = load()
    if str(username or '') != str(conf.get('username')):
        return False
    return hmac.compare_digest(sha256(password), str(conf.get('password_sha256')))


# ========================================================= 日志
def log(action, result, detail='', user='', ip=''):
    """写一行 auth_log.csv（独立日志，不混进 action_log.csv）"""
    row = [time.strftime('%Y-%m-%d %H:%M:%S'), user or '-', ip or '-',
           action, result, detail]
    with _lock:
        need_head = True
        if os.path.exists(LOG_PATH):
            try:
                with open(LOG_PATH, encoding='utf-8-sig') as f:
                    need_head = f.readline().strip() != ','.join(LOG_HEADER)
            except OSError:
                need_head = True
        try:
            with open(LOG_PATH, 'a', newline='', encoding='utf-8-sig') as f:
                w = csv.writer(f)
                if need_head:
                    w.writerow(LOG_HEADER)
                w.writerow(row)
        except OSError:
            pass


def recent(n=50):
    """最近 n 条（倒序），给网页单独展示"""
    if not os.path.exists(LOG_PATH):
        return []
    try:
        with open(LOG_PATH, encoding='utf-8-sig') as f:
            rows = list(csv.reader(f))
    except OSError:
        return []
    if not rows:
        return []
    body = rows[1:] if rows[0][:2] == LOG_HEADER[:2] else rows
    return [dict(zip(LOG_HEADER, r)) for r in body[-int(n):]][::-1]


# ========================================================= 会话
def start_session(sess, username):
    """密码登录成功：先给只读身份

    permanent=True：会话写进带过期时间的 cookie（session_ttl 小时），
    刷新页面只要没到期就还是 pending，不会掉回未登录。
    """
    sess.clear()
    sess['user'] = str(username)
    sess['role'] = 'pending'
    sess['since'] = time.time()
    sess.permanent = True


def grant_admin(sess, name=''):
    """人脸验证通过：升级为管理员（admin_since 决定 admin_ttl 到期时刻）"""
    sess['role'] = 'admin'
    sess['face_name'] = str(name or '')
    sess['admin_since'] = time.time()
    sess.permanent = True


def revoke(sess):
    sess.clear()


def _age_ok(stamp, ttl):
    try:
        ts = float(stamp or 0)
    except (TypeError, ValueError):
        return False
    return ts > 0 and (time.time() - ts) <= ttl


def is_logged(sess):
    if not sess.get('user') or sess.get('role') not in ('pending', 'admin'):
        return False
    # 服务端再兜一层过期判定：cookie 没被浏览器清掉也不会一直有效
    if not _age_ok(sess.get('since'), session_ttl()):
        return False
    return True


def is_admin(sess):
    if not is_logged(sess) or sess.get('role') != 'admin':
        return False
    # admin 与「验证通过的时刻」绑定：到期后自动降级回 pending（页面锁屏）
    return _age_ok(sess.get('admin_since'), admin_ttl())


# ========================================================= App 令牌
# 鸿蒙 http 客户端对 Set-Cookie 的回收不稳定，App 登录时额外发一个令牌，
# 后续请求带 X-App-Token 头即可维持登录态；网页端仍走 Flask session。
_TOKENS = {}
_TOKEN_TTL = 12 * 3600


def issue_token(username):
    tok = secrets.token_hex(16)
    _TOKENS[tok] = {'user': str(username), 'role': 'pending', 'face_name': '',
                    'since': time.time(), 'admin_since': 0}
    return tok


def token_of(req):
    return req.headers.get('X-App-Token') or req.args.get('app_token') or ''


def token_role(tok):
    """令牌当前角色（过期/不存在返回 ''）"""
    info = _TOKENS.get(tok) if tok else None
    if not info:
        return ''
    if time.time() - float(info.get('since') or 0) > _TOKEN_TTL:
        _TOKENS.pop(tok, None)
        return ''
    return str(info.get('role') or '')


def apply_token(sess, tok):
    """把令牌对应的身份灌进当前请求的 session（不通过 cookie 也能识别）"""
    info = _TOKENS.get(tok)
    if not info:
        return False
    if time.time() - info['since'] > _TOKEN_TTL:
        _TOKENS.pop(tok, None)
        return False
    sess['user'] = info['user']
    sess['role'] = info['role']
    sess['since'] = info['since']
    # admin 有效期跟「验证通过时刻」绑定；这里必须一起灌进去，
    # 否则 is_admin() 只看 role 没有 admin_since 会判定成非 admin
    if info.get('role') == 'admin':
        sess['admin_since'] = float(info.get('admin_since') or info['since'] or time.time())
    if info.get('face_name'):
        sess['face_name'] = info['face_name']
    return True


def token_upgrade(tok, role, face_name=''):
    """人脸验证通过后，把令牌对应身份升级成 admin"""
    info = _TOKENS.get(tok)
    if info:
        info['role'] = role
        info['face_name'] = str(face_name or '')
        if role == 'admin':
            info['admin_since'] = time.time()


def revoke_token(tok):
    _TOKENS.pop(tok, None)


# ========================================================= 播放地址签名
# m3u8 和分片是播放器自己发请求的（AVPlayer、hls.js），带不上 Cookie 也带不上
# X-App-Token，只能靠地址里的凭据。上面 _TOKENS 是内存字典，网关一重启就没了：
# 地址里的 app_token 随之失效 → 播放器 401 → 分片拉不到 → App 端 5400102 黑屏。
# 所以播放单独用一把无状态钥匙，k = 过期时间.签名，只依赖 auth.yaml 里持久化的
# secret_key 校验，网关重启、令牌过期都不影响播放。
PLAY_TTL = 12 * 3600
_PLAY_SCOPE = 'hls-play'


def _play_sign(ch, exp):
    msg = ('%s|%s|%d' % (_PLAY_SCOPE, ch, int(exp))).encode('utf-8')
    return hmac.new(secret_key().encode('utf-8'), msg, hashlib.sha256).hexdigest()[:32]


def play_key(ch, ttl=None):
    """给某个通道签一把播放钥匙（无状态，网关重启后依旧有效）"""
    exp = int(time.time()) + int(ttl or PLAY_TTL)
    return '%d.%s' % (exp, _play_sign(ch, exp))


def play_key_ok(ch, key):
    """校验播放钥匙：签名对且没过期"""
    try:
        exp_s, sig = str(key or '').split('.', 1)
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < time.time():
        return False
    return hmac.compare_digest(sig, _play_sign(ch, exp))


def role_name(sess):
    if not is_logged(sess):
        return 'guest'
    # 走 is_admin 而不是直接看 role 字段：admin 到期后这里要跟着变成 pending
    return 'admin' if is_admin(sess) else 'pending'


# ========================================================= Flask 装饰器
def require_login(fn):
    """只读接口：登录即可（pending 也算登录）"""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        from flask import jsonify, session
        if not is_logged(session):
            return jsonify({'ok': False, 'error': '未登录', 'need_login': True}), 401
        return fn(*a, **kw)
    return wrapper


def require_admin(fn):
    """写接口：必须是 admin（人脸验证通过）"""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        from flask import jsonify, session
        if not is_logged(session):
            return jsonify({'ok': False, 'error': '未登录', 'need_login': True}), 401
        if not is_admin(session):
            return jsonify({'ok': False, 'error': '需要人脸验证', 'need_face': True}), 403
        return fn(*a, **kw)
    return wrapper
