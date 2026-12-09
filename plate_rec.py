# -*- coding: utf-8 -*-
"""车牌识别 + 简易停车场

    python plate_rec.py --image car_plate\\car.png     # 识别单张图片
    python plate_rec.py --camera                       # 抓拍识别一次（不记账）
    python plate_rec.py --status                       # 打印车位与在场车辆

分工：
    recognize(img)            单帧识别（纯函数，不碰数据库）
    recognize_camera(index)   连抓多帧投票，取最稳的一个
    handle(plate, conf)       自动判定进场/出场，写 parking_log.csv、改 plate_db.json
    status() / history(n)     给网页用的只读快照

数据文件（都在本目录）：
    plate_db.json     {"total_slots":10,"vehicles":{...},"in_park":{...}}
    parking_log.csv   时间,车牌,动作,车主,停留时长,置信度,备注

两个已知的库坑，这里都绕过了：
  1) hyperlpr3 用 os.environ['HOMEPATH'] 拼模型目录，Windows 下 HOMEPATH 不含盘符，
     会落到 "\\Users\\xxx\\.hyperlpr3"（还不可写）。这里改成项目内 models/ 目录。
  2) 它自带的模型下载在 Windows 上会因 zipfile 句柄没关闭而 os.remove 失败，
     所以模型由本模块自己下载解压（见 _ensure_models）。
"""
import argparse
import base64
import csv
import importlib.util
import json
import os
import threading
import time
import zipfile
from datetime import datetime

import cv2
import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
MODELS_HOME = os.path.join(BASE, 'models')          # hyperlpr3 的 HOMEPATH 指到这里
DB_PATH = os.path.join(BASE, 'plate_db.json')
LOG_PATH = os.path.join(BASE, 'parking_log.csv')
LOG_HEADER = ['时间', '车牌', '动作', '车主', '停留时长', '置信度', '备注']

DEFAULT_SLOTS = 10
MIN_CONF = 0.70          # 低于这个置信度不算识别成功
DETECT_TRIES = 6         # 抓拍时连取几帧投票
ENTER_COOLDOWN = 10      # 同一车牌多少秒内重复识别不重复记账

MODEL_VER = '20230229'
MODEL_URL = 'http://hyperlpr.tunm.top/raw/%s.zip' % MODEL_VER
ONNX_FILES = ['y5fu_320x_sim.onnx', 'rpv3_mdict_160_r3.onnx',
              'litemodel_cls_96x_r1.onnx']

ACTION_IN = '进场'
ACTION_OUT = '出场'
ACTION_FULL = '拒绝(车位已满)'


class PlateError(RuntimeError):
    """车牌识别/停车场业务的统一异常"""


_lock = threading.RLock()      # Flask 是多线程的，改文件要串行
_catcher = None                # 模型句柄（懒加载）
_last = {}                     # 车牌 -> 上次记账时间戳（冷却用）


# ==========================================================
#  模型加载
# ==========================================================
def _onnx_dir():
    return os.path.join(MODELS_HOME, '.hyperlpr3', MODEL_VER, 'onnx')


def available():
    """不动模型，只回答"能不能用"：给 /api/plate/status 用"""
    for m in ('cv2', 'numpy', 'onnxruntime', 'hyperlpr3', 'requests'):
        if importlib.util.find_spec(m) is None:
            return False, '缺少依赖 %s，请先 pip install' % m
    missing = [f for f in ONNX_FILES
               if not os.path.exists(os.path.join(_onnx_dir(), f))]
    if missing:
        return False, '模型未就绪（首次识别会自动下载约 12MB）'
    return True, ''


def _ensure_models():
    d = _onnx_dir()
    if all(os.path.exists(os.path.join(d, f)) for f in ONNX_FILES):
        return
    os.makedirs(d, exist_ok=True)
    zp = os.path.join(MODELS_HOME, MODEL_VER + '.zip')
    try:
        import requests
        with requests.get(MODEL_URL, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(zp, 'wb') as f:
                for chunk in r.iter_content(65536):
                    f.write(chunk)
        with zipfile.ZipFile(zp) as z:            # 用完即关，避免 Windows 文件占用
            z.extractall(os.path.join(MODELS_HOME, '.hyperlpr3'))
    except Exception as e:
        raise PlateError('车牌模型下载失败（首次需要联网）：%s' % e)
    finally:
        if os.path.exists(zp):
            try:
                os.remove(zp)
            except OSError:
                pass
    if not all(os.path.exists(os.path.join(d, f)) for f in ONNX_FILES):
        raise PlateError('车牌模型不完整，请删掉 models/.hyperlpr3 后重试')


def _ensure_catcher():
    global _catcher
    if _catcher is not None:
        return _catcher
    _ensure_models()
    # hyperlpr3 在 import 时就会读 HOMEPATH 拼模型目录，必须先设再导入
    os.environ['HOMEPATH'] = MODELS_HOME
    try:
        import hyperlpr3 as lpr3
    except Exception as e:
        raise PlateError('hyperlpr3 加载失败：%s' % e)
    try:
        _catcher = lpr3.LicensePlateCatcher(detect_level=lpr3.DETECT_LEVEL_LOW)
    except Exception as e:
        raise PlateError('车牌模型初始化失败：%s' % e)
    return _catcher


# ==========================================================
#  识别
# ==========================================================
def normalize(code):
    """全角转半角、去掉空格/分隔点、字母转大写"""
    s = str(code or '')
    out = []
    for ch in s:
        o = ord(ch)
        if o == 0x3000:
            ch = ' '
        elif 0xFF01 <= o <= 0xFF5E:
            ch = chr(o - 0xFEE0)
        out.append(ch)
    s = ''.join(out).replace('·', '').replace('.', '').replace('-', '')
    s = ''.join(s.split()).upper()
    return s


def _parse(res):
    """hyperlpr3 0.1.3 实际返回 [号码, 置信度, 类型, [x1,y1,x2,y2]]；
    也兼容 notebook 里写的 [框, 号码, 置信度, 类型] 顺序。"""
    try:
        if isinstance(res[0], str):
            code, conf, typ, box = res[0], float(res[1]), int(res[2]), res[3]
        else:
            box, code, conf, typ = res[0], res[1], float(res[2]), int(res[3])
        box = [int(v) for v in box[:4]]
        return {'code': normalize(code), 'conf': round(conf, 4),
                'type': typ, 'box': box}
    except Exception:
        return None


def _annotate(img, plate):
    """在图上画框和号码（中文字号用系统雅黑，cv2.putText 画不了中文）"""
    out = img.copy()
    if plate:
        x1, y1, x2, y2 = plate['box']
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), 3)
        try:
            from PIL import Image, ImageDraw, ImageFont
            pil = Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))
            font = ImageFont.truetype('C:/Windows/Fonts/msyh.ttc', 30)
            ImageDraw.Draw(pil).text((x1, max(0, y1 - 40)),
                                     '%s %.2f' % (plate['code'], plate['conf']),
                                     font=font, fill=(0, 255, 0))
            out = cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)
        except Exception:
            pass
    ok, buf = cv2.imencode('.jpg', out, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return base64.b64encode(buf.tobytes()).decode('ascii') if ok else ''


def recognize(img_bgr):
    """单帧识别。返回 {ok, plates, best, image}，识别不到时 plates 为空"""
    if img_bgr is None or getattr(img_bgr, 'size', 0) == 0:
        raise PlateError('没有可识别的图像')
    catcher = _ensure_catcher()
    try:
        raw = catcher(img_bgr) or []
    except Exception as e:
        raise PlateError('车牌识别失败：%s' % e)
    plates = [p for p in (_parse(r) for r in raw) if p and p['code']]
    plates = [p for p in plates if p['conf'] >= MIN_CONF]
    plates.sort(key=lambda x: x['conf'], reverse=True)
    best = plates[0] if plates else None
    return {'ok': True, 'plates': plates, 'best': best,
            'image': _annotate(img_bgr, best)}


def _read_frames(index, n, warmup=5):
    """一次打开摄像头连取 n 帧（比反复开合快得多）"""
    cap = cv2.VideoCapture(int(index), cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap.release()
        cap = cv2.VideoCapture(int(index))
    if not cap.isOpened():
        cap.release()
        raise PlateError('打不开摄像头 %s（可能被其他程序占用）' % index)
    frames = []
    try:
        for _ in range(warmup):
            cap.read()
        for _ in range(n):
            ok, f = cap.read()
            if ok and f is not None and getattr(f, 'size', 0):
                frames.append(f)
            time.sleep(0.12)
    finally:
        cap.release()
    if not frames:
        raise PlateError('摄像头没有画面')
    return frames


def recognize_camera(index=0, tries=DETECT_TRIES):
    """连抓多帧，按「出现次数 × 最高置信度」投票，避免单帧误识别"""
    tally = {}
    last_img = ''
    for f in _read_frames(index, tries):
        r = recognize(f)
        last_img = r['image'] or last_img
        for p in r['plates']:
            t = tally.get(p['code'])
            if not t:
                tally[p['code']] = {'count': 1, 'conf': p['conf'],
                                    'item': p, 'image': r['image']}
            else:
                t['count'] += 1
                if p['conf'] > t['conf']:
                    t['conf'], t['item'], t['image'] = p['conf'], p, r['image']
    if not tally:
        return {'ok': False, 'plates': [], 'best': None,
                'image': last_img,
                'error': '没有识别到车牌：把车牌对准镜头、离近一点、别反光'}
    code = max(tally, key=lambda c: tally[c]['count'] * tally[c]['conf'])
    t = tally[code]
    return {'ok': True, 'plates': list(tally.values()), 'best': t['item'],
            'image': t['image'] or last_img, 'frames': tries,
            'votes': t['count']}


# ==========================================================
#  停车场数据（白名单 / 车位 / 在场）
# ==========================================================
def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def load_db():
    db = {'total_slots': DEFAULT_SLOTS, 'vehicles': {}, 'in_park': {}}
    if not os.path.exists(DB_PATH):
        return db
    try:
        with open(DB_PATH, encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return db
    if isinstance(raw, dict):
        db['total_slots'] = int(raw.get('total_slots') or DEFAULT_SLOTS)
        if isinstance(raw.get('vehicles'), dict):
            db['vehicles'] = raw['vehicles']
        if isinstance(raw.get('in_park'), dict):
            db['in_park'] = raw['in_park']
    return db


def save_db(db):
    tmp = DB_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(db, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DB_PATH)          # 原子替换，断电也不会留半个文件


def _log_row(row):
    exists = os.path.exists(LOG_PATH)
    # 新建时带 BOM（Excel 打开不乱码），追加时不带，免得文件中间插 BOM
    with open(LOG_PATH, 'a', encoding='utf-8' if exists else 'utf-8-sig',
              newline='') as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(LOG_HEADER)
        w.writerow(row)


def _read_rows():
    if not os.path.exists(LOG_PATH):
        return []
    try:
        with open(LOG_PATH, encoding='utf-8-sig') as f:
            text = f.read()
    except UnicodeDecodeError:
        with open(LOG_PATH, encoding='utf-8', errors='replace') as f:
            text = f.read()
    rows = list(csv.reader(text.splitlines()))
    return rows[1:] if rows else []


def history(n=50):
    rows = _read_rows()[-int(n):]
    out = []
    for r in reversed(rows):
        r = r + [''] * (len(LOG_HEADER) - len(r))
        out.append({'time': r[0], 'plate': r[1], 'action': r[2], 'owner': r[3],
                    'stay': r[4], 'conf': r[5], 'note': r[6]})
    return out


def vehicles():
    db = load_db()
    out = []
    for plate, v in db['vehicles'].items():
        out.append({'plate': plate, 'owner': v.get('owner', ''),
                    'note': v.get('note', ''), 'created': v.get('created', '')})
    out.sort(key=lambda x: x['created'])
    return out


def add_vehicle(plate, owner='', note=''):
    plate = normalize(plate)
    if not 5 <= len(plate) <= 9:
        raise PlateError('车牌号格式不对：%r' % plate)
    with _lock:
        db = load_db()
        db['vehicles'][plate] = {'owner': str(owner or '').strip(),
                                 'note': str(note or '').strip(),
                                 'created': _now()}
        save_db(db)
    return {'plate': plate}


def remove_vehicle(plate):
    plate = normalize(plate)
    with _lock:
        db = load_db()
        if plate not in db['vehicles']:
            raise PlateError('白名单里没有 %s' % plate)
        db['vehicles'].pop(plate)
        save_db(db)
    return {'plate': plate}


def set_slots(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise PlateError('车位数必须是整数')
    if not 1 <= n <= 200:
        raise PlateError('车位数要在 1~200 之间')
    with _lock:
        db = load_db()
        db['total_slots'] = n
        save_db(db)
    return {'total_slots': n}


def _stay_text(minutes):
    minutes = int(max(0, minutes))
    return '%dh %dm' % (minutes // 60, minutes % 60) if minutes >= 60 \
        else '%dm' % minutes


def status():
    """网页轮询用：车位/在场/白名单/最近日志，一次给全"""
    db = load_db()
    total = db['total_slots']
    today = datetime.now().strftime('%Y-%m-%d')
    rows = _read_rows()
    today_in = sum(1 for r in rows if len(r) > 2 and r[0].startswith(today)
                   and r[2] == ACTION_IN)
    today_out = sum(1 for r in rows if len(r) > 2 and r[0].startswith(today)
                    and r[2] == ACTION_OUT)
    park = []
    for plate, info in db['in_park'].items():
        t = info.get('in_time', '')
        mins = 0
        try:
            mins = (datetime.now()
                    - datetime.strptime(t, '%Y-%m-%d %H:%M:%S')).total_seconds() / 60
        except ValueError:
            pass
        v = db['vehicles'].get(plate) or {}
        park.append({'plate': plate, 'owner': v.get('owner', ''),
                     'in_time': t, 'minutes': int(mins),
                     'stay': _stay_text(mins),
                     'registered': bool(v)})
    park.sort(key=lambda x: x['in_time'])
    ok, why = available()
    return {'total_slots': total, 'in_park': park, 'free': max(0, total - len(park)),
            'used': len(park), 'today_in': today_in, 'today_out': today_out,
            'vehicles': vehicles(), 'log': history(30),
            'available': ok, 'available_error': why}


# ==========================================================
#  进出场判定
# ==========================================================
def handle(plate, conf=0.0):
    """单摄像头自动判定：不在场 → 进场；在场 → 出场。

    返回 {ok, action, plate, owner, registered, stay, minutes, free, ...}
    车位满时返回 ok=False（不放行，但会留一条拒绝日志）。
    """
    plate = normalize(plate)
    if not plate:
        raise PlateError('车牌号为空')
    now = time.time()
    with _lock:
        db = load_db()
        total = db['total_slots']
        park = db['in_park']
        v = db['vehicles'].get(plate) or {}
        registered = bool(v)
        owner = v.get('owner', '')
        note = '' if registered else '未登记'
        conf_s = '%.2f' % float(conf or 0)

        if now - _last.get(plate, 0) < ENTER_COOLDOWN:
            return {'ok': True, 'action': '重复', 'plate': plate, 'owner': owner,
                    'registered': registered, 'free': max(0, total - len(park)),
                    'used': len(park), 'total_slots': total,
                    'message': '%d 秒内已识别过，未重复记账' % ENTER_COOLDOWN}

        if plate in park:
            in_time = park[plate].get('in_time', '')
            minutes = 0
            try:
                minutes = int((datetime.now()
                               - datetime.strptime(in_time, '%Y-%m-%d %H:%M:%S')
                               ).total_seconds() / 60)
            except ValueError:
                pass
            stay = _stay_text(minutes)
            park.pop(plate)
            _log_row([_now(), plate, ACTION_OUT, owner, stay, conf_s, note])
            save_db(db)
            _last[plate] = now
            return {'ok': True, 'action': ACTION_OUT, 'plate': plate,
                    'owner': owner, 'registered': registered,
                    'in_time': in_time, 'minutes': minutes, 'stay': stay,
                    'free': max(0, total - len(park)), 'used': len(park),
                    'total_slots': total,
                    'message': '%s 已出场，停车 %s' % (plate, stay)}

        if len(park) >= total:
            _log_row([_now(), plate, ACTION_FULL, owner, '', conf_s, note])
            _last[plate] = now
            return {'ok': False, 'action': '拒绝', 'plate': plate, 'owner': owner,
                    'registered': registered, 'free': 0, 'used': len(park),
                    'total_slots': total,
                    'error': '车位已满（%d/%d），未放行' % (len(park), total)}

        park[plate] = {'in_time': _now(), 'conf': round(float(conf or 0), 4),
                       'registered': registered}
        _log_row([_now(), plate, ACTION_IN, owner, '', conf_s, note])
        save_db(db)
        _last[plate] = now
        return {'ok': True, 'action': ACTION_IN, 'plate': plate, 'owner': owner,
                'registered': registered, 'free': max(0, total - len(park)),
                'used': len(park), 'total_slots': total,
                'message': '%s 已进场%s' % (plate, '' if registered else '（未登记车辆）')}


# ==========================================================
#  命令行自测
# ==========================================================
def _selftest_image(path):
    img = cv2.imread(path)
    if img is None:
        print('读不到图片: %s' % path)
        return 2
    print('图片: %s  %dx%d' % (path, img.shape[1], img.shape[0]))
    r = recognize(img)
    if not r['plates']:
        print('没识别到车牌（置信度阈值 %.2f）' % MIN_CONF)
        return 1
    for p in r['plates']:
        print('  车牌 %s  置信度 %.4f  类型 %d  框 %s'
              % (p['code'], p['conf'], p['type'], p['box']))
    return 0


def _main():
    ap = argparse.ArgumentParser(description='车牌识别 / 停车场自测')
    ap.add_argument('--image', help='识别指定图片')
    ap.add_argument('--camera', action='store_true', help='抓拍识别一次（不记账）')
    ap.add_argument('--status', action='store_true', help='打印车位与在场车辆')
    ap.add_argument('--index', type=int, default=0, help='摄像头序号，默认 0')
    a = ap.parse_args()

    if a.status:
        ok, why = available()
        print('模型可用: %s %s' % (ok, why))
        s = status()
        print('车位: 在场 %d / 总 %d，剩余 %d；今日进场 %d，出场 %d'
              % (s['used'], s['total_slots'], s['free'],
                 s['today_in'], s['today_out']))
        for p in s['in_park']:
            print('  %s  %s  进场 %s  已停 %s' % (
                p['plate'], p['owner'] or '-', p['in_time'], p['stay']))
        return 0
    if a.image:
        return _selftest_image(a.image)
    if a.camera:
        r = recognize_camera(a.index)
        if not r['ok']:
            print(r.get('error'))
            return 1
        b = r['best']
        print('车牌 %s  置信度 %.4f  投票 %d/%d 帧'
              % (b['code'], b['conf'], r.get('votes', 0), r.get('frames', 0)))
        return 0
    ap.print_help()
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
