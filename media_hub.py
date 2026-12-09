# -*- coding: utf-8 -*-
"""音视频监控 —— ffmpeg 会话管理（按需启停，不常驻）

设计要点（与《音视频监控实现方案.md》一致）：
1. autostart 恒为 false：网关启动、页面打开都不拉起 ffmpeg；
2. 只有 admin 调 start() 才 spawn，stop() 必须杀干净并确认摄像头已释放；
3. 人脸/车牌接口进来时调 stop_if_running()，保证"人脸优先"；
4. 一路只编码一次，输出 HLS 分片供 Web(App) 多端拉取，另出 1fps 快照；
5. 录像不重编码：会话期把分片原样复制一份，停止时 concat 成 mp4。

命令行（不依赖 Flask，方便分步验证）：
    python media_hub.py --probe          列出 dshow 视频/音频设备
    python media_hub.py --start ch2      开启通道（前台常驻，Ctrl+C 停止）
    python media_hub.py --status         打印状态 JSON
"""
import atexit
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE, 'media.yaml')

DEFAULTS = {
    'ffmpeg': '',
    'live_dir': 'media/live',
    'session_dir': 'media/session',
    'snapshot_dir': 'media/snapshots',
    'record_dir': 'media/recordings',
    'autostart': False,
    'idle_stop_seconds': 600,
    'segment_seconds': 2,
    'list_size': 150,
    # 下发给播放器的 m3u8 只保留最后 N 片（文件仍按 list_size 留在磁盘）：
    # AVPlayer 这类播放器从列表头起播，列表越长起播点越旧、端到端延迟越大；
    # 裁剪后延迟被钉在 N 秒内，拉取稍慢也有磁盘余量不会 404。
    'serve_segments': 4,
    'default_fps': 20,
    'default_size': '960x540',
    'default_bitrate': '1200k',
    'camera_index': 0,
    'channels': [],
}

STDERR_RING = 40


# ============================================================ 工具
def _now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def load_config(path=CONF_PATH):
    """读 media.yaml；缺字段用默认值补齐，路径统一转成绝对路径"""
    conf = dict(DEFAULTS)
    try:
        import yaml
        with open(path, encoding='utf-8') as f:
            conf.update(yaml.safe_load(f) or {})
    except FileNotFoundError:
        pass
    for key in ('live_dir', 'session_dir', 'snapshot_dir', 'record_dir'):
        p = conf.get(key) or DEFAULTS[key]
        conf[key] = p if os.path.isabs(p) else os.path.join(BASE, p)
        os.makedirs(conf[key], exist_ok=True)
    exe = conf.get('ffmpeg') or ''
    if exe and not os.path.isabs(exe):
        exe = os.path.join(BASE, exe)
    exe = os.path.normpath(exe) if exe else ''
    conf['ffmpeg'] = exe if exe and os.path.isfile(exe) else (shutil.which('ffmpeg') or '')
    conf['channels'] = [c for c in (conf.get('channels') or []) if c.get('id')]
    return conf


def probe_devices(ffmpeg=''):
    """列出 dshow 设备：返回 {'video': [...], 'audio': [...]}

    ffmpeg 列出设备后必定以非 0 退出，所以不能用 check=True；
    设备名里的中文在 stderr 里可能是 UTF-8 也可能是本地编码，按两种都试。
    """
    exe = ffmpeg or shutil.which('ffmpeg') or ''
    out = {'video': [], 'audio': [], 'error': ''}
    if not exe:
        out['error'] = '找不到 ffmpeg，请检查 media.yaml 里的 ffmpeg 路径'
        return out
    try:
        p = subprocess.run([exe, '-hide_banner', '-list_devices', 'true',
                            '-f', 'dshow', '-i', 'dummy'],
                           capture_output=True, timeout=20)
    except Exception as e:                                   # noqa: BLE001
        out['error'] = '执行 ffmpeg 失败：%s' % e
        return out
    raw = p.stderr or b''
    for enc in ('utf-8', 'gbk'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            text = ''
    if not text:
        text = raw.decode('utf-8', errors='replace')
    for line in text.splitlines():
        # ffmpeg 7/9 的输出格式不同：视频设备可能标记为 (video)，也可能标记为 (none)
        m = re.search(r'"([^"]+)"\s*\((video|audio|none)\)', line)
        if not m:
            continue
        name, kind = m.group(1), m.group(2)
        if kind == 'audio':
            out['audio'].append(name)
        else:
            # (none) 是 ffmpeg 9 对视频设备的标记；排除 Alternative name 行
            if 'Alternative name' not in line and name not in out['video']:
                out['video'].append(name)
    if not out['video'] and not out['audio']:
        out['error'] = 'ffmpeg 没有列出任何 dshow 设备：' + text[-400:]
    return out


def camera_free(index=0):
    """试开摄像头再释放：只判断能不能打开，不读帧（读帧要 0.3~0.5 秒）"""
    try:
        import cv2
        cap = cv2.VideoCapture(int(index), cv2.CAP_DSHOW)
        ok = bool(cap.isOpened())
        cap.release()
        return ok
    except Exception:                                        # noqa: BLE001
        return False


def _pid_is_ffmpeg(pid):
    """确认 pid 真的是 ffmpeg.exe：pid 文件可能过期，直接 taskkill 会误杀"""
    if os.name != 'nt':
        return False
    try:
        r = subprocess.run(['tasklist', '/FI', 'PID eq %d' % int(pid),
                            '/FO', 'CSV', '/NH'],
                           capture_output=True, timeout=10)
        out = (r.stdout or b'').decode('gbk', errors='replace').lower()
        return 'ffmpeg.exe' in out
    except Exception:                                        # noqa: BLE001
        return False


# ============================================================ 通道
class Channel:
    """一个通道的运行态（配置 + 进程 + 错误尾部）"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.id = cfg['id']
        self.proc = None
        self.cap = None
        self.pump_stop = threading.Event()
        self.pump_thread = None
        self.frames = 0
        self.dropped = 0
        self.cv_size = (0, 0)
        self.cv_fps = 0.0
        self.state = 'idle'          # idle | starting | running | failed
        self.started_at = 0.0
        self.last_error = ''
        self.stderr = deque(maxlen=STDERR_RING)
        self.has_audio = bool(cfg.get('audio')) or cfg.get('type') != 'rtsp'
        self.record_started_at = 0.0
        self.record_skip = set()

    def is_cv(self):
        return (self.cfg.get('type') or '') == 'opencv'

    # ---------------- 属性
    @property
    def live_dir(self):
        d = os.path.join(CONF['live_dir'], self.id)
        os.makedirs(d, exist_ok=True)
        return d

    @property
    def session_dir(self):
        d = os.path.join(CONF['session_dir'], self.id)
        os.makedirs(d, exist_ok=True)
        return d

    @property
    def playlist(self):
        return os.path.join(self.live_dir, 'live.m3u8')

    @property
    def snapshot(self):
        return os.path.join(self.live_dir, 'latest.jpg')

    @property
    def pidfile(self):
        return os.path.join(self.live_dir, 'ffmpeg.pid')

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def fps(self):
        return int(self.cfg.get('fps') or CONF['default_fps'])

    def size(self):
        return str(self.cfg.get('size') or CONF['default_size'])

    # ---------------- ffmpeg 命令
    def build_cmd(self):
        exe = CONF['ffmpeg']
        # OpenCV 通道按"实测帧率"打时间戳：这台相机 720p 实际只有 10fps，
        # 若按配置的 30fps 打戳，录像和直播都会比真实时间快 3 倍
        fps = int(round(self.cv_fps)) if (self.is_cv() and self.cv_fps) else self.fps()
        seg = int(CONF['segment_seconds'])
        gop = max(1, fps * seg)
        size = self.size()
        bitrate = str(self.cfg.get('bitrate') or CONF['default_bitrate'])
        kind = self.cfg.get('type') or 'dshow'
        anull = 'anullsrc=channel_layout=mono:sample_rate=44100'

        cmd = [exe, '-hide_banner', '-loglevel', 'warning', '-y']

        if kind == 'opencv':
            # 这台机器的摄像头在 ffmpeg dshow 下枚举不到视频引脚（(none) + BindToObject 失败），
            # 改由 OpenCV 采帧，rawvideo 走 stdin；音频仍用 dshow（音频引脚正常）
            w, h = self.cv_size or (640, 480)
            cmd += ['-f', 'rawvideo', '-pix_fmt', 'bgr24',
                    '-s', '%dx%d' % (w, h), '-framerate', str(fps), '-i', 'pipe:0']
            if self.cfg.get('audio'):
                cmd += ['-f', 'dshow', '-thread_queue_size', '512',
                        '-i', 'audio=' + str(self.cfg['audio'])]
            else:
                cmd += ['-f', 'lavfi', '-i', anull]
            amap = '1:a'
        elif kind == 'dshow':
            cmd += ['-f', 'dshow', '-rtbufsize', '256M', '-thread_queue_size', '512',
                    '-framerate', str(fps), '-video_size', size]
            # 这台相机 720p 只有 MJPG 引脚能跑满 30fps，yuyv422 只有 10fps
            if self.cfg.get('vcodec'):
                cmd += ['-vcodec', str(self.cfg['vcodec'])]
            cmd += ['-i', 'video=' + str(self.cfg.get('video') or '')]
            if self.cfg.get('audio'):
                cmd += ['-f', 'dshow', '-rtbufsize', '64M', '-thread_queue_size', '512',
                        '-i', 'audio=' + str(self.cfg['audio'])]
            else:
                cmd += ['-f', 'lavfi', '-i', anull]
            amap = '1:a'
        elif kind == 'file':
            path = str(self.cfg.get('path') or '')
            if self.cfg.get('loop', True):
                cmd += ['-stream_loop', '-1']
            cmd += ['-re', '-i', path, '-f', 'lavfi', '-i', anull]
            amap = '1:a'
        elif kind == 'rtsp':
            cmd += ['-rtsp_transport', 'tcp', '-i', str(self.cfg.get('url') or '')]
            amap = '0:a?'
            self.has_audio = True
        else:
            raise ValueError('不支持的通道类型：%s' % kind)

        cmd += ['-filter_complex',
                '[0:v]split=2[v1][v2];[v2]fps=1,scale=640:-2[vjpg]',
                '-map', '[v1]', '-map', amap,
                '-c:v', 'libx264', '-preset', 'veryfast', '-tune', 'zerolatency',
                '-profile:v', 'main', '-level', '3.1', '-pix_fmt', 'yuv420p',
                '-g', str(gop), '-keyint_min', str(gop), '-sc_threshold', '0',
                '-b:v', bitrate, '-maxrate', str(_maxrate(bitrate)),
                '-bufsize', str(_bufsize(bitrate)),
                '-c:a', 'aac', '-b:a', '64k', '-ar', '44100', '-ac', '1',
                '-af', 'aresample=async=1:first_pts=0',
                '-f', 'hls',
                '-hls_time', str(seg),
                '-hls_list_size', str(int(CONF['list_size'])),
                '-hls_flags', 'delete_segments+omit_endlist+independent_segments',
                '-hls_segment_type', 'mpegts',
                '-hls_segment_filename', os.path.join(self.live_dir, 'seg_%05d.ts'),
                self.playlist,
                '-map', '[vjpg]', '-c:v', 'mjpeg', '-q:v', '5',
                '-f', 'image2', '-update', '1', self.snapshot]
        return cmd

    # ---------------- 进程
    def spawn(self):
        if self.is_cv():
            return self.spawn_cv()
        self._kill_orphan()
        os.makedirs(self.live_dir, exist_ok=True)
        os.makedirs(self.session_dir, exist_ok=True)
        self.clear_live()
        cmd = self.build_cmd()
        flags = 0
        if os.name == 'nt':
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE,
                                     creationflags=flags)
        self.state = 'starting'
        self.started_at = time.time()
        self.last_error = ''
        try:
            with open(self.pidfile, 'w', encoding='utf-8') as f:
                f.write(str(self.proc.pid))
        except OSError:
            pass
        threading.Thread(target=self._drain, args=(self.proc,),
                         daemon=True, name='ffmpeg-err-' + self.id).start()

    def spawn_cv(self):
        """OpenCV 采帧 + ffmpeg 混流：绕开 ffmpeg dshow 视频引脚枚举不到的问题"""
        import cv2
        self._kill_orphan()
        os.makedirs(self.live_dir, exist_ok=True)
        os.makedirs(self.session_dir, exist_ok=True)
        self.clear_live()

        idx = int(self.cfg.get('index', CONF.get('camera_index', 0)) or 0)
        cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
        if not cap.isOpened():
            raise RuntimeError('摄像头 %s 打不开（可能正被人脸/车牌占用）' % idx)
        try:
            w, h = [int(x) for x in self.size().lower().split('x')]
        except ValueError:
            w, h = 640, 480
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        cap.set(cv2.CAP_PROP_FPS, self.fps())
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.cv_size = (int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or w,
                        int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or h)
        # 实测帧率（预热后连续读 8 帧计时），避免"配置 30fps / 实际 10fps"导致快放；
        # 帧数取少一点，启动更快（8 帧足够把 10fps 和 30fps 区分开）
        try:
            for _ in range(2):
                cap.read()
            t0 = time.time()
            got = 0
            while got < 8 and time.time() - t0 < 3:
                if cap.read()[0]:
                    got += 1
            dt = time.time() - t0
            self.cv_fps = (got / dt) if dt > 0 and got >= 5 else float(self.fps())
        except Exception:                                    # noqa: BLE001
            self.cv_fps = float(self.fps())
        self.cv_fps = max(5.0, min(60.0, self.cv_fps))
        self.cap = cap

        cmd = self.build_cmd()
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, bufsize=0,
                                     creationflags=flags)
        self.state = 'starting'
        self.started_at = time.time()
        self.last_error = ''
        try:
            with open(self.pidfile, 'w', encoding='utf-8') as f:
                f.write(str(self.proc.pid))
        except OSError:
            pass
        threading.Thread(target=self._drain, args=(self.proc,),
                         daemon=True, name='ffmpeg-err-' + self.id).start()
        self.pump_stop.clear()
        self.pump_thread = threading.Thread(target=self._pump,
                                            args=(cap, self.proc, self.cv_size),
                                            daemon=True, name='cv-pump-' + self.id)
        self.pump_thread.start()

    def _pump(self, cap, proc, size):
        """把 OpenCV 的 BGR 帧按 rawvideo 写进 ffmpeg stdin"""
        import cv2
        w, h = size
        fail = 0
        while not self.pump_stop.is_set():
            try:
                ok, frame = cap.read()
            except Exception:                                # noqa: BLE001
                ok, frame = False, None
            if not ok or frame is None:
                fail += 1
                self.dropped += 1
                if fail >= 30:
                    self.last_error = '摄像头连续读帧失败（可能被其他程序抢占）'
                    break
                time.sleep(0.02)
                continue
            fail = 0
            if frame.shape[1] != w or frame.shape[0] != h:
                frame = cv2.resize(frame, (w, h))
            try:
                proc.stdin.write(frame.tobytes())
                self.frames += 1
            except (BrokenPipeError, OSError, ValueError):
                break

    def _kill_orphan(self):
        """上次异常退出留下的 ffmpeg：按 pid 文件精确清理，不误杀别人的进程"""
        try:
            with open(self.pidfile, encoding='utf-8') as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            self._rm_pidfile()
            return
        if _pid_is_ffmpeg(pid):
            try:
                subprocess.run(['taskkill', '/PID', str(pid), '/F'],
                               capture_output=True, timeout=10)
            except Exception:                                # noqa: BLE001
                pass
        self._rm_pidfile()

    def _rm_pidfile(self):
        try:
            os.remove(self.pidfile)
        except OSError:
            pass

    def _drain(self, proc):
        try:
            for line in iter(proc.stderr.readline, b''):
                text = line.decode('utf-8', errors='replace').strip()
                if text:
                    self.stderr.append(text)
        except Exception:                                    # noqa: BLE001
            pass

    def clear_live(self):
        """清掉上一次的播放列表、残留分片与快照，避免播放器/页面读到陈旧内容"""
        try:
            for name in os.listdir(self.live_dir):
                if (name.startswith('seg_') and name.endswith('.ts')) \
                        or name.endswith('.m3u8') or name == 'latest.jpg':
                    os.remove(os.path.join(self.live_dir, name))
        except OSError:
            pass

    def terminate(self, timeout=5.0):
        self.pump_stop.set()
        cap, self.cap = self.cap, None
        proc = self.proc
        self.proc = None
        if self.pump_thread is not None:
            self.pump_thread.join(timeout=1.5)
            self.pump_thread = None
        if cap is not None:
            try:
                cap.release()
            except Exception:                                # noqa: BLE001
                pass
        if proc is None:
            self._kill_orphan()
            self.state = 'idle'
            return
        try:
            # 先关 stdin 让 ffmpeg 自己收尾写完当前分片
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:                            # noqa: BLE001
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        except Exception:                                    # noqa: BLE001
            pass
        if proc.poll() is not None:
            self._rm_pidfile()
        self.state = 'idle'

    # ---------------- 状态
    def status(self):
        size = 0
        if os.path.isfile(self.snapshot):
            try:
                size = os.path.getsize(self.snapshot)
            except OSError:
                size = 0
        seg_now = 0
        try:
            segs = [f for f in os.listdir(self.live_dir) if f.endswith('.ts')]
            seg_now = len(segs)
        except OSError:
            pass
        # 运行态由进程 + 播放列表动态判定，避免一直停在 starting
        alive = self.alive()
        if alive:
            state = 'running' if os.path.isfile(self.playlist) else 'starting'
        elif self.state in ('starting', 'running'):
            state = 'failed'
        else:
            state = self.state
        return {
            'id': self.id,
            'name': self.cfg.get('name') or self.id,
            'type': self.cfg.get('type'),
            'enabled': bool(self.cfg.get('enabled', True)),
            'state': state,
            'online': alive and os.path.isfile(self.playlist),
            'pid': self.proc.pid if alive else 0,
            'resolution': self.size(),
            'fps': self.fps(),
            'fps_actual': round(self.cv_fps, 1) if (self.is_cv() and self.cv_fps) else self.fps(),
            'has_audio': self.has_audio,
            'segments': seg_now,
            'snapshot_ready': size > 0,
            'recording': self.record_started_at > 0,
            'record_seconds': int(time.time() - self.record_started_at) if self.record_started_at else 0,
            'uptime': int(time.time() - self.started_at) if self.started_at and self.alive() else 0,
            'last_error': (self.last_error or '\n'.join(list(self.stderr)[-6:]))[-800:],
        }


def _maxrate(bitrate):
    m = re.match(r'(\d+)', str(bitrate))
    if not m:
        return '1800k'
    return '%dk' % int(int(m.group(1)) * 1.2)


def _bufsize(bitrate):
    m = re.match(r'(\d+)', str(bitrate))
    if not m:
        return '3000k'
    return '%dk' % int(int(m.group(1)) * 2)


# ============================================================ 会话
class MediaHub:
    """会话级管理：一次 start 拉起所有 enabled 通道，一次 stop 全部回收"""

    def __init__(self, conf=None):
        global CONF
        CONF = conf or load_config()
        self.conf = CONF
        self.channels = {}
        for c in CONF['channels']:
            self.channels[c['id']] = Channel(c)
        self.lock = threading.RLock()
        self.running = False
        self.started_by = ''
        self.started_at = 0.0
        self.stop_reason = ''
        self.last_playlist_at = 0.0
        self._copier_stop = threading.Event()
        self._copier = None
        self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True,
                                             name='media-idle')
        self._idle_thread.start()
        self.cleanup_orphans()
        atexit.register(self.shutdown)

    def cleanup_orphans(self):
        """网关重启后，上次会话残留的 ffmpeg 必须清掉，否则它一直占着摄像头"""
        for c in self.channels.values():
            if os.path.isfile(c.pidfile):
                c._kill_orphan()
                c.state = 'idle'

    # ---------------- 生命周期
    def enabled_channels(self):
        return [c for c in self.channels.values() if c.cfg.get('enabled', True)]

    def start(self, ch_ids=None, user=''):
        """开启监控；返回 {'ok':bool, 'reason':str, 'message':str}"""
        with self.lock:
            if self.running:
                return {'ok': True, 'reason': 'already_running',
                        'message': '监控已在运行'}
            targets = [c for c in self.enabled_channels()
                       if not ch_ids or c.id in ch_ids]
            if not targets:
                return {'ok': False, 'reason': 'no_channel',
                        'message': '没有启用的通道，请检查 media.yaml'}
            if not CONF['ffmpeg']:
                return {'ok': False, 'reason': 'no_ffmpeg',
                        'message': '找不到 ffmpeg，请检查 media.yaml 的 ffmpeg 路径'}

            # 需要占用摄像头的通道，先确认摄像头空闲（人脸/车牌占用时直接拒绝）
            # opencv 通道不用预检：spawn_cv 自己就会打开摄像头并给出明确报错，
            # 预检等于多开一次摄像头（这台机器开一次 ≈1s，等于白等）
            for c in targets:
                if c.cfg.get('type') == 'dshow' \
                        and not camera_free(CONF['camera_index']):
                    return {'ok': False, 'reason': 'camera_busy',
                            'message': '摄像头被占用（可能正在人脸验证），请稍后重试'}

            self.clear_sessions()
            for c in targets:
                try:
                    c.spawn()
                except Exception as e:                       # noqa: BLE001
                    c.state = 'failed'
                    c.last_error = '启动失败：%s' % e
                    self._log('start_failed', c.id, str(e), user)
                    return {'ok': False, 'reason': 'spawn_failed',
                            'message': '通道 %s 启动失败：%s' % (c.id, e)}
            self.running = True
            self.started_by = user or '-'
            self.started_at = time.time()
            self.stop_reason = ''
            self.last_playlist_at = time.time()
            self._copier_stop.clear()
            self._copier = threading.Thread(target=self._copy_loop, daemon=True,
                                            name='media-copier')
            self._copier.start()
            self._log('start', ','.join(c.id for c in targets), '', user)
            # 等第一片出来再返回，前端拿到 running 后立刻拉流不会 409
            deadline = time.time() + 12
            while time.time() < deadline:
                if all(os.path.isfile(c.playlist) for c in targets):
                    break
                if any(not c.alive() for c in targets):
                    break
                time.sleep(0.3)
            failed = [c for c in targets if not os.path.isfile(c.playlist)]
            if failed:
                for c in failed:
                    c.last_error = '\n'.join(list(c.stderr)[-8:]) or '未生成播放列表'
                self._log('start_timeout', ','.join(c.id for c in failed),
                          failed[0].last_error, user)
                detail = failed[0].last_error[-300:]
                self.stop(reason='start_failed', user=user)
                return {'ok': False, 'reason': 'no_playlist',
                        'message': '启动超时，未生成播放列表：' + detail}
            return {'ok': True, 'reason': '', 'message': '监控已开启'}

    def stop(self, reason='explicit', user=''):
        with self.lock:
            if not self.running:
                return {'ok': True, 'reason': 'not_running',
                        'message': '监控未在运行'}
            # 先让 ffmpeg 退出并写完最后一片，再复制、再合成，避免录像少一段
            self._copier_stop.set()
            for c in self.channels.values():
                c.terminate()
            for c in self.channels.values():
                if os.path.isdir(c.live_dir):
                    try:
                        self._copy_channel(c, final=True)
                    except Exception:                        # noqa: BLE001
                        pass
            for c in self.channels.values():
                if c.record_started_at:
                    try:
                        self.record_stop(c.id)
                    except Exception:                        # noqa: BLE001
                        pass
            self.running = False
            self.stop_reason = reason
            self._log('stop', reason, '', user)

        # 确认摄像头真的释放了（只记录，不影响返回）
        cam_ok = camera_free(CONF['camera_index'])
        with self.lock:
            for c in self.channels.values():
                c.clear_live()
            shutil.rmtree(CONF['session_dir'], ignore_errors=True)
            os.makedirs(CONF['session_dir'], exist_ok=True)
        return {'ok': True, 'reason': reason, 'camera_released': cam_ok,
                'message': '监控已停止' + ('' if cam_ok else '（摄像头仍被占用，请检查残留进程）')}

    def stop_if_running(self, reason='face_verify'):
        """人脸/车牌识别前的钩子：正在直播就先让出摄像头"""
        if self.running:
            return self.stop(reason=reason, user='system')
        return None

    def reload(self, ch_id=None, user=''):
        self.stop(reason='reload', user=user)
        time.sleep(0.6)
        return self.start([ch_id] if ch_id else None, user=user)

    def shutdown(self):
        try:
            if self.running:
                self.stop(reason='shutdown', user='system')
        except Exception:                                    # noqa: BLE001
            pass

    # ---------------- 分片复制（录像素材）
    def _copy_loop(self):
        while not self._copier_stop.is_set():
            try:
                for c in self.channels.values():
                    if not c.alive():
                        continue
                    self._copy_channel(c)
            except Exception:                                # noqa: BLE001
                pass
            time.sleep(1.0)

    def _copy_channel(self, c, final=False):
        d = c.live_dir
        try:
            names = sorted(f for f in os.listdir(d) if f.startswith('seg_') and f.endswith('.ts'))
        except OSError:
            return
        # 最后一片可能还在写，跳过；final=True 表示 ffmpeg 已退出，可以取最后一片
        for name in (names if final else names[:-1]):
            src = os.path.join(d, name)
            dst = os.path.join(c.session_dir, name)
            if os.path.exists(dst):
                continue
            try:
                if not final and time.time() - os.path.getmtime(src) < 1.0:
                    continue
                shutil.copy2(src, dst)
            except OSError:
                continue

    def clear_sessions(self):
        shutil.rmtree(CONF['session_dir'], ignore_errors=True)
        os.makedirs(CONF['session_dir'], exist_ok=True)

    # ---------------- 录像
    def record_start(self, ch_id):
        c = self.channels.get(ch_id)
        if c is None:
            return {'ok': False, 'message': '通道不存在'}
        if not self.running or not c.alive():
            return {'ok': False, 'reason': 'not_started', 'message': '监控未开启，无法录像'}
        if c.record_started_at:
            return {'ok': True, 'message': '已在录像中'}
        # 记住开始瞬间已有的分片，停止时只取之后新增的，避免时间边界漏片/多片
        try:
            c.record_skip = set(os.listdir(c.session_dir))
        except OSError:
            c.record_skip = set()
        c.record_started_at = time.time()
        return {'ok': True, 'message': '开始录像'}

    def record_stop(self, ch_id):
        c = self.channels.get(ch_id)
        if c is None:
            return {'ok': False, 'message': '通道不存在'}
        if not c.record_started_at:
            return {'ok': False, 'message': '当前没有在录像'}
        begin = c.record_started_at
        end = time.time()
        c.record_started_at = 0.0

        files = []
        try:
            for name in sorted(os.listdir(c.session_dir)):
                if not name.endswith('.ts') or name in c.record_skip:
                    continue
                files.append(os.path.join(c.session_dir, name))
        except OSError:
            pass
        c.record_skip = set()
        if not files:
            return {'ok': False, 'message': '这段时间没有生成分片，录像为空'}

        os.makedirs(CONF['record_dir'], exist_ok=True)
        out_name = '%s_%s.mp4' % (c.id, datetime.fromtimestamp(begin).strftime('%Y%m%d_%H%M%S'))
        out_path = os.path.join(CONF['record_dir'], out_name)
        # concat 列表放在分片目录里、只写文件名：写绝对路径会被 ffmpeg 当成
        # "协议:路径"（D: 被当协议），Windows 上必然 "Impossible to open"
        list_path = os.path.join(c.session_dir, '_concat.txt')
        with open(list_path, 'w', encoding='utf-8') as f:
            for p in files:
                f.write("file '%s'\n" % os.path.basename(p))
        concat_err = ''
        try:
            r = subprocess.run([CONF['ffmpeg'], '-hide_banner', '-loglevel', 'error', '-y',
                                '-f', 'concat', '-safe', '0', '-i', '_concat.txt',
                                '-c', 'copy', '-bsf:a', 'aac_adtstoasc',
                                '-movflags', '+faststart', out_path],
                               capture_output=True, timeout=180, cwd=c.session_dir)
            concat_err = (r.stderr or b'').decode('utf-8', 'replace')[-400:]
        finally:
            try:
                os.remove(list_path)
            except OSError:
                pass
        if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024:
            return {'ok': False, 'message': '录像合成失败（分片不完整）：' + concat_err}
        return {'ok': True, 'file': out_name, 'seconds': int(end - begin),
                'size': os.path.getsize(out_path)}

    def recordings(self, ch_id=''):
        base = CONF['record_dir']
        items = []
        try:
            for name in os.listdir(base):
                if not name.lower().endswith('.mp4'):
                    continue
                if ch_id and not name.startswith(ch_id + '_'):
                    continue
                p = os.path.join(base, name)
                st = os.stat(p)
                items.append({'name': name, 'size': st.st_size,
                              'mtime': datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
                              'ts': st.st_mtime})
        except OSError:
            pass
        items.sort(key=lambda x: x['ts'], reverse=True)
        return items

    # ---------------- 快照
    def save_snapshot(self, ch_id):
        c = self.channels.get(ch_id)
        if c is None or not os.path.isfile(c.snapshot):
            return {'ok': False, 'message': '当前没有画面'}
        os.makedirs(CONF['snapshot_dir'], exist_ok=True)
        name = '%s_%s.jpg' % (ch_id, datetime.now().strftime('%Y%m%d_%H%M%S'))
        dst = os.path.join(CONF['snapshot_dir'], name)
        shutil.copy2(c.snapshot, dst)
        return {'ok': True, 'file': name, 'size': os.path.getsize(dst)}

    # ---------------- 状态
    def touch_playlist(self):
        self.last_playlist_at = time.time()

    def _idle_loop(self):
        while True:
            time.sleep(10)
            limit = int(CONF.get('idle_stop_seconds') or 0)
            if not limit or not self.running:
                continue
            if time.time() - self.last_playlist_at > limit:
                self.stop(reason='idle', user='system')

    def status(self, probe_camera=False):
        with self.lock:
            chs = [c.status() for c in self.channels.values()]
            return {
                'ok': True,
                'running': self.running,
                'started_by': self.started_by,
                'started_at': datetime.fromtimestamp(self.started_at).strftime('%Y-%m-%d %H:%M:%S')
                if self.started_at else '',
                'stop_reason': self.stop_reason,
                'ffmpeg': CONF['ffmpeg'],
                'autostart': False,
                'idle_stop_seconds': int(CONF.get('idle_stop_seconds') or 0),
                'camera_free': (camera_free(CONF['camera_index'])
                                if probe_camera and not self.running else None),
                'channels': chs,
            }

    def _log(self, action, detail, extra='', user=''):
        try:
            path = os.path.join(BASE, 'media', 'session.log')
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'a', encoding='utf-8') as f:
                f.write('%s\t%s\t%s\t%s\t%s\n' % (_now_str(), action, user or '-',
                                                  detail, extra))
        except OSError:
            pass


CONF = load_config()
HUB = None


def hub():
    """全局单例（Flask 蓝图与命令行共用）"""
    global HUB
    if HUB is None:
        HUB = MediaHub()
    return HUB


# ============================================================ 命令行
def audio_level(ch_id=None, seconds=5):
    """实测麦克风电平（dshow → volumedetect）

    "录像没声音"有两类原因：采集端静音 / 合成时丢了音轨。
    这个探针只看采集端：mean_volume 低于 -60dB 就是静音（系统静音、增益 0、物理静音键）。
    需要麦克风空闲（先 stop 监控）。
    """
    chs = [c for c in CONF['channels'] if not ch_id or c.get('id') == ch_id]
    if not chs:
        return {'ok': False, 'message': '没有这个通道：%s' % ch_id}
    cfg = chs[0]
    dev = str(cfg.get('audio') or '')
    if not dev or dev == 'auto':
        return {'ok': False, 'message': '通道 %s 没配 audio 设备' % cfg.get('id')}
    cmd = [CONF['ffmpeg'], '-hide_banner', '-nostdin', '-f', 'dshow',
           '-i', 'audio=%s' % dev, '-t', str(int(seconds)),
           '-af', 'volumedetect', '-f', 'null', '-']
    p = subprocess.run(cmd, capture_output=True, text=True, errors='ignore')
    mean = peak = None
    for line in (p.stderr or '').splitlines():
        if 'mean_volume' in line:
            mean = line.split('mean_volume:')[-1].strip()
        elif 'max_volume' in line:
            peak = line.split('max_volume:')[-1].strip()
    if mean is None:
        return {'ok': False, 'device': dev,
                'message': '取不到音频（设备被占用或打不开）：%s'
                           % (p.stderr or '')[-300:]}
    try:
        v = float(mean.split()[0])
    except (ValueError, IndexError):
        v = 0.0
    return {'ok': True, 'device': dev, 'seconds': int(seconds),
            'mean': mean, 'max': peak,
            'verdict': '采集端静音/增益过低' if v < -60 else '采集端有声音'}


def _main():
    import argparse
    ap = argparse.ArgumentParser(description='音视频监控：ffmpeg 会话管理')
    ap.add_argument('--probe', action='store_true', help='列出 dshow 设备')
    ap.add_argument('--audio-probe', nargs='?', const=5, type=int, default=None,
                    metavar='秒', help='实测麦克风电平（判断"录像没声音"是采集端还是合成端）')
    ap.add_argument('--ch', default='', help='--audio-probe 指定通道，默认第一个')
    ap.add_argument('--start', metavar='CH', help='开启监控（指定通道或 all）')
    ap.add_argument('--stop', action='store_true', help='停止监控')
    ap.add_argument('--status', action='store_true', help='打印状态')
    ap.add_argument('--seconds', type=int, default=0, help='--start 后自动运行秒数')
    args = ap.parse_args()

    if args.audio_probe is not None:
        print(json.dumps(audio_level(args.ch or None, args.audio_probe),
                         ensure_ascii=False, indent=2))
        return
    if args.probe:
        print(json.dumps(probe_devices(CONF['ffmpeg']), ensure_ascii=False, indent=2))
        print('ffmpeg:', CONF['ffmpeg'] or '(未找到)')
        print('摄像头 %s 可打开: %s' % (CONF['camera_index'],
                                      camera_free(CONF['camera_index'])))
        return

    h = hub()
    if args.start:
        ids = None if args.start == 'all' else [args.start]
        print(json.dumps(h.start(ids, user='cli'), ensure_ascii=False))
        if args.seconds > 0:
            try:
                time.sleep(args.seconds)
            finally:
                print(json.dumps(h.stop(reason='cli'), ensure_ascii=False))
        return
    if args.stop:
        print(json.dumps(h.stop(reason='cli'), ensure_ascii=False))
        return
    print(json.dumps(h.status(), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    _main()
