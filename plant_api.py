# -*- coding: utf-8 -*-
"""植物生长阶段识别 / 补光下发 —— HTTP 接口层

对外只有两个路由（App 只连 8000）：
    POST /api/plant/predict   {"image": "data:image/jpeg;base64,..."}
    POST /api/plant/apply     {"stage": "fruiting"}

识别模型不跑在本进程：本进程是 OpenCV 环境（cv2/numpy 版本不能动），
ultralytics + torch 放在 pitaya-vision 的独立 venv 里，以常驻小服务
（plant_vision_service.py，127.0.0.1:8765）方式运行，这里只做代理。
模型在服务启动时加载一次，失败/超时统一降级为
{"ok": false, "error": "识别服务不可用"}，不影响网关其他功能。
"""
import base64
import binascii
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

from flask import Blueprint, Response, request, send_file

from web_common import gateway

BASE = os.path.dirname(os.path.abspath(__file__))
bp = Blueprint('plant_api', __name__)

MAX_IMAGE_BYTES = 5 * 1024 * 1024     # 单张上限 5 MB（解码后）
CHANNELS = ('red1', 'red2', 'blue1', 'blue2', 'white')
SAMPLE_EXTS = ('.jpg', '.jpeg', '.png')
SAMPLE_MIME = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}
DEFAULT_SAMPLE_DIR = (r'D:\Docker\YOLOv11目标识别'
                      r'\火龙果生长各阶段图片\images_original')

_LOCK = threading.Lock()
_PROC = None
_LAST_TRY = 0.0
_SPAWN_COOLDOWN = 15.0


# ---------------------------------------------------------------- 配置/服务
def _j(payload, code=200):
    """固定按契约顺序输出（red1/red2/blue1/blue2/white），并禁止缓存"""
    resp = Response(json.dumps(payload, ensure_ascii=False, sort_keys=False),
                    status=code, mimetype='application/json')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _pcfg():
    return gateway().cfg.get('plant') or {}


def _base_url(p):
    return 'http://%s:%d' % (p.get('host') or '127.0.0.1', int(p.get('port') or 8765))


def _health(p, timeout=1.2):
    try:
        with urllib.request.urlopen(_base_url(p) + '/health', timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception:
        return None


def _spawn(p):
    """按需拉起识别服务（独立 venv），返回 Popen 或 None"""
    global _PROC, _LAST_TRY
    py = str(p.get('python') or '')
    script = os.path.join(BASE, 'plant_vision_service.py')
    if not py or not os.path.isfile(py) or not os.path.isfile(script):
        return None
    env = dict(os.environ)
    env['PLANT_MODEL'] = str(p.get('model') or '')
    env['PLANT_VISION_HOST'] = '127.0.0.1'
    env['PLANT_VISION_PORT'] = str(int(p.get('port') or 8765))
    env['YOLO_CONFIG_DIR'] = os.path.join(BASE, 'logs', 'yolo')
    env['YOLO_VERBOSE'] = 'False'
    os.makedirs(env['YOLO_CONFIG_DIR'], exist_ok=True)
    os.makedirs(os.path.join(BASE, 'logs'), exist_ok=True)
    log = open(os.path.join(BASE, 'logs', 'plant_vision.log'), 'ab')
    try:
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        _PROC = subprocess.Popen([py, script], cwd=BASE, env=env,
                                 stdout=log, stderr=log, creationflags=flags)
    except Exception:
        _PROC = None
    finally:
        log.close()
    _LAST_TRY = time.time()
    return _PROC


def _ensure_service(p, deadline):
    """服务可用返回 True；必要时拉起一次并在 deadline 前轮询健康检查"""
    if _health(p):
        return True
    if not p.get('enabled', True):
        return False
    with _LOCK:
        if _health(p):
            return True
        proc = _PROC
        alive = proc is not None and proc.poll() is None
        if not alive and time.time() - _LAST_TRY > _SPAWN_COOLDOWN:
            _spawn(p)
    while time.time() < deadline:
        if _health(p, timeout=1.0):
            return True
        proc = _PROC
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.25)
    return False


def _call(p, payload, timeout):
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(_base_url(p) + '/predict', data=data,
                                 method='POST')
    req.add_header('Content-Type', 'application/json')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def autostart(plant_cfg):
    """网关启动时后台预热识别服务，不阻塞 Flask/串口/MQTT"""
    p = plant_cfg or {}
    if not p.get('enabled', True):
        return

    def _run():
        ok = _ensure_service(p, time.time() + 180)
        print('[plant] vision service %s' % ('ready' if ok else 'unavailable'),
              flush=True)

    threading.Thread(target=_run, name='plant-vision-boot', daemon=True).start()


def _payload_image(text):
    """data URL / 纯 base64 -> (raw_bytes, None) 或 (None, 错误说明)"""
    s = ''.join(str(text or '').split())
    if s.lower().startswith('data:'):
        if ',' not in s:
            return None, '图片格式错误'
        s = s.split(',', 1)[1]
    if not s:
        return None, '缺少 image'
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        return None, '图片格式错误'
    if not raw:
        return None, '图片格式错误'
    if len(raw) > MAX_IMAGE_BYTES:
        return None, '图片超过 5 MB 上限'
    return raw, None


def _sample_dir(p):
    return os.path.abspath(str(p.get('sample_dir') or DEFAULT_SAMPLE_DIR))


def _sample_file(p, name):
    """只接受 basename：拒绝 / \\ .. 与目录穿越；返回 (绝对路径, 错误)"""
    text = str(name or '')
    if not text or text != os.path.basename(text):
        return None, '非法文件名'
    if any(t in text for t in ('/', '\\', '..')):
        return None, '非法文件名'
    ext = os.path.splitext(text)[1].lower()
    if ext not in SAMPLE_EXTS:
        return None, '仅支持 jpg/jpeg/png'
    root = _sample_dir(p)
    path = os.path.abspath(os.path.join(root, text))
    try:
        if os.path.commonpath([root, path]) != root:
            return None, '非法文件名'
    except ValueError:
        return None, '非法文件名'
    if not os.path.isfile(path):
        return None, '图片不存在'
    return path, None


def _predict(image):
    """共用推理入口：predict 与 predict_path 都走这里（阈值/超时/降级只一份）"""
    p = _pcfg()
    deadline = time.time() + float(p.get('timeout') or 10)
    if not _ensure_service(p, deadline):
        return {'ok': False, 'error': '识别服务不可用'}
    remain = max(0.5, deadline - time.time())
    try:
        r = _call(p, {'image': image}, remain)
    except Exception:
        return {'ok': False, 'error': '识别服务不可用'}
    if not r.get('ok'):
        return {'ok': False, 'error': '识别服务不可用'}

    stage = str(r.get('stage') or '')
    conf = float(r.get('confidence') or 0.0)
    threshold = float(p.get('threshold') or 0.5)
    stages = p.get('strategies') or {}
    stage_cn = p.get('stage_cn') or {}
    if stage not in stages or conf < threshold:
        return {'ok': False,
                'error': '置信度过低（%.2f），请重拍' % conf,
                'confidence': round(conf, 2)}
    return {'ok': True, 'stage': stage,
            'stage_cn': stage_cn.get(stage, stage),
            'confidence': round(conf, 2),
            'suggestion': dict(stages[stage])}


# ---------------------------------------------------------------- 路由
@bp.post('/api/plant/predict')
def api_plant_predict():
    """上传一张图 → 返回阶段 + 建议补光（pending 身份即可调用）"""
    data = request.get_json(silent=True) or {}
    image = data.get('image')
    if not isinstance(image, str) or not image.strip():
        return _j({'ok': False, 'error': '缺少 image'})
    _raw, err = _payload_image(image)
    if err:
        return _j({'ok': False, 'error': err})
    return _j(_predict(image))


@bp.get('/api/plant/samples')
def api_plant_samples():
    """列出服务器样例图（登录即可，pending 可调）"""
    p = _pcfg()
    root = _sample_dir(p)
    if not os.path.isdir(root):
        return _j({'ok': False, 'error': '样例目录不存在'})
    stage_cn = p.get('stage_cn') or {}
    items = []
    for fn in sorted(os.listdir(root)):
        path = os.path.join(root, fn)
        if not os.path.isfile(path):
            continue
        ext = os.path.splitext(fn)[1].lower()
        if ext not in SAMPLE_EXTS:
            continue
        hint = fn.split('_', 1)[0]
        if hint not in stage_cn:
            hint = ''
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        items.append({'name': fn, 'stage_hint': hint, 'size': size})
    return _j({'ok': True, 'items': items})


@bp.get('/api/plant/sample/<path:name>')
def api_plant_sample(name):
    """取一张样例图；非法名/穿越/不存在统一 404 + ok:false"""
    p = _pcfg()
    path, err = _sample_file(p, name)
    if err:
        return _j({'ok': False, 'error': err}), 404
    ext = os.path.splitext(path)[1].lower()
    resp = send_file(path, mimetype=SAMPLE_MIME.get(ext), conditional=True)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@bp.post('/api/plant/predict_path')
def api_plant_predict_path():
    """用服务器样例图识别，返回结构与 /api/plant/predict 完全一致"""
    p = _pcfg()
    data = request.get_json(silent=True) or {}
    path, err = _sample_file(p, data.get('name'))
    if err:
        return _j({'ok': False, 'error': err}), 404
    try:
        size = os.path.getsize(path)
    except OSError:
        return _j({'ok': False, 'error': '读取图片失败'})
    if size > MAX_IMAGE_BYTES:
        return _j({'ok': False, 'error': '图片超过 5 MB 上限'})
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except OSError:
        return _j({'ok': False, 'error': '读取图片失败'})
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        img = None
    if img is None:
        return _j({'ok': False, 'error': '图片解码失败'})
    ext = os.path.splitext(path)[1].lower()
    image = 'data:%s;base64,%s' % (SAMPLE_MIME.get(ext, 'image/jpeg'),
                                   base64.b64encode(raw).decode('ascii'))
    return _j(_predict(image))


@bp.post('/api/plant/apply')
def api_plant_apply():
    """按配置表下发补光（写操作，全局闸门要求 admin）"""
    p = _pcfg()
    data = request.get_json(silent=True) or {}
    stage = str(data.get('stage') or '').strip()
    stages = p.get('strategies') or {}
    if not stage:
        return _j({'ok': False, 'error': '缺少 stage'})
    if stage not in stages:
        return _j({'ok': False, 'error': '未知阶段：%s' % stage})

    gh = gateway()
    dev = str(p.get('light_device') or 'light_strip')
    row = stages[stage]
    applied = {}
    try:
        # 全程持串口锁：避免 5 次写入之间插入完整采集轮次，导致 apply 拖到 10s+
        with gh.lock:
            for ch, key in enumerate(CHANNELS):
                r = gh.set_register(dev, int(row[key]), ch)
                applied[key] = int(r.get('value', row[key]))
    except Exception as e:
        return _j({'ok': False, 'error': str(e), 'applied': applied})

    # 以控制器记住的寄存器值作为"实际写入值"（灯带不可回读）
    regs = (gh.state.get('reg_values') or {}).get(dev) or {}
    applied = {key: int(regs.get(ch, applied.get(key, row[key])))
               for ch, key in enumerate(CHANNELS)}
    cn = (p.get('stage_cn') or {}).get(stage, stage)
    return _j({'ok': True, 'applied': applied,
                    'message': '已按%s下发补光' % cn})
