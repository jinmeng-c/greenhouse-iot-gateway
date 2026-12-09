# -*- coding: utf-8 -*-
"""人脸识别（门禁验证 / 人脸录入）

MTCNN 负责人脸检测，InceptionResnetV1(vggface2) 提取 512 维特征，
欧氏距离小于阈值判为本人（参考 D:\\OpenCV\\facenet）。

设计要点：
- 模型懒加载：只在第一次验证/录入时导入 torch，避免拖慢 app.py 启动
- 摄像头用完立即释放，不长期占用
- 人脸库就是 face_db/<姓名>/*.jpg，照片有增减时自动重建特征
"""
import base64
import os
import threading
import time

import cv2
import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(BASE, 'models', '20180402-114759-vggface2.pt')
FACE_DB = os.path.join(BASE, 'face_db')

DEFAULT_THRESHOLD = 0.8        # 欧氏距离，越小越严格
DETECT_MAX_W = 640             # 检测前把画面缩到这个宽度内，CPU 上快很多
MIN_FACE_PX = 60               # 录入时人脸最小边长，太小的照片不要
EXTS = ('.jpg', '.jpeg', '.png', '.bmp', '.webp')

_lock = threading.RLock()
_models = None                 # (mtcnn, resnet, torch)
_gallery = None                # {'embs': ndarray Nx512, 'names': [...], 'sig': tuple}
_cam_lock = threading.Lock()


class FaceError(RuntimeError):
    """摄像头 / 模型 / 人脸库层面的错误，直接给网页显示"""


# ========================================================= 模型
def available():
    """依赖和模型是否就绪（前端拿来提示，不触发加载）"""
    if not os.path.isfile(MODEL_PATH):
        return False, '模型文件不存在：%s' % MODEL_PATH
    try:
        import torch  # noqa: F401
        import facenet_pytorch  # noqa: F401
    except Exception as e:
        return False, '缺少依赖：%s' % e
    return True, ''


def _ensure_models():
    global _models
    with _lock:
        if _models is not None:
            return _models
        try:
            import torch
            from facenet_pytorch import InceptionResnetV1, MTCNN
        except Exception as e:
            raise FaceError('人脸识别依赖缺失（torch / facenet-pytorch）：%s' % e)
        if not os.path.isfile(MODEL_PATH):
            raise FaceError('模型文件不存在：%s' % MODEL_PATH)

        torch.set_grad_enabled(False)
        try:
            torch.set_num_threads(max(1, (os.cpu_count() or 2) // 2))
        except Exception:
            pass

        mtcnn = MTCNN(keep_all=False, device='cpu')
        resnet = InceptionResnetV1(classify=False)
        # 用本地权重，避免联网下载
        sd = torch.load(MODEL_PATH, map_location='cpu')
        if isinstance(sd, dict) and 'state_dict' in sd:
            sd = sd['state_dict']
        own = resnet.state_dict()
        sd = {k: v for k, v in sd.items()
              if k in own and hasattr(v, 'shape') and own[k].shape == v.shape}
        resnet.load_state_dict(sd, strict=False)
        resnet.eval()
        _models = (mtcnn, resnet, torch)
        return _models


# ========================================================= 单帧特征
def _to_pil(img_bgr):
    from PIL import Image
    return Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB))


def embed(img_bgr):
    """取画面里最大的一张脸 → {face, emb, box, count}

    box 是放大回原图后的坐标 [x1, y1, x2, y2]
    """
    mtcnn, resnet, _ = _ensure_models()
    h, w = img_bgr.shape[:2]
    scale, small = 1.0, img_bgr
    if w > DETECT_MAX_W:
        scale = DETECT_MAX_W / float(w)
        small = cv2.resize(img_bgr, (int(w * scale), int(h * scale)),
                           interpolation=cv2.INTER_AREA)
    pil = _to_pil(small)
    boxes, _ = mtcnn.detect(pil)
    if boxes is None or len(boxes) == 0:
        return {'face': False, 'count': 0, 'emb': None, 'box': None}

    areas = [(b[2] - b[0]) * (b[3] - b[1]) for b in boxes]
    i = int(np.argmax(areas))
    face = mtcnn.extract(pil, np.array([boxes[i]], dtype=np.float32), None)
    if face is None:
        return {'face': False, 'count': len(boxes), 'emb': None, 'box': None}
    if face.dim() == 3:
        face = face.unsqueeze(0)
    emb = resnet(face).detach().cpu().numpy().reshape(-1).astype(np.float32)
    box = [float(v) / scale for v in boxes[i]]
    return {'face': True, 'count': len(boxes), 'emb': emb, 'box': box}


# ========================================================= 人脸库
def _scan(db_dir):
    """[(姓名, 图片绝对路径), ...]"""
    items = []
    if not os.path.isdir(db_dir):
        return items
    for name in sorted(os.listdir(db_dir)):
        d = os.path.join(db_dir, name)
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if fn.lower().endswith(EXTS):
                items.append((name, os.path.join(d, fn)))
    return items


def _sig(items):
    return tuple((p, int(os.path.getmtime(p)), os.path.getsize(p)) for _, p in items)


def _read_image(path):
    """支持中文路径的读图"""
    buf = np.fromfile(path, dtype=np.uint8)
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def build_gallery(db_dir=FACE_DB, force=False):
    """扫描人脸库并算特征；照片没变就直接用缓存

    返回 {'people': 人数, 'faces': 人脸数, 'skipped': 跳过的图片数}
    """
    global _gallery
    items = _scan(db_dir)
    sig = _sig(items)
    with _lock:
        if _gallery is not None and _gallery['sig'] == sig and not force:
            return {'people': len(set(_gallery['names'])),
                    'faces': len(_gallery['names']), 'skipped': 0}

    embs, names, skipped = [], [], 0
    for name, path in items:
        img = _read_image(path)
        if img is None:
            skipped += 1
            continue
        r = embed(img)
        if not r['face']:
            skipped += 1
            continue
        embs.append(r['emb'])
        names.append(name)

    arr = np.vstack(embs).astype(np.float32) if embs else np.zeros((0, 512), np.float32)
    with _lock:
        _gallery = {'embs': arr, 'names': names, 'sig': sig}
    return {'people': len(set(names)), 'faces': len(names), 'skipped': skipped}


def gallery_info():
    with _lock:
        g = _gallery or {'embs': np.zeros((0, 512), np.float32), 'names': []}
    return {'people': len(set(g['names'])), 'faces': len(g['names']),
            'names': sorted(set(g['names']))}


# ========================================================= 识别
def recognize(img_bgr, threshold=DEFAULT_THRESHOLD, db_dir=FACE_DB):
    """识别一张图 → {face, known, name, distance, box, count, image}

    image 是带框的 jpeg base64，给网页回显"拍到了什么"
    """
    r = embed(img_bgr)
    if not r['face']:
        return {'face': False, 'known': False, 'name': '', 'distance': None,
                'box': None, 'count': r['count'], 'image': _jpeg_b64(img_bgr, None, '未检测到人脸')}

    build_gallery(db_dir)
    with _lock:
        g = _gallery or {'embs': np.zeros((0, 512), np.float32), 'names': []}
    embs, names = g['embs'], list(g['names'])
    if len(names) == 0:
        return {'face': True, 'known': False, 'name': '', 'distance': None,
                'box': r['box'], 'count': r['count'], 'gallery_empty': True,
                'image': _jpeg_b64(img_bgr, r['box'], '人脸库为空')}

    dists = np.linalg.norm(embs - r['emb'].reshape(1, -1), axis=1)
    idx = int(np.argmin(dists))
    dist = float(dists[idx])
    known = dist < float(threshold)
    name = names[idx] if known else 'unknown'
    return {'face': True, 'known': known, 'name': name, 'distance': round(dist, 4),
            'box': r['box'], 'count': r['count'],
            'image': _jpeg_b64(img_bgr, r['box'], name)}


def _jpeg_b64(img_bgr, box, label):
    """画个框 + 名字（名字用 ASCII，中文交给前端显示）→ base64"""
    try:
        img = img_bgr.copy()
        if box is not None:
            x1, y1, x2, y2 = [int(v) for v in box]
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 200, 120), 2)
            if label:
                cv2.putText(img, label, (x1, max(14, y1 - 8)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 120), 2)
        h, w = img.shape[:2]
        if w > 480:
            img = cv2.resize(img, (480, int(h * 480.0 / w)))
        ok, buf = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok:
            return ''
        return base64.b64encode(buf.tobytes()).decode('ascii')
    except Exception:
        return ''


# ========================================================= 摄像头
def grab_frame(index=0, warmup=5):
    """抓一帧就释放摄像头（Windows 上用 DSHOW 打开快一些）"""
    with _cam_lock:
        cap = cv2.VideoCapture(int(index), cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(int(index))
        if not cap.isOpened():
            cap.release()
            raise FaceError('摄像头打不开（index=%s），检查是否被别的程序占用' % index)
        try:
            for _ in range(max(0, int(warmup))):
                cap.read()
            ok, frame = cap.read()
        finally:
            cap.release()
    if not ok or frame is None:
        raise FaceError('摄像头没取到画面')
    return frame


def verify_camera(index=0, threshold=DEFAULT_THRESHOLD, tries=5,
                  interval=0.6, deadline=None, db_dir=FACE_DB):
    """连续抓几帧取最像的一帧

    deadline 是 time.time() 时间戳，超过就停（网页端 30 秒窗口）
    """
    best = None
    last_err = None
    for i in range(max(1, int(tries))):
        if deadline is not None and time.time() > deadline:
            break
        try:
            frame = grab_frame(index)
        except FaceError as e:
            last_err = e
            time.sleep(interval)
            continue
        r = recognize(frame, threshold, db_dir)
        if r.get('face'):
            if best is None:
                best = r
            elif (r.get('distance') is not None
                  and (best.get('distance') is None or r['distance'] < best['distance'])):
                best = r
            if r.get('known'):
                return r
        if i + 1 < tries:
            time.sleep(interval)
    if best is not None:
        return best
    if last_err is not None:
        raise last_err
    return {'face': False, 'known': False, 'name': '', 'distance': None,
            'box': None, 'count': 0, 'image': ''}


# ========================================================= 录入
def enroll(name, images, db_dir=FACE_DB):
    """保存某人的照片并重建人脸库

    images 是 BGR 图像列表（网页上传/摄像头抓拍）
    每张必须恰好能检出一张足够大的人脸，否则跳过
    """
    name = str(name or '').strip()
    if not name:
        raise FaceError('姓名不能为空')
    if len(name) > 20 or any(c in name for c in '\\/:*?"<>|'):
        raise FaceError('姓名含非法字符（最长 20 字，不能有 \\ / : * ? " < > |）')

    d = os.path.join(db_dir, name)
    os.makedirs(d, exist_ok=True)
    saved, skipped = 0, 0
    for img in images or []:
        if img is None or getattr(img, 'size', 0) == 0:
            skipped += 1
            continue
        r = embed(img)
        if not r['face'] or r['box'] is None:
            skipped += 1
            continue
        x1, y1, x2, y2 = r['box']
        if min(x2 - x1, y2 - y1) < MIN_FACE_PX:
            skipped += 1
            continue
        fn = 'face_%s_%d.jpg' % (time.strftime('%Y%m%d_%H%M%S'), saved + 1)
        ok, buf = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            skipped += 1
            continue
        buf.tofile(os.path.join(d, fn))
        saved += 1

    if saved == 0:
        raise FaceError('没有可用的照片：请正对摄像头，保证画面里只有一张清晰的人脸')

    info = build_gallery(db_dir, force=True)
    return {'saved': saved, 'skipped': skipped, 'name': name, 'gallery': info}


# ========================================================= 命令行自测
def _selftest(db_dir):
    print('人脸库目录:', db_dir)
    info = build_gallery(db_dir, force=True)
    print('建库结果: %d 人 / %d 张人脸' % (info['people'], info['faces']))
    print('库内成员:', ', '.join(gallery_info()['names']) or '（空）')
    for name, path in _scan(db_dir):
        img = _read_image(path)
        if img is None:
            print('  [跳过]', path)
            continue
        r = recognize(img, db_dir=db_dir)
        print('  %-10s 期望=%-8s 识别=%-8s 距离=%s 人脸数=%d'
              % (os.path.basename(path), name, r['name'] or '无',
                 r['distance'], r['count']))


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description='人脸识别自测 / 首次录入')
    ap.add_argument('--db', default=os.path.join(r'D:\OpenCV\facenet', 'face_db'),
                    help='人脸库目录（默认用参考项目的人脸库）')
    ap.add_argument('--camera', type=int, default=None, help='用本机摄像头测一次')
    ap.add_argument('--enroll', metavar='姓名', default=None,
                    help='用本机摄像头录入一个人脸（存到 greenhouse/face_db）')
    args = ap.parse_args()
    if args.enroll:
        # 人脸库为空时，网页上的录入入口需要先通过验证（鸡生蛋问题），
        # 所以第一次录入走命令行：python face_auth.py --enroll 张三
        idx = 0 if args.camera is None else args.camera
        frames = []
        for i in range(6):
            try:
                frames.append(grab_frame(idx))
            except FaceError as e:
                print('抓拍失败:', e)
                break
            print('已抓拍 %d/6，请保持正脸…' % (i + 1))
            time.sleep(0.5)
        if not frames:
            raise SystemExit('没抓到画面，检查摄像头是否被其他程序占用')
        info = enroll(args.enroll, frames)
        g = gallery_info()
        print('录入完成: 姓名=%s 保存=%d 跳过=%d' %
              (info['name'], info['saved'], info['skipped']))
        print('当前人脸库: %d 人 / %d 张（%s）' %
              (g['people'], g['faces'], ', '.join(g['names']) or '空'))
    elif args.camera is not None:
        r = verify_camera(args.camera, tries=3, interval=0.4)
        print('摄像头识别:', {k: r.get(k) for k in ('face', 'known', 'name', 'distance')})
    else:
        _selftest(args.db)
