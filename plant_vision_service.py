# -*- coding: utf-8 -*-
"""火龙果生长阶段识别 —— 常驻小服务（独立 venv 运行）

为什么单独起服务：
- 本工程网关跑在 D:\\Aanconda\\envs\\OpenCV，没有 ultralytics / torch；
  硬装会牵动 numpy/opencv 版本，影响采集和 MQTT，所以模型放在这个进程里。
- 模型只在进程启动时加载一次，之后所有请求共用；推理用锁串行。
- 只监听 127.0.0.1，由网关 8000 的 /api/plant/predict 代理，App 不直连。

启动（由网关自动拉起，也可手工运行）：
    <pitaya-vision 的 venv>\\python.exe plant_vision_service.py

环境变量：
    PLANT_MODEL        模型路径（默认 D:\\...\\best.pt）
    PLANT_VISION_HOST  默认 127.0.0.1
    PLANT_VISION_PORT  默认 8765
"""
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL = (r'D:\Docker\YOLOv11目标识别\runs\detect'
                 r'\pitaya_yolo11n\weights\best.pt')

# Ultralytics 默认往 %APPDATA% 写 settings.json，某些机器不可写会直接抛异常；
# 统一指到工程 logs 下，避免影响启动。
os.environ.setdefault('YOLO_CONFIG_DIR', os.path.join(BASE, 'logs', 'yolo'))
os.environ.setdefault('YOLO_VERBOSE', 'False')
os.makedirs(os.environ['YOLO_CONFIG_DIR'], exist_ok=True)

import cv2                      # noqa: E402
import numpy as np              # noqa: E402
import torch                    # noqa: E402
from ultralytics import YOLO    # noqa: E402

MODEL_PATH = os.environ.get('PLANT_MODEL') or DEFAULT_MODEL
HOST = os.environ.get('PLANT_VISION_HOST') or '127.0.0.1'
PORT = int(os.environ.get('PLANT_VISION_PORT') or 8765)
MIN_BOX_CONF = 0.05             # 检测框下限；最终是否可信由网关按 0.5 判断
MAX_BODY = 8 * 1024 * 1024      # 请求体上限（网关侧限制解码后 5 MB）

DEVICE = 0 if torch.cuda.is_available() else 'cpu'

_t0 = time.time()
print('[plant-vision] loading model: %s' % MODEL_PATH, flush=True)
_model = YOLO(MODEL_PATH)
_names = {int(k): str(v) for k, v in (_model.names or {}).items()}
_lock = threading.Lock()

# 预热一次，避免第一张图把 CUDA 初始化算进 10 秒超时
try:
    _model.predict(np.zeros((640, 640, 3), dtype=np.uint8), imgsz=640,
                   verbose=False, device=DEVICE)
except Exception as e:                       # 预热失败不影响后续请求
    print('[plant-vision] warmup failed: %s' % e, flush=True)

print('[plant-vision] ready device=%s names=%s load=%.2fs'
      % (DEVICE, _names, time.time() - _t0), flush=True)


def _decode(text):
    """data URL / 纯 base64 -> BGR ndarray"""
    s = str(text or '').strip()
    if s.lower().startswith('data:') and ',' in s:
        s = s.split(',', 1)[1]
    raw = base64.b64decode(s, validate=False)
    if not raw:
        raise ValueError('图片为空')
    if len(raw) > MAX_BODY:
        raise ValueError('图片过大')
    img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError('图片解码失败')
    return img


def predict(img_bgr):
    """取置信度最高的检测框作为阶段判定

    返回 {ok, stage, confidence, boxes}
    """
    with _lock:
        r = _model.predict(img_bgr, imgsz=640, conf=MIN_BOX_CONF,
                           verbose=False, device=DEVICE)[0]
    best_cls, best_conf = None, 0.0
    boxes = len(r.boxes) if r.boxes is not None else 0
    if boxes:
        for b in r.boxes:
            c = float(b.conf.item())
            if c > best_conf:
                best_conf = c
                best_cls = int(b.cls.item())
    return {
        'ok': True,
        'stage': _names.get(best_cls, '') if best_cls is not None else '',
        'confidence': round(best_conf, 4),
        'boxes': boxes,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = 'PlantVision/1.0'

    def log_message(self, fmt, *args):       # 不刷屏
        pass

    def _json(self, obj, code=200):
        payload = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path.split('?')[0] == '/health':
            self._json({'ok': True, 'model_loaded': True, 'device': str(DEVICE),
                        'names': _names, 'model': MODEL_PATH,
                        'uptime': round(time.time() - _t0, 1)})
        else:
            self._json({'ok': False, 'error': 'not found'}, 404)

    def do_POST(self):
        if self.path.split('?')[0] != '/predict':
            self._json({'ok': False, 'error': 'not found'}, 404)
            return
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            self._json({'ok': False, 'error': '请求体为空或过大'})
            return
        try:
            data = json.loads(self.rfile.read(n).decode('utf-8'))
            img = _decode(data.get('image'))
            t = time.time()
            r = predict(img)
            r['elapsed_ms'] = int((time.time() - t) * 1000)
            self._json(r)
        except Exception as e:
            self._json({'ok': False, 'error': str(e)})


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print('[plant-vision] listening http://%s:%d' % (HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == '__main__':
    main()
