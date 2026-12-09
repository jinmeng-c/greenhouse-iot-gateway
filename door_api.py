# -*- coding: utf-8 -*-
"""门锁 —— HTTP 接口层

开锁必须"刚刷过脸"：/api/face/verify 带 purpose=door 成功后会写
session['door_verified_at']，这里检查时间窗口并用完即作废，
防止绕过页面直接调 /api/door/unlock。

规则联动、一键全开/全关、ThingsBoard 远程不经过这里（用户明确允许）。
"""
import copy
import threading
import time

from flask import Blueprint, jsonify, request, session

import auth
from web_common import gateway

bp = Blueprint('door_api', __name__)

# 人脸联动开锁：同一时间只跑一轮（开→延时→关），防止连点/连刷重复触发
_cycle_guard = threading.Lock()
_cycle_busy = False


def start_face_unlock(gh, name=''):
    """人脸验证成功后调用：异步开锁 → 等 door.face_unlock_seconds → 自动上锁

    - 不阻塞人脸接口（丢给后台线程）
    - 失败只写日志（auth_log + action_log 由 set_do 记录），绝不影响验证结果
    - 一次验证只跑一轮；上一轮还没结束就跳过这一轮
    返回 {'queued': bool, 'delay': 秒, 'reason': ...}，仅作前端提示用。
    """
    global _cycle_busy
    conf = (gh.cfg or {}).get('door') or {}
    if gh.door_channel() is None or not conf.get('enabled'):
        return {'queued': False, 'reason': 'no_door'}
    if not conf.get('face_auto_unlock', True):
        return {'queued': False, 'reason': 'disabled'}
    delay = float(conf.get('face_unlock_seconds', 1.5))
    with _cycle_guard:
        if _cycle_busy:
            auth.log('门锁', '跳过', '上一轮人脸联动开锁还没结束', user=name)
            return {'queued': False, 'reason': 'busy'}
        _cycle_busy = True
    t = threading.Thread(target=_face_cycle, args=(gh, delay, name),
                         daemon=True, name='face-door')
    t.start()
    return {'queued': True, 'delay': delay}


def _face_cycle(gh, delay, name):
    global _cycle_busy
    src = '人脸联动%s' % (('（%s）' % name) if name else '')
    try:
        gh.open_door(source=src)
        time.sleep(max(0.5, float(delay)))
        gh.lock_door()
    except Exception as e:                                   # noqa: BLE001
        auth.log('门锁', '联动失败', '%s：%s' % (src, e), user=name)
    finally:
        with _cycle_guard:
            _cycle_busy = False


def _view(gh):
    """门锁状态（enabled/on/remain/invert…），前端和接口共用"""
    st = dict((gh.state or {}).get('door') or {})
    st['ok'] = True
    return st


@bp.get('/api/door/status')
def api_door_status():
    gh = gateway()
    if gh.door_channel() is None:
        return jsonify({'ok': True, 'enabled': False})
    return jsonify(_view(gh))


@bp.post('/api/door/unlock')
def api_door_unlock():
    """开锁（pulse_seconds 秒后自动上锁），要求 30 秒内刚做过人脸验证"""
    gh = gateway()
    if gh.door_channel() is None:
        return jsonify({'ok': False, 'error': '配置里没有启用门锁'}), 400
    conf = gh.cfg.get('door') or {}
    window = float(conf.get('verify_window') or 30)
    try:
        ts = float(session.get('door_verified_at') or 0)
    except (TypeError, ValueError):
        ts = 0.0
    if not ts or time.time() - ts > window:
        return jsonify({'ok': False, 'error': '开锁前需要人脸验证',
                        'need_face': True, 'door': True}), 403
    session.pop('door_verified_at', None)       # 一次性凭证，下次得重新刷脸
    try:
        r = gh.open_door(source='人脸验证')
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    out = {'ok': True, 'door': _view(gh)}
    out.update(r)
    return jsonify(out)


@bp.post('/api/door/lock')
def api_door_lock():
    """立即上锁（关门不需要刷脸）"""
    gh = gateway()
    if gh.door_channel() is None:
        return jsonify({'ok': False, 'error': '配置里没有启用门锁'}), 400
    try:
        gh.lock_door()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    return jsonify({'ok': True, 'door': _view(gh)})


@bp.post('/api/door/invert')
def api_door_invert():
    """电平反相：{"invert": true/false}，写回 config.yaml 并热生效"""
    data = request.get_json(silent=True) or {}
    if 'invert' not in data:
        return jsonify({'ok': False, 'error': '缺少 invert 参数'}), 400
    gh = gateway()
    conf = gh.cfg.get('door') or {}
    if not conf.get('enabled'):
        return jsonify({'ok': False, 'error': '配置里没有启用门锁'}), 400
    cfg = copy.deepcopy(gh.cfg)
    cfg.setdefault('door', {})['invert'] = bool(data.get('invert'))
    try:
        gh.apply_config(cfg)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    return jsonify({'ok': True, 'door': _view(gh)})
