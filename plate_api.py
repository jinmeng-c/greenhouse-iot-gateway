# -*- coding: utf-8 -*-
"""车牌识别 / 停车场 —— HTTP 接口层

识别会写停车日志、改在场状态，所以按"写操作"要求先通过人脸验证
（app.py 的 before_request 统一拦，这里不用重复判断）。
"""
import functools

from flask import Blueprint, jsonify, request

import auth
import media_hub
from web_common import b64_to_img

# 车牌识别依赖 opencv + numpy + hyperlpr3（首次运行会下载模型）。
# 装不上时不让网关起不来：蓝图整体降级，相关接口统一 503。
try:
    import cv2
    import numpy as np
    import plate_rec
    PLATE_OK = True
    PLATE_ERR = ''
except Exception as _e:                                     # noqa: BLE001
    cv2 = None
    np = None
    plate_rec = None
    PLATE_OK = False
    PLATE_ERR = str(_e)

bp = Blueprint('plate_api', __name__)


@bp.before_request
def _need_plate():
    """车牌接口统一守卫：模块不可用时返回 503。"""
    if not PLATE_OK:
        return jsonify({'ok': False, 'available': False,
                        'error': '车牌模块未安装：%s' % PLATE_ERR}), 503
    return None


# ---------------------------------------------------------------- 车牌识别 / 停车场
def _plate_finish(r):
    """识别结果 -> 自动判定进出场 -> 连同最新状态一起返回"""
    if not r.get('ok'):
        return jsonify({'ok': False, 'plates': [],
                        'image': r.get('image', ''),
                        'error': r.get('error') or '没有识别到车牌'})
    best = r['best']
    try:
        rec = plate_rec.handle(best['code'], best['conf'])
    except plate_rec.PlateError as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    out = {'ok': bool(rec.get('ok')), 'best': best, 'plates': r.get('plates', []),
           'image': r.get('image', ''), 'votes': r.get('votes'),
           'frames': r.get('frames'), 'record': rec,
           'status': plate_rec.status()}
    if not rec.get('ok'):
        out['error'] = rec.get('error')
    return jsonify(out)


@bp.get('/api/plate/status')
def api_plate_status():
    """车位 / 在场车辆 / 白名单 / 最近日志（每 5 秒轮询）"""
    try:
        s = plate_rec.status()
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
    s['ok'] = True
    return jsonify(s)


@bp.post('/api/plate/recognize')
def api_plate_recognize():
    """摄像头抓拍识别（多帧投票）+ 自动进出场记账"""
    conf = auth.load()
    # 人脸/车牌优先：识别前先停掉视频监控，让出摄像头
    media_hub.hub().stop_if_running(reason='plate_recognize')
    try:
        r = plate_rec.recognize_camera(int(conf.get('camera_index') or 0))
    except plate_rec.PlateError as e:
        return jsonify({'ok': False, 'plates': [], 'error': str(e)}), 503
    return _plate_finish(r)


@bp.post('/api/plate/upload')
def api_plate_upload():
    """上传图片识别（multipart 的 file 字段，或 JSON 里的 dataURL）"""
    img = None
    f = request.files.get('file') or request.files.get('image')
    if f is not None:
        try:
            buf = np.frombuffer(f.read(), dtype=np.uint8)
            img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        except Exception:
            img = None
    else:
        data = request.get_json(silent=True) or {}
        img = b64_to_img(data.get('image'))
    if img is None:
        return jsonify({'ok': False, 'error': '没有收到有效图片'}), 400
    try:
        r = plate_rec.recognize(img)
    except plate_rec.PlateError as e:
        return jsonify({'ok': False, 'plates': [], 'error': str(e)}), 503
    if not r.get('plates'):
        return jsonify({'ok': False, 'plates': [], 'image': r.get('image', ''),
                        'error': '图片里没识别到车牌'})
    return _plate_finish({'ok': True, 'best': r['best'], 'plates': r['plates'],
                          'image': r.get('image', ''), 'votes': 1, 'frames': 1})


@bp.get('/api/plate/log')
def api_plate_log():
    n = request.args.get('n', 50, type=int) or 50
    return jsonify({'ok': True, 'log': plate_rec.history(max(1, min(n, 500)))})


@bp.post('/api/plate/vehicle')
def api_plate_vehicle_add():
    d = request.get_json(silent=True) or {}
    try:
        r = plate_rec.add_vehicle(d.get('plate'), d.get('owner'), d.get('note'))
    except plate_rec.PlateError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    return jsonify({'ok': True, 'result': r, 'status': plate_rec.status()})


@bp.post('/api/plate/vehicle/remove')
def api_plate_vehicle_remove():
    d = request.get_json(silent=True) or {}
    try:
        r = plate_rec.remove_vehicle(d.get('plate'))
    except plate_rec.PlateError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    return jsonify({'ok': True, 'result': r, 'status': plate_rec.status()})


@bp.post('/api/plate/slots')
def api_plate_slots():
    d = request.get_json(silent=True) or {}
    try:
        r = plate_rec.set_slots(d.get('total_slots'))
    except plate_rec.PlateError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    return jsonify({'ok': True, 'result': r, 'status': plate_rec.status()})


