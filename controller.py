# -*- coding: utf-8 -*-
"""
采集 + 控制核心

- 设备台账来自 config.yaml：网页改完立即热加载，不用重启
- 串口是独占资源：采集线程与网页请求全程加锁
- 每台设备可选 protocol: serial（默认，走串口总线）或 tcp（走 Modbus TCP，
  带独立 ip/port）；两种协议的数据拼成同一种 state 结构，规则引擎无感知
- 操作记录：人工开关动作 + 控制器状态报文（01 01 开头，按心跳/变化记录）
"""
import collections
import csv
import functools
import json
import os
import threading
import time

import serial

import config_loader as C
import rules as R
import tcp_coil
import tcp_monitor as TCP
from modbus_core import ModbusError, ModbusSession

# MQTT 上报（ThingsBoard）：链路层 / RPC 路由 / 遥测整形，三者互不依赖
import mqtt_link
import mqtt_rpc
import telemetry


def _push_on_change(fn):
    """执行器控制成功后，立刻去抖推一次 MQTT

    定时上报是每 publish_interval 秒一轮（默认 5 秒）；
    但手动开关 / RPC 控制这种"状态突变"，没必要让用户在仪表板前干等 5 秒。
    去抖 0.3 秒是为了：set_register_all 那种一次写 5 个通道，只推一条。
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        result = fn(self, *args, **kwargs)
        try:
            self._mqtt_publish_soon()
        except Exception:
            pass
        return result
    return wrapper


class Greenhouse:
    def __init__(self):
        self.lock = threading.RLock()
        self.bus = None
        self.ser_error = ''
        self.rounds = 0
        self.ok_rounds = 0
        self._stop = threading.Event()
        self._thread = None

        # ---- 配置 ----
        self.cfg = C.load()
        self._cfg_mtime = C.mtime()

        # ---- 状态报文记录控制 ----
        self._prev_bits = None
        self._last_state_log = 0.0
        self._enabled = {}          # 记录哪些设备的"总开关"已打开（灯带 reg5）
        self._rule_state = {}       # 联动规则状态：{规则名: {active, last}}
        self._reg_values = {}       # 寄存器型设备各通道"最后写入的值"（只写设备也要能回显/持久化）
        # 每个目标的"来历"：'rule'=规则下发的 / 'manual'=你手动动过的。
        # 关自动控制时只把 'rule' 的收回关闭，手动的不动。
        self._target_source = {}

        # ---- 操作日志 ----
        self.log = collections.deque(maxlen=300)
        self.log_path = os.path.join(C.BASE, 'action_log.csv')
        self.log_header = ['时间', '动作', '目标', '结果', '状态',
                           '指令报文(TX)', '应答报文(RX)']
        self._init_log_file()
        self._load_history()
        self.started_at = time.strftime('%Y-%m-%d %H:%M:%S')
        self.cache_path = os.path.join(C.BASE, 'state_cache.json')
        # 人脸告警：on / reason / at / snapshot（识别前的 DO + 灯带原始状态）
        self._alarm = {'on': False, 'reason': '', 'at': '', 'snapshot': {}}
        # 门锁：开锁后 pulse_seconds 秒自动上锁（定时器 + 到期时间戳）
        self._door_timer = None
        self._door_until = 0.0
        self.state = self._blank_state()
        self._load_snapshot()          # 启动时先显示上次运行的最后数据

        # ---- MQTT 上报（ThingsBoard）----
        self.mqtt = None               # MqttLink 实例；None = 该功能没开或起不来
        self.mqtt_error = ''
        self.mqtt_mock = False         # True = 用模拟数据跑通链路（--mqtt-mock）
        self._mqtt_mock_force = False
        self._mock_sensors = None
        self._mqtt_sig = None
        self._last_mqtt_pub = 0.0
        self._mqtt_quiet = False       # 采集过程中不推送（那轮结束会统一推）
        self._mqtt_pt_lock = threading.Lock()
        self._mqtt_pt_timer = None     # 状态变化后的去抖定时器
        self._init_mqtt()

    # ========================================================= 配置
    def controller_dev(self):
        """可控的线圈型设备（ADAM-4150 这一类，DO 开关用）"""
        for d in self.cfg['devices']:
            if d['controllable'] and d['type'] == 'coil':
                return d
        return None

    def reg_devices(self):
        """可控的寄存器型设备（灯带/亮度这类，用功能码 06 写数值）"""
        return [d for d in self.cfg['devices']
                if d['type'] == 'register' and d.get('controllable')]

    def sensor_devs(self):
        return [d for d in self.cfg['devices'] if d['type'] == 'register']

    def poll_interval(self):
        return self.cfg['serial']['poll_interval']

    def reload_if_changed(self):
        m = C.mtime()
        if m and abs(m - self._cfg_mtime) > 0.001:
            try:
                self.cfg = C.load()
                self._cfg_mtime = m
                self._enabled.clear()
                self._apply_mqtt_config()          # mqtt 段变了才重连
                self._record('配置重载', '全部设备', '检测到 config.yaml 变化，已热加载')
                return True
            except C.ConfigError as e:
                self._record('配置重载', '全部设备',
                             '配置有误，继续用旧配置：%s' % e, False)
        return False

    def apply_config(self, new_cfg):
        """网页保存：校验 → 备份旧文件 → 写盘 → 立即生效

        ★ 只有串口参数（port/baudrate/timeout）变了才重开串口；
          改设备地址之类的不会动串口，避免"改配置把串口搞丢"
        """
        cfg = C.save(new_cfg)                     # 内部会做校验，失败会抛 ConfigError
        with self.lock:
            old = self.cfg.get('serial') or {}
            new = cfg['serial']
            serial_changed = (str(old.get('port')) != str(new['port'])
                              or int(old.get('baudrate') or 0) != int(new['baudrate'])
                              or float(old.get('timeout') or 0) != float(new['timeout']))
            self.cfg = cfg
            self._cfg_mtime = C.mtime()
            self._prev_bits = None
            self._enabled.clear()
            if serial_changed:
                self._close_bus()
            self._apply_mqtt_config()              # 网页改了 mqtt 参数也立即生效
        self._record('保存配置', '全部设备',
                     '已写入 config.yaml 并热生效' + ('（串口参数变更，已重开串口）' if serial_changed else ''))
        try:
            self.poll_once()          # 立刻按新配置采一轮，网页不用等下一个周期
        except Exception:
            pass
        return cfg

    def scan_slaves(self, start=1, end=16):
        """扫描从站地址，找出现在总线上有哪些设备（新加设备时用来确认地址/原始值）"""
        with self.lock:
            bus = self._ensure_bus()
            if bus is None:
                raise RuntimeError(self.ser_error or '串口未就绪')
            old_retries, old_timeout = bus.retries, bus.ser.timeout
            bus.retries, bus.ser.timeout = 1, 0.25
            found = []
            try:
                for a in range(int(start), int(end) + 1):
                    item = {'slave_addr': a}
                    try:                                  # 先按保持寄存器(03)试
                        vals = bus.read_registers(a, 0, 4)
                        item['registers'] = vals
                        item['frame'] = bus.last_frame.hex(' ').upper()
                    except Exception:
                        pass
                    if 'registers' not in item:
                        for base in (16, 0):              # 再按线圈(01)试，兼容控制器类设备
                            try:
                                bits = bus.read_coils(a, base, 8)
                                item['coils'] = [1 if b else 0 for b in bits]
                                item['coil_base'] = base
                                item['frame'] = bus.last_frame.hex(' ').upper()
                                break
                            except Exception:
                                continue
                    if 'registers' in item or 'coils' in item:
                        found.append(item)
            finally:
                bus.retries, bus.ser.timeout = old_retries, old_timeout
            self._record('扫描从站', '%d~%d 号' % (start, end),
                         '在线 %d 个：%s' % (len(found),
                                          '、'.join('0x%02X' % f['slave_addr'] for f in found) or '无'))
            return found

    def reopen_serial(self):
        """手动重开串口（页面上的「⟳ 串口重连」）"""
        with self.lock:
            self._close_bus()
            self.ser_error = ''
            bus = self._ensure_bus()
        if bus is None:
            self._record('串口重连', 'COM200', self.ser_error, False)
            return False
        self._record('串口重连', 'COM200', '串口已重新打开')
        return True

    def restore_backup(self):
        """恢复上一版备份

        ★ 全程持 self.lock：这里要换 self.cfg 并关串口，不持锁的话采集线程
          正好在读写串口时句柄会被关掉，白丢一轮数据（其它碰串口的地方都持锁）
        """
        with self.lock:
            name, cfg = C.restore_latest()
            self._close_bus()
            self.cfg = cfg
            self._cfg_mtime = C.mtime()
            self._prev_bits = None
            self._enabled.clear()
        self._record('恢复配置', '全部设备', '已恢复备份 %s' % name)
        return name, cfg

    # ========================================================= 串口
    def _close_bus(self):
        if self.bus is not None:
            try:
                self.bus.close()
            except Exception:
                pass
        self.bus = None

    def _ensure_bus(self):
        if self.bus is not None:
            try:
                if self.bus.ser.is_open:
                    return self.bus
            except Exception:
                pass
            self._close_bus()                     # 先彻底关掉旧句柄，避免自己占自己
        s = self.cfg['serial']
        try:
            self.bus = ModbusSession(s['port'], int(s['baudrate']),
                                     timeout=float(s['timeout']))
            self.ser_error = ''
        except Exception as e:
            self.bus = None
            msg = '串口打开失败: %s' % e
            if 'Permission' in str(e) or '拒绝访问' in str(e):
                msg += ('（%s 被别的程序占用：可能有另一个 app.py 实例、'
                        '串口调试助手，或上次的进程没退干净）' % s['port'])
            self.ser_error = msg
        return self.bus

    # ========================================================= 日志
    def _init_log_file(self):
        need_new = True
        if os.path.exists(self.log_path):
            try:
                with open(self.log_path, encoding='utf-8-sig') as f:
                    head = f.readline().strip().split(',')
                need_new = head != self.log_header
            except OSError:
                need_new = True
        if need_new:
            if os.path.exists(self.log_path):
                stamp = time.strftime('%Y%m%d_%H%M%S')
                try:
                    os.replace(self.log_path,
                               self.log_path.replace('.csv', '_%s.csv' % stamp))
                except OSError:
                    pass
            with open(self.log_path, 'w', newline='', encoding='utf-8-sig') as f:
                csv.writer(f).writerow(self.log_header)

    def _load_history(self):
        if not os.path.exists(self.log_path):
            return
        try:
            with open(self.log_path, encoding='utf-8-sig') as f:
                text = f.read()
        except OSError:
            return
        except UnicodeDecodeError:
            # 上次运行被强行中断时可能把某一行写坏（半个汉字），
            # 坏字节换成 ? 就行，不能因为历史日志让整个网关起不来
            try:
                with open(self.log_path, encoding='utf-8', errors='replace') as f:
                    text = f.read()
            except OSError:
                return
        rows = list(csv.reader(text.splitlines()))
        for row in rows[1:]:
            if len(row) < 5:
                continue
            stamp = row[0]
            parts = stamp.split(' ', 1)
            self.log.appendleft({
                'date': parts[0],
                'time': parts[1] if len(parts) > 1 else stamp,
                'action': row[1], 'target': row[2], 'detail': row[3],
                'ok': row[4] == '成功',
                'kind': self._kind_of(row[1]),
                'tx': row[5] if len(row) > 5 and row[5] != '-' else '',
                'rx': row[6] if len(row) > 6 and row[6] != '-' else '',
            })

    KIND_MAP = {
        'manual': ('开启', '关闭', '一键全开', '一键全关', '写寄存器', '总开关', '串口重连'),
        'linkage': ('联动规则',),
        'config': ('保存配置', '恢复配置', '配置重载', '规则设置', '规则开关',
                   '自动控制', '扫描从站', '新增规则', '删除规则'),
        'status': ('状态巡检', '状态变化'),
    }

    @classmethod
    def _kind_of(cls, action):
        for kind, names in cls.KIND_MAP.items():
            if action in names:
                return kind
        return 'other'

    def _record(self, action, target, detail, ok=True, tx='', rx=''):
        rec = {'time': time.strftime('%H:%M:%S'), 'date': time.strftime('%Y-%m-%d'),
               'action': action, 'target': target, 'detail': detail,
               'ok': bool(ok), 'tx': tx, 'rx': rx,
               'kind': self._kind_of(action)}
        self.log.appendleft(rec)
        try:
            with open(self.log_path, 'a', newline='', encoding='utf-8-sig') as f:
                csv.writer(f).writerow([rec['date'] + ' ' + rec['time'], action,
                                        target, detail, '成功' if ok else '失败',
                                        tx or '-', rx or '-'])
        except OSError:
            pass
        return rec

    def recent_log(self, n=20):
        return list(self.log)[:n]

    # ========================================================= TCP 辅助
    @staticmethod
    def _is_tcp(d):
        """这台设备走 Modbus TCP 吗（默认串口 RTU）"""
        return str(d.get('protocol') or 'serial').strip().lower() == 'tcp'

    @staticmethod
    def _tcp_params(d):
        """(ip, port, unit) —— TCP 设备的连接三要素（unit 就是 slave_addr）"""
        return (str(d.get('ip') or ''), int(d.get('port') or 502),
                int(d['slave_addr']))

    def _tcp_timeout(self):
        """TCP 读写超时：优先 serial.tcp_timeout，其次串口 timeout，至少 0.3 秒

        TCP 链路（MThings 这类服务端）比串口 RTU 慢，借用 0.8 秒容易误判超时，
        所以单独给一个配置项，不写也能跑。
        """
        try:
            sec = self.cfg['serial'].get('tcp_timeout')
            if sec is None:
                sec = self.cfg['serial'].get('timeout') or 0.8
            return max(0.3, float(sec))
        except (TypeError, ValueError, KeyError):
            return 0.8

    @staticmethod
    def _tcp_first(res):
        """read_points 结果里取第一个点位（没有就造个带错误信息的空壳）"""
        rows = res.get('results') or []
        if rows:
            return rows[0]
        return {'ok': False, 'error': res.get('error') or '读取失败',
                'tx': '', 'rx': '', 'values': [], 'bits': []}

    def _tcp_read_coils(self, d):
        """读一台 TCP 线圈设备，返回 (bits|None, tx, rx, err)"""
        host, port, unit = self._tcp_params(d)
        try:
            res = TCP.read_points(host, port, unit,
                                  [{'func': 1, 'addr': d['reg_addr'],
                                    'count': d['reg_count']}],
                                  self._tcp_timeout())
        except Exception as e:
            return None, '', '', str(e)
        r0 = self._tcp_first(res)
        if r0.get('ok'):
            return [bool(b) for b in (r0.get('bits') or [])], \
                   r0.get('tx', ''), r0.get('rx', ''), ''
        return None, r0.get('tx', ''), '', \
            (r0.get('error') or res.get('error') or '读取失败')

    def _tcp_read_registers(self, d):
        """读一台 TCP 寄存器设备，组装成与串口完全一致的 sensors item"""
        host, port, unit = self._tcp_params(d)
        item = {'key': d['device_name'], 'name': d['display_name'],
                'addr': d['slave_addr'], 'ok': False, 'error': '',
                'frame': '', 'values': [], 'note': '',
                'proto': 'tcp', 'endpoint': '%s:%d' % (host, port)}
        func = 4 if 4 in d['func_code'] else 3
        try:
            res = TCP.read_points(host, port, unit,
                                  [{'func': func, 'addr': d['reg_addr'],
                                    'count': d['reg_count']}],
                                  self._tcp_timeout())
        except Exception as e:
            item['error'] = str(e)
            return item
        r0 = self._tcp_first(res)
        if r0.get('ok'):
            item['ok'] = True
            item['frame'] = r0.get('rx') or ''
            self._fill_values(item, d, r0.get('values') or [])
        else:
            item['error'] = r0.get('error') or res.get('error') or '读取失败'
        return item

    def _tcp_write(self, d, kind, addr, value):
        """往 TCP 设备写一个点：kind='coil' 发 05，kind='register' 发 06

        返回 (tx, rx)；失败抛异常（tcp_monitor 内部已重试过一次）
        """
        host, port, unit = self._tcp_params(d)
        func = 1 if kind == 'coil' else 3
        r = TCP.write_point(host, port, unit, func, addr, int(value),
                            self._tcp_timeout())
        return r.get('tx', ''), r.get('rx', '')

    # ---- TCP 线圈：独立链路（不参与门锁 / 规则 / ThingsBoard） ----
    def tcp_coil_devices(self):
        """所有可控的 TCP 线圈设备（与串口主控制器完全并列）"""
        return [d for d in self.cfg['devices']
                if d.get('controllable') and d.get('type') == 'coil' and self._is_tcp(d)]

    def tcp_coil_dev(self, name):
        for d in self.tcp_coil_devices():
            if d['device_name'] == name:
                return d
        return None

    def _read_tcp_coil(self, dev):
        """读一台 TCP 线圈设备，整理成 state['tcp_do'][设备名] 的结构"""
        r = tcp_coil.read(dev, self._tcp_timeout())
        return tcp_coil.state(dev, r.get('bits'), r.get('error', ''),
                              r.get('tx', ''), r.get('rx', ''), r.get('ms', 0))

    def set_tcp_do(self, device, ch, on):
        """写 TCP 线圈的单路（功能码 05）；只影响 state['tcp_do']"""
        dev = self.tcp_coil_dev(device)
        if dev is None:
            raise ValueError('没有这台 TCP 线圈设备：%s' % (device or '-'))
        with self.lock:
            r = tcp_coil.write(dev, ch, on, self._tcp_timeout())
            nm = (dev.get('display_names') or [])
            ch_name = nm[int(ch)] if int(ch) < len(nm) and nm[int(ch)] else ('通道%d' % (int(ch) + 1))
            self._record('开' if on else '关', '%s·%s' % (dev['display_name'], ch_name),
                         'TCP 写入（功能码 05）', True, r.get('tx', ''), r.get('rx', ''))
            st = self._read_tcp_coil(dev)
            self.state.setdefault('tcp_do', {})[dev['device_name']] = st
            return r

    def set_tcp_all(self, device, on):
        """写 TCP 线圈整台设备（逐路 05）"""
        dev = self.tcp_coil_dev(device)
        if dev is None:
            raise ValueError('没有这台 TCP 线圈设备：%s' % (device or '-'))
        with self.lock:
            r = tcp_coil.write_all(dev, on, self._tcp_timeout())
            self._record('全开' if on else '全关', dev['display_name'],
                         'TCP 逐路 05', True, r.get('tx', ''), r.get('rx', ''))
            st = self._read_tcp_coil(dev)
            self.state.setdefault('tcp_do', {})[dev['device_name']] = st
            return r

    def _ensure_enable_tcp(self, dev):
        """TCP 灯带的总开关：写颜色前先补一帧 enable（同串口 _ensure_enable 的语义）"""
        en_reg = dev.get('enable_reg')
        if en_reg is None:
            return
        name = dev['device_name']
        always = dev.get('enable_always', True)
        if self._enabled.get(name) and not always:
            return
        value = dev.get('enable_value', 1)
        tx, rx = self._tcp_write(dev, 'register', int(en_reg), int(value))
        already = self._enabled.get(name)
        self._enabled[name] = True
        self.state['enables'] = dict(self._enabled)
        if not already:
            self._record('总开关', dev['display_name'],
                         '已打开总开关 reg%d = %d（TCP）' % (int(en_reg), int(value)),
                         True, tx, rx)

    # ========================================================= 采集
    def _blank_do(self):
        dev = self.controller_dev()
        if not dev:
            return []
        return [{'ch': i, 'name': dev['display_names'][i]
                 if i < len(dev['display_names']) else 'DO%d' % i,
                 'on': False} for i in range(dev['reg_count'])]

    # ---------------------------------------------------- 快照持久化
    def _save_snapshot(self):
        """把最新一轮采集结果写盘，重启后可先展示上次数据"""
        snap = {
            'ts': self.state.get('ts', ''),
            'saved_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'sensors': self.state.get('sensors', []),
            'do': self.state.get('do', []),
            'status_frame': self.state.get('status_frame'),
            'stats': self.state.get('stats', {}),
            'enables': dict(self._enabled),
            'reg_values': {k: dict(v) for k, v in self._reg_values.items()},
            'alarm': dict(self._alarm),
        }
        try:
            tmp = self.cache_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, self.cache_path)
        except OSError:
            pass

    def _load_snapshot(self):
        """启动时读回上次的快照，作为初始状态展示"""
        if not os.path.exists(self.cache_path):
            return
        try:
            with open(self.cache_path, encoding='utf-8') as f:
                snap = json.load(f)
        except (OSError, ValueError):
            return
        base = self._blank_state()
        base.update({
            'ts': snap.get('ts', ''),
            'saved_at': snap.get('saved_at', ''),
            'sensors': snap.get('sensors', []),
            'do': snap.get('do') or base['do'],
            'status_frame': snap.get('status_frame'),
            'stats': snap.get('stats', {}),
            'enables': snap.get('enables', {}),
            'from_snapshot': True,
            'online': False,
            'ctrl_online': False,
            'error': '当前显示的是上次运行的最后数据（保存于 %s），等待新采集…'
                     % snap.get('saved_at', '未知时间'),
        })
        # 通道号统一成 int 键：JSON 读回来是字符串键，而 _remember_reg 写的是 int 键，
        # 两种键混在一起会让上报取到启动时的旧值（页面上却显示新值）
        self._reg_values = {}
        for dev, chans in (snap.get('reg_values') or {}).items():
            try:
                self._reg_values[dev] = {int(c): int(v) for c, v in (chans or {}).items()}
            except (TypeError, ValueError):
                continue
        base['reg_values'] = {k: dict(v) for k, v in self._reg_values.items()}
        # 上次运行若正处于告警状态，把告警标记和"识别前的快照"一起带回来，
        # 这样重启后下一个识别成功的人仍能按原状态恢复（而不是当成正常状态）
        alarm = snap.get('alarm') or {}
        if alarm.get('on'):
            self._alarm = {'on': True, 'reason': alarm.get('reason', ''),
                           'at': alarm.get('at', ''),
                           'snapshot': alarm.get('snapshot') or {}}
            base['alarm'] = self.alarm_view()
        self.state = base
        self._enabled.update(snap.get('enables') or {})

    def _rule_rows_state(self):
        """页面「联动规则」表要的一行摘要：哪条规则、启用没、当前是否已触发"""
        return [{'name': r['name'], 'enabled': r.get('enabled', True),
                 'active': self._rule_state.get(r['name'], {}).get('active', False)}
                for r in self.cfg.get('rules', [])]

    def _blank_state(self, error=''):
        do_list = self._blank_do()
        return {'ts': time.strftime('%H:%M:%S'), 'online': False,
                'ctrl_online': False, 'error': error, 'sensors': [],
                'do': do_list, 'tcp_do': {}, 'status_frame': None, 'stats': {},
                'enables': dict(self._enabled),
                'auto_control': bool(self.cfg.get('auto_control', True)),
                'sensor_auto': dict(self.cfg.get('sensor_auto') or {}),
                'rule_chain_sensors': list(self.cfg.get('rule_chain_sensors') or []),
                'rules': self._rule_rows_state(),
                'reg_values': {k: dict(v) for k, v in self._reg_values.items()},
                'alarm': self.alarm_view(),
                'door': self._door_state(do_list),
                'from_snapshot': False, 'saved_at': ''}

    def _state_detail(self, bits):
        dev = self.controller_dev()
        names = dev['display_names'] if dev else []
        on = [names[i] for i, b in enumerate(bits) if b and i < len(names)]
        return '%s（运行中: %s）' % (
            ''.join('1' if b else '0' for b in bits), '、'.join(on) or '无')

    def _fill_values(self, item, d, raws):
        """原始寄存器值 →（可选 32 位合并）→ 换算填入 item['values']

        串口 / TCP 读到的 raws 都是 16 位整数列表，处理逻辑完全一样。
        """
        raws = list(raws or [])
        # 32 位数值：把两个 16 位寄存器拼成一个数
        if d.get('combine') and len(raws) >= 2:
            merged = []
            for k in range(0, len(raws) - 1, 2):
                if d['combine'] == 'hi_lo':
                    hi, lo = raws[k], raws[k + 1]
                else:
                    hi, lo = raws[k + 1], raws[k]
                merged.append((hi << 16) | lo)
            raws = merged
        for i, raw in enumerate(raws):
            key = d['telemetry_key'][i] if i < len(d['telemetry_key']) else 'v%d' % (i + 1)
            unit = d['units'][i] if i < len(d['units']) else ''
            item['values'].append({'ch': key, 'unit': unit, 'raw': raw,
                                   'value': round(raw / d['scale'], 1)})

    def poll_once(self):
        """对外入口：采集一轮。采集期间不触发 MQTT 推送（那轮结束统一推）"""
        self._mqtt_quiet = True
        try:
            return self._poll_once()
        finally:
            self._mqtt_quiet = False

    def _poll_once(self):
        with self.lock:
            self.reload_if_changed()
            devices = self.cfg['devices']
            has_serial = any(not self._is_tcp(d) for d in devices)
            has_tcp = any(self._is_tcp(d) for d in devices)
            # 有串口设备才开串口；纯 TCP 配置完全不碰 COM 口
            bus = self._ensure_bus() if has_serial else None
            if has_serial and bus is None and not has_tcp:
                self.state = self._blank_state(self.ser_error)
                return self.state

            sensors, error = [], ''
            bits = tx = rx = None
            ctl_ok = False
            # DO 状态只认"主控制器"那一台（controller_dev 的第一台可控线圈设备）。
            # 其余线圈设备（如 TCP 的灯1）不参与状态，否则它一读失败就会把
            # 主控制器刚读到的 bits 覆盖成 None —— 表现为"执行器全关、status_frame 为 null"。
            ctl_dev = self.controller_dev()
            ctl_name = ctl_dev['device_name'] if ctl_dev else None
            tcp_map = {}                      # TCP 线圈：独立链路，单独存一份状态
            if has_serial and bus is None:
                # 串口挂了但还有 TCP 设备：串口设备逐台报错，TCP 照常采
                error = self.ser_error or '串口未就绪'

            for d in devices:
                is_tcp = self._is_tcp(d)
                if d['type'] == 'coil':
                    if ctl_name and d['device_name'] != ctl_name:
                        # 非主控制器的 TCP 线圈：独立读，结果只进 tcp_map
                        if is_tcp:
                            tcp_map[d['device_name']] = self._read_tcp_coil(d)
                        continue              # 非主控制器：不影响 DO 状态
                    if is_tcp:
                        cbits, ctx, crx, cerr = self._tcp_read_coils(d)
                        if cbits is not None:
                            bits, tx, rx = cbits, ctx, crx
                            ctl_ok = True
                        else:
                            error = error or ('控制器无应答: %s' % (cerr or 'TCP 读取失败'))
                            if bits is None:      # 只在还没有有效读数时才清空
                                bits = None
                        continue
                    if bus is None:
                        bits = None
                        continue              # 串口已挂，error 上面记过了
                    try:
                        bits = bus.read_coils(d['slave_addr'], d['reg_addr'], d['reg_count'])
                        tx = bus.last_tx.hex(' ').upper()
                        rx = bus.last_frame.hex(' ').upper()
                        ctl_ok = True
                    except (ModbusError, serial.SerialException) as e:
                        error = error or ('控制器无应答: %s' % e)
                        bits = None
                        if isinstance(e, serial.SerialException):
                            self._close_bus()        # 串口异常：丢掉句柄，下一轮重开
                    continue

                if not d.get('readable', True):          # 该设备不支持回读
                    # 可控设备不用在"传感器数据"里重复占一张卡，控制区已经能看能调
                    if d.get('controllable'):
                        continue
                    sensors.append({'key': d['device_name'], 'name': d['display_name'],
                                    'addr': d['slave_addr'], 'ok': True, 'error': '',
                                    'frame': '', 'values': [],
                                    'note': '该设备只支持写入，不支持回读',
                                    'proto': 'tcp' if is_tcp else 'serial',
                                    'endpoint': ('%s:%d' % self._tcp_params(d)[:2])
                                    if is_tcp else ''})
                    continue

                if is_tcp:
                    item = self._tcp_read_registers(d)
                    if not item['ok']:
                        error = error or item['error']
                    sensors.append(item)
                    continue

                item = {'key': d['device_name'], 'name': d['display_name'],
                        'addr': d['slave_addr'], 'ok': False, 'error': '',
                        'frame': '', 'values': [], 'note': '',
                        'proto': 'serial', 'endpoint': ''}
                if bus is None:
                    item['error'] = self.ser_error or '串口未就绪'
                    sensors.append(item)
                    continue              # 串口已挂，error 上面记过了
                try:
                    if 4 in d['func_code']:
                        raws = bus.read_input_registers(d['slave_addr'], d['reg_addr'],
                                                        d['reg_count'])
                    else:
                        raws = bus.read_registers(d['slave_addr'], d['reg_addr'],
                                                  d['reg_count'])
                    item['frame'] = bus.last_frame.hex(' ').upper()
                    item['ok'] = True
                    self._fill_values(item, d, raws)
                except (ModbusError, serial.SerialException) as e:
                    item['error'] = str(e)
                    error = error or str(e)
                    if isinstance(e, serial.SerialException):
                        self._close_bus()            # 串口异常：丢掉句柄，下一轮重开
                sensors.append(item)

            # 状态报文：变化 → 立刻重读一次；否则按心跳记录
            if ctl_ok and bits is not None:
                if self._prev_bits is not None and list(bits) != list(self._prev_bits) \
                        and self.cfg['status']['log_on_change']:
                    ctl_dev = self.controller_dev()
                    if ctl_dev is not None and not self._is_tcp(ctl_dev) \
                            and bus is not None:
                        try:                              # 用户要求：变化后立即重读（串口）
                            bits = bus.read_coils(ctl_dev['slave_addr'],
                                                  ctl_dev['reg_addr'],
                                                  ctl_dev['reg_count'])
                            tx = bus.last_tx.hex(' ').upper()
                            rx = bus.last_frame.hex(' ').upper()
                        except Exception:
                            pass
                    # TCP 控制器：本轮读到的就是实时值，直接记录即可
                    self._record('状态变化', '控制器状态报文',
                                 self._state_detail(bits), True, tx, rx)
                    self._last_state_log = time.time()
                elif self._prev_bits is None:
                    self._record('状态巡检', '控制器状态报文',
                                 self._state_detail(bits), True, tx, rx)
                    self._last_state_log = time.time()
                elif time.time() - self._last_state_log >= self.cfg['status']['heartbeat_seconds']:
                    self._record('状态巡检', '控制器状态报文',
                                 self._state_detail(bits), True, tx, rx)
                    self._last_state_log = time.time()
                self._prev_bits = list(bits)

            # ---------- 联动规则评估 ----------
            sensor_map = {}
            for it in sensors:
                if it.get('ok') and it.get('values'):
                    sensor_map[it['key']] = {v['ch']: v['value'] for v in it['values']}
            acted = 0
            if self.cfg.get('rules') and self.cfg.get('auto_control', True):
                rules_to_run = self._rules_to_run()
                if rules_to_run:
                    acted = R.evaluate(rules_to_run, sensor_map, self._rule_state,
                                       time.time(), self._apply_rule_action, self._log_rule,
                                       get_state=self._rule_target_state)
                if acted:                      # 规则动过 DO，重读一次状态
                    ctl = self.controller_dev()
                    if ctl:
                        try:
                            if self._is_tcp(ctl):
                                b2, _, _, _ = self._tcp_read_coils(ctl)
                                if b2 is not None:
                                    bits = b2
                            elif bus is not None:
                                bits = bus.read_coils(ctl['slave_addr'], ctl['reg_addr'],
                                                      ctl['reg_count'])
                        except Exception:
                            pass

            # 主控制器本身如果是 TCP（纯 TCP 配置），也把它放进 tcp_map 供 TCP 页显示
            if ctl_dev and ctl_name and self._is_tcp(ctl_dev):
                tcp_map[ctl_name] = tcp_coil.state(
                    ctl_dev, bits, '' if bits is not None else (error or '读取失败'),
                    tx or '', rx or '')

            do_list = self._blank_do()
            if bits is not None:
                for i, item in enumerate(do_list):
                    bit = bool(bits[i]) if i < len(bits) else False
                    item['on'] = self._door_logical(bit) if self._is_door_ch(i) else bit

            self.rounds += 1
            if ctl_ok and all(x['ok'] for x in sensors):
                self.ok_rounds += 1

            self.state = {
                'ts': time.strftime('%H:%M:%S'),
                'online': ctl_ok or any(x['ok'] for x in sensors),
                'ctrl_online': ctl_ok,
                'error': error,
                'sensors': sensors,
                'do': do_list,
                'tcp_do': tcp_map,
                'status_frame': {'ts': time.strftime('%H:%M:%S'), 'tx': tx, 'rx': rx,
                                 'bits': [1 if b else 0 for b in bits]} if bits is not None else None,
                'stats': {'rounds': self.rounds, 'ok_rounds': self.ok_rounds,
                          # 串口统计（纯 TCP 配置没有串口，显示 0；TCP 收发量暂不进统计）
                          'tx': bus.tx if bus else 0, 'rx': bus.rx if bus else 0,
                          'stale': bus.stale if bus else 0,
                          'crc_err': bus.crc_err if bus else 0},
                'enables': dict(self._enabled),
                # 页面靠这两个键刷新「自动控制：开/关」和规则表的「已触发/待触发」；
                # 少了它们，前端拿到 undefined 会永远当成"自动控制=开"、规则状态也不再更新
                'auto_control': bool(self.cfg.get('auto_control', True)),
                'sensor_auto': dict(self.cfg.get('sensor_auto') or {}),
                'rule_chain_sensors': list(self.cfg.get('rule_chain_sensors') or []),
                'rules': self._rule_rows_state(),
                'reg_values': {k: dict(v) for k, v in self._reg_values.items()},
                'alarm': self.alarm_view(),
                'door': self._door_state(do_list),
                'from_snapshot': False,
                'saved_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            }
            self._save_snapshot()
            return self.state

    # ========================================================= 门锁
    def door_cfg(self):
        """门锁配置；没开（或没配）返回 None"""
        d = self.cfg.get('door') or {}
        return d if d.get('enabled') else None

    def door_channel(self):
        d = self.door_cfg()
        return int(d['channel']) if d else None

    def _is_door_ch(self, ch):
        d = self.door_cfg()
        return d is not None and int(ch) == int(d['channel'])

    def _door_wire(self, on):
        """逻辑值（True=开锁）→ 实际写进线圈的值（invert 时取反）"""
        d = self.door_cfg() or {}
        return (not bool(on)) if d.get('invert') else bool(on)

    def _door_logical(self, bit):
        """线圈回读值 → 逻辑值（True=已开锁）"""
        d = self.door_cfg() or {}
        return (not bool(bit)) if d.get('invert') else bool(bit)

    def _door_state(self, do_list=None):
        """给网页用的门锁状态（含自动上锁倒计时）"""
        d = self.door_cfg()
        if not d:
            return {'enabled': False}
        ch = int(d['channel'])
        items = do_list if do_list is not None else (self.state.get('do') or [])
        on = False
        for it in items:
            if it.get('ch') == ch:
                on = bool(it.get('on'))
                break
        dev = self.controller_dev()
        names = (dev or {}).get('display_names') or []
        return {'enabled': True, 'channel': ch, 'on': on,
                'remain': max(0, int(round(self._door_until - time.time()))) if on else 0,
                'invert': bool(d.get('invert')),
                'pulse_seconds': float(d.get('pulse_seconds', 5)),
                'verify_window': int(d.get('verify_window', 30)),
                'name': names[ch] if ch < len(names) else '门锁'}

    def _door_after_write(self, ch, on):
        """门锁通道写完：开 → 重新起自动上锁定时器；关 → 取消"""
        if not self._is_door_ch(ch):
            return
        d = self.door_cfg() or {}
        if self._door_timer is not None:
            self._door_timer.cancel()
            self._door_timer = None
        if on:
            secs = float(d.get('pulse_seconds', 5))
            self._door_until = time.time() + secs
            t = threading.Timer(secs, self._door_auto_lock)
            t.daemon = True
            self._door_timer = t
            t.start()
        else:
            self._door_until = 0.0

    def _door_auto_lock(self):
        """定时器回调：直接写线圈上锁（不走 set_do，避免再排一次定时器）"""
        ch = self.door_channel()
        dev = self.controller_dev()
        if ch is None or dev is None:
            return
        try:
            with self.lock:
                if self._is_tcp(dev):
                    tx, rx = self._tcp_write(dev, 'coil', dev['reg_addr'] + ch,
                                             1 if self._door_wire(False) else 0)
                    bits, _, _, _ = self._tcp_read_coils(dev)
                else:
                    bus = self._ensure_bus()
                    if bus is None:
                        raise RuntimeError(self.ser_error or '串口未就绪')
                    bus.write_coil(dev['slave_addr'], dev['reg_addr'] + ch,
                                   self._door_wire(False))
                    tx = bus.last_tx.hex(' ').upper()
                    rx = bus.last_frame.hex(' ').upper()
                    bits = bus.read_coils(dev['slave_addr'], dev['reg_addr'],
                                          dev['reg_count'])
                if bits:
                    for i, item in enumerate(self.state.get('do', [])):
                        bit = bool(bits[i]) if i < len(bits) else False
                        item['on'] = self._door_logical(bit) if self._is_door_ch(i) else bit
                    self._prev_bits = list(bits)
                self._door_until = 0.0
                self._door_timer = None
                self.state['door'] = self._door_state()
                self.state['ts'] = time.strftime('%H:%M:%S')
                self._record('自动上锁', '门锁', '开锁时间到，已自动上锁', True, tx, rx)
        except Exception as e:
            self._record('自动上锁', '门锁', '失败: %s' % e, False)

    def open_door(self, source='手动'):
        """开锁（pulse_seconds 秒后自动上锁）。权限判断由调用方负责。"""
        d = self.door_cfg()
        if not d:
            raise RuntimeError('配置里没有启用门锁')
        self._record('开锁请求', '门锁', '来源：%s' % source)
        self.set_do(int(d['channel']), True)
        return {'ok': True, 'channel': int(d['channel']), 'on': True,
                'pulse_seconds': float(d.get('pulse_seconds', 5)),
                'until': self._door_until, 'source': source}

    def lock_door(self):
        """立即上锁"""
        d = self.door_cfg()
        if not d:
            raise RuntimeError('配置里没有启用门锁')
        self.set_do(int(d['channel']), False)
        return {'ok': True, 'channel': int(d['channel']), 'on': False}

    # ========================================================= 控制
    @_push_on_change
    def set_do(self, ch, on):
        dev = self.controller_dev()
        if dev is None:
            raise RuntimeError('配置里没有可控设备')
        ch = int(ch)
        if not 0 <= ch < dev['reg_count']:
            raise ValueError('通道越界: %d（范围 0~%d）' % (ch, dev['reg_count'] - 1))
        name = dev['display_names'][ch] if ch < len(dev['display_names']) else 'DO%d' % ch
        is_door = self._is_door_ch(ch)
        wire = self._door_wire(on) if is_door else bool(on)
        action = ('开锁' if on else '上锁') if is_door else ('开启' if on else '关闭')
        with self.lock:
            if self._is_tcp(dev):
                return self._set_do_tcp(dev, ch, on, action, name)
            bus = self._ensure_bus()
            if bus is None:
                self._record(action, name, '串口未就绪: %s' % self.ser_error, False)
                raise RuntimeError(self.ser_error or '串口未就绪')
            try:
                bus.write_coil(dev['slave_addr'], dev['reg_addr'] + ch, wire)
                tx = bus.last_tx.hex(' ').upper()
                rx = bus.last_frame.hex(' ').upper()
                bits = bus.read_coils(dev['slave_addr'], dev['reg_addr'], dev['reg_count'])
                self._prev_bits = list(bits)
                self._last_state_log = time.time()
                for i, item in enumerate(self.state.get('do', [])):
                    bit = bool(bits[i]) if i < len(bits) else False
                    item['on'] = self._door_logical(bit) if self._is_door_ch(i) else bit
                self.state['ts'] = time.strftime('%H:%M:%S')
                on_now = self._door_logical(bits[ch]) if (is_door and ch < len(bits)) \
                    else (bool(bits[ch]) if ch < len(bits) else None)
                self.state['door'] = self._door_state()
                self._target_source['coil:%d' % ch] = 'manual'   # 人工接管
                key = dev['telemetry_key'][ch] if ch < len(dev['telemetry_key']) \
                    else 'ch%d' % ch
                if on_now is None:
                    detail = '已下发（回读失败）'
                else:
                    detail = '回读 %s = %s' % (
                        key, ('开锁' if on_now else '上锁') if is_door
                        else ('开' if on_now else '关'))
                self._record(action, name, detail, True, tx, rx)
                self._door_after_write(ch, bool(on_now) if on_now is not None else bool(on))
                return {'ch': ch, 'on': on_now}
            except Exception as e:
                self._record(action, name, '失败: %s' % e, False)
                raise

    def _set_do_tcp(self, dev, ch, on, action, name):
        """TCP 线圈设备单路开关（05 写 + 01 回读）"""
        is_door = self._is_door_ch(ch)
        wire = self._door_wire(on) if is_door else bool(on)
        try:
            tx, rx = self._tcp_write(dev, 'coil', dev['reg_addr'] + ch,
                                     1 if wire else 0)
            bits, _, _, cerr = self._tcp_read_coils(dev)
            if bits is not None:
                self._prev_bits = list(bits)
                self._last_state_log = time.time()
                for i, item in enumerate(self.state.get('do', [])):
                    bit = bool(bits[i]) if i < len(bits) else False
                    item['on'] = self._door_logical(bit) if self._is_door_ch(i) else bit
                self.state['ts'] = time.strftime('%H:%M:%S')
                on_now = self._door_logical(bits[ch]) if (is_door and ch < len(bits)) \
                    else (bool(bits[ch]) if ch < len(bits) else None)
                self.state['door'] = self._door_state()
            else:
                on_now = None
            self._target_source['coil:%d' % ch] = 'manual'   # 人工接管
            key = dev['telemetry_key'][ch] if ch < len(dev['telemetry_key']) \
                else 'ch%d' % ch
            if on_now is None:
                detail = '已下发（回读失败: %s）' % cerr
            else:
                detail = '回读 %s = %s（TCP）' % (
                    key, ('开锁' if on_now else '上锁') if is_door
                    else ('开' if on_now else '关'))
            self._record(action, name, detail, True, tx, rx)
            self._door_after_write(ch, bool(on_now) if on_now is not None else bool(on))
            return {'ch': ch, 'on': on_now}
        except Exception as e:
            self._record(action, name, '失败: %s' % e, False)
            raise

    @_push_on_change
    def set_all(self, on):
        dev = self.controller_dev()
        if dev is None:
            raise RuntimeError('配置里没有可控设备')
        on = bool(on)
        action = '一键全开' if on else '一键全关'
        with self.lock:
            if self._is_tcp(dev):
                return self._set_all_tcp(dev, on, action)
            bus = self._ensure_bus()
            if bus is None:
                self._record(action, '全部执行器', '串口未就绪: %s' % self.ser_error, False)
                raise RuntimeError(self.ser_error or '串口未就绪')
            mode = '0F 批量写'
            try:
                # 门锁那一路上电平时可能要反相，不能直接用 [on] * reg_count
                wr = [self._door_wire(on) if self._is_door_ch(c) else on
                      for c in range(dev['reg_count'])]
                try:
                    bus.write_coils(dev['slave_addr'], dev['reg_addr'], wr)
                except Exception:
                    mode = '逐个写(降级)'
                    for c, v in enumerate(wr):
                        bus.write_coil(dev['slave_addr'], dev['reg_addr'] + c, v)
                tx = bus.last_tx.hex(' ').upper()
                rx = bus.last_frame.hex(' ').upper()
                bits = bus.read_coils(dev['slave_addr'], dev['reg_addr'], dev['reg_count'])
                self._prev_bits = list(bits)
                self._last_state_log = time.time()
                states = {}
                for i, item in enumerate(self.state.get('do', [])):
                    bit = bool(bits[i]) if i < len(bits) else False
                    item['on'] = self._door_logical(bit) if self._is_door_ch(i) else bit
                    states[item['name']] = item['on']
                for c in range(dev['reg_count']):
                    self._target_source['coil:%d' % c] = 'manual'   # 人工接管
                self.state['ts'] = time.strftime('%H:%M:%S')
                self.state['door'] = self._door_state()
                hit = sum(1 for v in states.values() if v == on)
                self._record(action, '全部执行器',
                             '%d/%d 路已%s（%s）' % (hit, len(states),
                                                    '开启' if on else '关闭', mode),
                             True, tx, rx)
                if self.door_cfg():
                    self._door_after_write(self.door_channel(), on)
                return {'on': on, 'mode': mode, 'states': states}
            except Exception as e:
                self._record(action, '全部执行器', '失败: %s' % e, False)
                raise

    def _set_all_tcp(self, dev, on, action):
        """TCP 线圈设备一键全开/全关（05 逐路写，写完全量回读）"""
        mode = 'TCP 逐路写'
        try:
            tx = rx = ''
            for c in range(dev['reg_count']):
                wire = self._door_wire(on) if self._is_door_ch(c) else on
                tx, rx = self._tcp_write(dev, 'coil', dev['reg_addr'] + c,
                                         1 if wire else 0)
            bits, _, _, cerr = self._tcp_read_coils(dev)
            if bits is not None:
                self._prev_bits = list(bits)
                self._last_state_log = time.time()
            states = {}
            for i, item in enumerate(self.state.get('do', [])):
                bit = bool(bits[i]) if bits is not None and i < len(bits) else False
                item['on'] = self._door_logical(bit) if self._is_door_ch(i) else bit
                states[item['name']] = item['on']
            for c in range(dev['reg_count']):
                self._target_source['coil:%d' % c] = 'manual'   # 人工接管
            self.state['ts'] = time.strftime('%H:%M:%S')
            self.state['door'] = self._door_state()
            if self.door_cfg():
                self._door_after_write(self.door_channel(), on)
            if bits is None:
                self._record(action, '全部执行器',
                             '已下发（回读失败: %s）' % cerr, True, tx, rx)
            else:
                hit = sum(1 for v in states.values() if v == on)
                self._record(action, '全部执行器',
                             '%d/%d 路已%s（%s）' % (hit, len(states),
                                                    '开启' if on else '关闭', mode),
                             True, tx, rx)
            return {'on': on, 'mode': mode, 'states': states}
        except Exception as e:
            self._record(action, '全部执行器', '失败: %s' % e, False)
            raise

    @_push_on_change
    def set_register(self, device_name, value, channel=0):
        """寄存器型设备写数值（功能码 06）

        多通道设备（灯带这类）：channel 指定第几个通道，
        实际写寄存器地址 = reg_addr + channel，范围和通道名都用配置里的。
        """
        dev = None
        for d in self.cfg['devices']:
            if d['device_name'] == device_name:
                dev = d
                break
        if dev is None:
            raise ValueError('找不到设备：%s' % device_name)
        if dev['type'] != 'register' or not dev.get('controllable'):
            raise ValueError('设备 %s 不是可写的寄存器型设备' % device_name)
        try:
            ch = int(channel)
        except (TypeError, ValueError):
            raise ValueError('channel 必须是整数')
        if not 0 <= ch < dev['reg_count']:
            raise ValueError('通道越界：%d（范围 0~%d）' % (ch, dev['reg_count'] - 1))
        try:
            val = int(value)
        except (TypeError, ValueError):
            raise ValueError('写入值必须是整数（当前 %r）' % (value,))
        lo, hi = dev.get('write_range', [0, 65535])
        if not lo <= val <= hi:
            raise ValueError('写入值超出范围 %d~%d（当前 %d）' % (lo, hi, val))

        chans = dev.get('write_channels') or [dev['display_name']]
        ch_name = chans[ch] if ch < len(chans) else '通道%d' % (ch + 1)
        reg = dev['reg_addr'] + ch
        with self.lock:
            if self._is_tcp(dev):
                try:
                    # 有总开关的设备（灯带）：先确保总开关已打开
                    self._ensure_enable_tcp(dev)
                    tx, rx = self._tcp_write(dev, 'register', reg, val)
                    self._record('写寄存器', '%s-%s' % (dev['display_name'], ch_name),
                                 '写寄存器 %d = %d（TCP %s:%d）'
                                 % (reg, val, self._tcp_params(dev)[0],
                                    self._tcp_params(dev)[1]), True, tx, rx)
                    self._remember_reg(device_name, ch, val)
                    self._target_source['reg:%s:%d' % (device_name, ch)] = 'manual'  # 人工接管
                    return {'device': device_name, 'channel': ch, 'channel_name': ch_name,
                            'reg': reg, 'value': val}
                except Exception as e:
                    self._record('写寄存器', '%s-%s' % (dev['display_name'], ch_name),
                                 '失败: %s' % e, False)
                    raise
            bus = self._ensure_bus()
            if bus is None:
                self._record('写寄存器', '%s-%s' % (dev['display_name'], ch_name),
                             '串口未就绪: %s' % self.ser_error, False)
                raise RuntimeError(self.ser_error or '串口未就绪')
            try:
                # 有总开关的设备（灯带 reg5）：先确保总开关已打开
                self._ensure_enable(bus, dev)
                bus.write_register(dev['slave_addr'], reg, val)
                tx = bus.last_tx.hex(' ').upper()
                rx = bus.last_frame.hex(' ').upper()
                self._record('写寄存器', '%s-%s' % (dev['display_name'], ch_name),
                             '写寄存器 %d = %d' % (reg, val), True, tx, rx)
                self._remember_reg(device_name, ch, val)
                self._target_source['reg:%s:%d' % (device_name, ch)] = 'manual'  # 人工接管
                return {'device': device_name, 'channel': ch, 'channel_name': ch_name,
                        'reg': reg, 'value': val}
            except Exception as e:
                self._record('写寄存器', '%s-%s' % (dev['display_name'], ch_name),
                             '失败: %s' % e, False)
                raise

    def _remember_reg(self, device_name, ch, val):
        """记住寄存器型设备某通道最后写入的值（灯带不可回读，页面靠它显示）

        值真正变化时立刻推一次 MQTT，不用等下一个采集周期。
        """
        old = (self._reg_values.get(device_name) or {}).get(int(ch))
        self._reg_values.setdefault(device_name, {})[int(ch)] = int(val)
        if isinstance(getattr(self, 'state', None), dict):
            self.state['reg_values'] = {k: dict(v) for k, v in self._reg_values.items()}
        if old != int(val):
            self._mqtt_publish_soon(0.2)   # 记忆一变就刷新 TB

    def _ensure_enable(self, bus, dev):
        """设备带总开关寄存器时，上色前把总开关打开

        - enable_always=True（默认）：每次上色前都补发一次总开关指令。
          因为仿真重启 / 重开"模拟实验"会把设备状态复位，程序感知不到；
          补发一帧代价极小，但不会出现"明明写了颜色却不亮"。
        - enable_always=False：本程序会话内只在第一次上色时写一次。
        """
        en_reg = dev.get('enable_reg')
        if en_reg is None:
            return
        name = dev['device_name']
        always = dev.get('enable_always', True)
        if self._enabled.get(name) and not always:
            return
        value = dev.get('enable_value', 1)
        bus.write_register(dev['slave_addr'], en_reg, value)
        already = self._enabled.get(name)
        self._enabled[name] = True
        self.state['enables'] = dict(self._enabled)
        if not already:                     # 只在第一次记日志，避免刷屏
            self._record('总开关', dev['display_name'],
                         '已打开总开关 reg%d = %d' % (en_reg, value),
                         True, bus.last_tx.hex(' ').upper(),
                         bus.last_frame.hex(' ').upper())

    @_push_on_change
    def set_enable(self, device_name, on):
        """手动开关某个设备的总开关（灯带的 reg5 总开关）"""
        dev = None
        for d in self.cfg['devices']:
            if d['device_name'] == device_name:
                dev = d
                break
        if dev is None:
            raise ValueError('找不到设备：%s' % device_name)
        en_reg = dev.get('enable_reg')
        if en_reg is None:
            raise ValueError('设备 %s 没有配置总开关寄存器' % device_name)
        on = bool(on)
        value = dev.get('enable_value', 1) if on else 0
        with self.lock:
            if self._is_tcp(dev):
                tx, rx = self._tcp_write(dev, 'register', int(en_reg), int(value))
                self._enabled[device_name] = on
                self.state['enables'] = dict(self._enabled)
                self._record('总开关', dev['display_name'],
                             '总开关%s（reg%d = %d，TCP）'
                             % ('打开' if on else '关闭', en_reg, value),
                             True, tx, rx)
                return {'device': device_name, 'on': on, 'reg': en_reg, 'value': value}
            bus = self._ensure_bus()
            if bus is None:
                self._record('总开关', dev['display_name'],
                             '串口未就绪: %s' % self.ser_error, False)
                raise RuntimeError(self.ser_error or '串口未就绪')
            bus.write_register(dev['slave_addr'], en_reg, value)
            self._enabled[device_name] = on
            self.state['enables'] = dict(self._enabled)
            self._record('总开关', dev['display_name'],
                         '总开关%s（reg%d = %d）' % ('打开' if on else '关闭', en_reg, value),
                         True, bus.last_tx.hex(' ').upper(),
                         bus.last_frame.hex(' ').upper())
            return {'device': device_name, 'on': on, 'reg': en_reg, 'value': value}

    @_push_on_change
    def set_register_all(self, device_name, value):
        """把某个寄存器型设备的所有通道都写成同一个值（全亮/全灭）"""
        dev = None
        for d in self.cfg['devices']:
            if d['device_name'] == device_name:
                dev = d
                break
        if dev is None:
            raise ValueError('找不到设备：%s' % device_name)
        done, failed = 0, []
        for ch in range(dev['reg_count']):
            try:
                self.set_register(device_name, value, ch)
                done += 1
            except Exception as e:
                failed.append('%d(%s)' % (ch, e))
        return {'device': device_name, 'value': int(value),
                'ok_channels': done, 'failed': failed}

    # ========================================================= 人脸告警
    # 检测到画面里有脸、但不在人脸库 → 先记下"识别前"的原始状态，
    # 再把 4 路警报灯 + 灯带全部打开；下一位识别成功后按快照恢复原样。
    ALARM_DO = (0, 1, 2, 6)        # 氮 / 磷 / 钾 / 温湿度 报警灯
    ALARM_LIGHT = 'light_strip'    # 灯带
    ALARM_LIGHT_VALUE = 255        # 全亮

    def alarm_view(self):
        """告警状态摘要（给网页 / 快照用，不含快照明细）"""
        return {'on': bool(self._alarm.get('on')),
                'reason': self._alarm.get('reason', ''),
                'at': self._alarm.get('at', '')}

    def enter_alarm(self, reason='检测到未录入的人脸'):
        """进入告警：快照 → 警报灯全开 + 灯带全亮"""
        if self._alarm.get('on'):
            return self.alarm_view()
        snap_do = {}
        for item in self.state.get('do') or []:
            try:
                snap_do[int(item['ch'])] = bool(item.get('on'))
            except (KeyError, TypeError, ValueError):
                continue
        snap_reg = {}
        for ch, val in (self._reg_values.get(self.ALARM_LIGHT) or {}).items():
            try:
                snap_reg[int(ch)] = int(val)
            except (TypeError, ValueError):
                continue
        self._alarm = {
            'on': True, 'reason': str(reason),
            'at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'snapshot': {'do': snap_do, 'light_strip': snap_reg,
                         'enable': bool(self._enabled.get(self.ALARM_LIGHT))},
        }
        if isinstance(getattr(self, 'state', None), dict):
            self.state['alarm'] = self.alarm_view()

        failed = []
        for ch in self.ALARM_DO:
            try:
                self.set_do(ch, True)
            except Exception as e:
                failed.append('DO%d(%s)' % (ch, e))
        reg = self._reg_dev(self.ALARM_LIGHT)
        if reg is None:
            failed.append('配置里没有灯带设备')
        else:
            for ch in range(reg['reg_count']):
                try:
                    self.set_register(self.ALARM_LIGHT, self.ALARM_LIGHT_VALUE, ch)
                except Exception as e:
                    failed.append('灯带%d(%s)' % (ch, e))
        self._record('人脸告警', '全部警报灯 + 灯带',
                     '%s，已全部打开%s'
                     % (reason, '；失败: ' + ', '.join(failed) if failed else ''),
                     not failed)
        self._save_snapshot()
        return self.alarm_view()

    def exit_alarm(self):
        """解除告警：按识别前的快照恢复 DO 与灯带"""
        if not self._alarm.get('on'):
            return self.alarm_view()
        snap = self._alarm.get('snapshot') or {}
        self._alarm = {'on': False, 'reason': '', 'at': '', 'snapshot': {}}
        if isinstance(getattr(self, 'state', None), dict):
            self.state['alarm'] = self.alarm_view()

        failed = []
        for ch, on in (snap.get('do') or {}).items():
            try:
                self.set_do(int(ch), bool(on))
            except Exception as e:
                failed.append('DO%s(%s)' % (ch, e))
        for ch, val in (snap.get('light_strip') or {}).items():
            try:
                self.set_register(self.ALARM_LIGHT, int(val), int(ch))
            except Exception as e:
                failed.append('灯带%s(%s)' % (ch, e))
        if snap.get('enable') is False and self._reg_dev(self.ALARM_LIGHT):
            try:
                self.set_enable(self.ALARM_LIGHT, False)
            except Exception as e:
                failed.append('灯带总开关(%s)' % (e,))
        self._record('人脸告警', '全部警报灯 + 灯带',
                     '识别成功，已恢复识别前的状态%s'
                     % ('；失败: ' + ', '.join(failed) if failed else ''),
                     not failed)
        self._save_snapshot()
        return self.alarm_view()

    def _reg_dev(self, device_name):
        for d in self.reg_devices():
            if d['device_name'] == device_name:
                return d
        return None

    # ========================================================= 联动规则
    def _apply_rule_action(self, target, want, rule):
        """执行规则动作，返回 (ok, tx, rx, err)——串口 / TCP 目标都支持"""
        bus = self.bus
        try:
            if target['kind'] == 'coil':
                ctl = self.controller_dev()
                if ctl is None:
                    return False, '', '', '没有可控线圈设备'
                ch = int(target['channel'])
                coil = ctl['reg_addr'] + ch
                wire = self._door_wire(want) if self._is_door_ch(ch) else bool(want)
                if self._is_tcp(ctl):
                    tx, rx = self._tcp_write(ctl, 'coil', coil, 1 if wire else 0)
                    self._target_source[R._target_key(target)] = 'rule'
                    # 门锁：条件持续成立时每轮重置自动上锁定时器 → 门保持开；
                    # 规则释放时写 0 会取消定时器（救援场景）
                    self._door_after_write(ch, bool(want))
                    return True, tx, rx, ''
                if bus is None:
                    return False, '', '', '串口未就绪'
                bus.write_coil(ctl['slave_addr'], coil, wire)
                self._target_source[R._target_key(target)] = 'rule'
                self._door_after_write(ch, bool(want))
                return (True, bus.last_tx.hex(' ').upper(),
                        bus.last_frame.hex(' ').upper(), '')
            # register 目标（灯带这类）
            dev = None
            for d in self.cfg['devices']:
                if d['device_name'] == target.get('device'):
                    dev = d
                    break
            if dev is None:
                return False, '', '', '找不到设备 %s' % target.get('device')
            reg = dev['reg_addr'] + target['channel']
            if self._is_tcp(dev):
                if dev.get('enable_reg') is not None:      # 灯带这类要先使能
                    try:
                        tx, rx = self._tcp_write(dev, 'register',
                                                 int(dev['enable_reg']),
                                                 int(dev.get('enable_value', 255)))
                        self._enabled[dev['device_name']] = True
                    except Exception:
                        pass
                tx, rx = self._tcp_write(dev, 'register', reg, int(want))
                # 只写设备（灯带）自己不会回读，必须把值记下来
                self._remember_reg(dev['device_name'], target['channel'], int(want))
                self._target_source[R._target_key(target)] = 'rule'
                return True, tx, rx, ''
            if bus is None:
                return False, '', '', '串口未就绪'
            if dev.get('enable_reg') is not None:      # 灯带这类要先使能
                try:
                    bus.write_register(dev['slave_addr'], int(dev['enable_reg']),
                                       int(dev.get('enable_value', 255)))
                    self._enabled[dev['device_name']] = True
                except Exception:
                    pass
            bus.write_register(dev['slave_addr'], reg, int(want))
            # 只写设备（灯带）自己不会回读，必须把值记下来，页面滑块和
            # 规则的"期望 vs 实际"比对都靠它
            self._remember_reg(dev['device_name'], target['channel'], int(want))
            self._target_source[R._target_key(target)] = 'rule'
            return (True, bus.last_tx.hex(' ').upper(),
                    bus.last_frame.hex(' ').upper(), '')
        except Exception as e:
            return False, '', '', str(e)

    def _rule_target_state(self, target):
        """规则目标的当前状态（给引擎做"期望 vs 实际"比对）"""
        if target['kind'] == 'coil':
            for item in self.state.get('do', []):
                if item.get('ch') == target['channel']:
                    return bool(item.get('on'))
            return None
        vals = self._reg_values.get(target.get('device') or '', {})
        v = vals.get(target['channel'])
        return None if v is None else int(v)

    def _log_rule(self, name, detail, ok, tx, rx, errs):
        text = detail if ok else ('%s 执行失败：%s' % (detail, errs or '未知'))
        self._record('联动规则', name, text, ok, tx, rx)

    def toggle_rule(self, name, enabled):
        """网页上开关某条规则（写回 config.yaml）"""
        cfg = None
        for r in self.cfg.get('rules', []):
            if r['name'] == name:
                cfg = dict(self.cfg)
                break
        if cfg is None:
            raise ValueError('找不到规则：%s' % name)
        new_rules = []
        for r in self.cfg['rules']:
            item = {k: v for k, v in r.items()}
            if r['name'] == name:
                item['enabled'] = bool(enabled)
            new_rules.append(item)
        raw = {k: v for k, v in self.cfg.items()}
        raw['rules'] = new_rules
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
        self._record('规则开关', name, '已%s' % ('启用' if enabled else '停用'))
        return saved

    def _release_auto_targets(self, only_devices=None):
        """把"由规则下发过"的目标收回恢复态；被你手动动过的不动。

        用于关闭自动控制（总开关或某个传感器的独立开关）时"把账收回来"，
        免得执行器卡在规则最后下发的状态上一直开着。

        only_devices: 只处理这些传感器名下的规则（None = 全部规则）
        返回 (成功个数, 失败说明列表)
        """
        done, failed = 0, []
        with self.lock:
            bus = self._ensure_bus()
            if bus is None:
                return 0, ['串口未就绪：%s' % (self.ser_error or '未知')]
            for r in (self.cfg.get('rules') or []):
                if only_devices is not None:
                    if self._rule_source_device(r) not in only_devices:
                        continue
                targets = ([r.get('target')] if r.get('mode') == 'map'
                           else (r.get('targets') or []))
                for t in targets:
                    if not t:
                        continue
                    key = R._target_key(t)
                    if self._target_source.get(key) != 'rule':
                        continue                 # 手动动过 / 从没被规则写过 -> 不动它
                    want = R._target_want(t, False)      # 恢复态（线圈关 / 寄存器归零）
                    cur = self._rule_target_state(t)
                    if cur is not None:
                        same = (bool(cur) == bool(want)) if t.get('kind') == 'coil' \
                            else (int(cur) == int(want))
                        if same:
                            continue             # 已经是恢复态
                    ok, tx, rx, err = self._apply_rule_action(t, want, r)
                    if ok:
                        done += 1
                    else:
                        failed.append('%s（%s）' % (R._target_text(t, want), err))
        return done, failed

    def set_auto_control(self, enabled):
        """自动控制总开关（写回 config.yaml）

        ★ 关掉时会把"由规则下发过"的目标收回恢复态（手动动过的不动），
          免得执行器卡在规则最后下发的状态上。
        """
        raw = {k: v for k, v in self.cfg.items()}
        raw['auto_control'] = bool(enabled)
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
        self.state['auto_control'] = bool(enabled)
        detail = '已%s' % ('开启' if enabled else '关闭')
        failed = []
        if not enabled:                       # 关闭时清空规则激活状态
            self._rule_state.clear()
            self.state['rules'] = [{'name': r['name'], 'enabled': r.get('enabled', True),
                                    'active': False}
                                   for r in self.cfg.get('rules', [])]
            done, failed = self._release_auto_targets()
            detail += '；已把 %d 个自动控制的目标收回关闭' % done
            if failed:
                detail += '（%d 个没收回：%s）' % (len(failed), '；'.join(failed[:3]))
        self._record('自动控制', '总开关', detail, not failed)
        return bool(enabled)

    def sensor_names(self):
        """配置里的"传感器"（寄存器型、非灯具、可回读）"""
        return [d['device_name'] for d in self.cfg.get('devices', [])
                if d['type'] == 'register' and d['category'] != 'light'
                and d.get('readable', True)]

    def _rules_to_run(self):
        """这一轮真正要执行的规则

        两道闸：
          1. 顶层 auto_control 总开关（在 poll_once 里先判）
          2. sensor_auto[源传感器] —— 每个传感器页面上的独立开关，
             关掉就整组跳过（已经开着的执行器不会被强制关掉）
        """
        sensor_auto = self.cfg.get('sensor_auto') or {}
        out = []
        for r in (self.cfg.get('rules') or []):
            src = self._rule_source_device(r)
            if src and not sensor_auto.get(src, True):
                continue
            out.append(r)
        return out

    def set_sensor_auto(self, device_name, enabled):
        """某个传感器的独立自动控制开关（写回 config.yaml）

        关掉后，这个传感器名下的规则不再自动下发（_rules_to_run 会跳过它们），
        但不会去强制关掉执行器 —— 只"停手"，不"复位"。
        """
        sensor_auto = dict(self.cfg.get('sensor_auto') or {})
        if device_name not in sensor_auto:
            raise ValueError('不是传感器：%s' % device_name)
        sensor_auto[device_name] = bool(enabled)
        raw = {k: v for k, v in self.cfg.items()}
        raw['sensor_auto'] = sensor_auto
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
            self.state['sensor_auto'] = dict(saved.get('sensor_auto') or {})
        detail = '传感器独立开关已%s' % ('开启' if enabled else '关闭')
        failed = []
        if not enabled:
            with self.lock:
                for r in (self.cfg.get('rules') or []):
                    if self._rule_source_device(r) == device_name:
                        self._rule_state.pop(r['name'], None)
            done, failed = self._release_auto_targets(only_devices={device_name})
            detail += '；已把 %d 个自动控制的目标收回关闭' % done
            if failed:
                detail += '（%d 个没收回：%s）' % (len(failed), '；'.join(failed[:3]))
        self._record('自动控制', device_name, detail, not failed)
        return bool(enabled)

    def _rule_source_device(self, r):
        """一条规则属于哪个传感器"""
        if r.get('mode') == 'map':
            return str((r.get('source') or {}).get('device') or '')
        gs = r.get('groups') or []
        if not gs:
            return ''
        return str((gs[0].get('source') or {}).get('device') or '')

    def chain_sensors(self):
        return list(self.cfg.get('rule_chain_sensors') or [])

    def chain_add(self, device_name):
        """把某个传感器加进左侧「规则链」"""
        if device_name not in self.sensor_names():
            raise ValueError('不是传感器：%s' % device_name)
        chain = self.chain_sensors()
        if device_name in chain:
            raise ValueError('这个传感器已经在规则链里了')
        chain.append(device_name)
        return self._save_chain(chain, '加入规则链', device_name)

    def chain_remove(self, device_name):
        """把某个传感器移出左侧「规则链」（它下面还有规则就先拦住）"""
        chain = self.chain_sensors()
        if device_name not in chain:
            raise ValueError('这个传感器不在规则链里')
        left = [r['name'] for r in self.cfg.get('rules', [])
                if self._rule_source_device(r) == device_name]
        if left:
            raise ValueError('「%s」还有 %d 条规则（%s），先删掉规则才能移出'
                             % (device_name, len(left), '、'.join(left)))
        chain = [x for x in chain if x != device_name]
        return self._save_chain(chain, '移出规则链', device_name)

    def _save_chain(self, chain, action, device_name):
        raw = {k: v for k, v in self.cfg.items()}
        raw['rule_chain_sensors'] = chain
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
            self.state['rule_chain_sensors'] = list(saved.get('rule_chain_sensors') or [])
        self._record(action, device_name,
                     '规则链现有 %d 个传感器' % len(saved.get('rule_chain_sensors') or []))
        return list(saved.get('rule_chain_sensors') or [])

    def update_rules(self, items):
        """网页上改阈值/开关：只更新数值和启用状态，动作目标保持不变"""
        by_name = {i.get('name'): i for i in (items or [])}
        new_rules = []
        for r in self.cfg.get('rules', []):
            patch = by_name.get(r['name'])
            if patch is None:
                new_rules.append(r)
                continue
            if r.get('mode') == 'map':
                inp = patch.get('input') or r['input']
                outr = patch.get('output') or r['output']
                new_rules.append({
                    'name': r['name'], 'mode': 'map',
                    'created_at': r.get('created_at', ''),
                    'enabled': bool(patch.get('enabled', r.get('enabled', True))),
                    'source': r['source'],
                    'input': [float(inp[0]), float(inp[1])],
                    'output': [int(outr[0]), int(outr[1])],
                    'target': r['target'],
                    'cooldown': float(patch.get('cooldown', r.get('cooldown', 3))),
                    'change_threshold': int(patch.get('change_threshold',
                                                      r.get('change_threshold', 5))),
                })
                continue
            groups = []
            for g, pg in zip(r['groups'], patch.get('groups') or []):
                trig = g['trigger']
                rel = g.get('release')
                if isinstance(pg, dict):
                    t_patch = pg.get('trigger') or {}
                    if trig.get('op') in ('outside', 'inside'):
                        trig = {'op': trig['op'],
                                'lo': float(t_patch.get('lo', trig['lo'])),
                                'hi': float(t_patch.get('hi', trig['hi']))}
                    else:
                        trig = {'op': trig['op'],
                                'value': float(t_patch.get('value', trig['value']))}
                    if rel is not None:
                        r_patch = pg.get('release') or {}
                        if rel.get('op') in ('outside', 'inside'):
                            rel = {'op': rel['op'],
                                   'lo': float(r_patch.get('lo', rel['lo'])),
                                   'hi': float(r_patch.get('hi', rel['hi']))}
                        else:
                            rel = {'op': rel['op'],
                                   'value': float(r_patch.get('value', rel['value']))}
                groups.append({'source': g['source'], 'trigger': trig, 'release': rel})
            new_rules.append({'name': r['name'],
                              'created_at': r.get('created_at', ''),
                              'enabled': bool(patch.get('enabled', r.get('enabled', True))),
                              'groups': groups,
                              'min_interval': float(patch.get('min_interval', r.get('min_interval', 10))),
                              'targets': r['targets']})
        raw = {k: v for k, v in self.cfg.items()}
        raw['rules'] = new_rules
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
        self._record('规则设置', '联动规则', '阈值/开关已更新（共 %d 条）' % len(new_rules))
        return saved

    # ---------------------------------------------------- 规则增删
    def _key_device_map(self):
        """传感器字段 → 设备名（例如 temperature → soil_th）"""
        m = {}
        for d in self.cfg.get('devices', []):
            if d['type'] != 'register':
                continue
            for k in d.get('telemetry_key', []):
                m[k] = d['device_name']
        return m

    def _check_reg_channel_free(self, tgt, what):
        """同一个寄存器通道不许被"线性映射"和"阈值开关"同时占着

        映射型是连续值（比如 0~255 随光照变），阈值型是开关值（写满值/归零），
        两条规则抢同一个通道只会每轮互相覆盖，所以直接拦住。
        """
        if tgt.get('kind') != 'register':
            return
        dname = tgt.get('device')
        ch = int(tgt.get('channel'))
        for exist in self.cfg.get('rules', []):
            targets = ([exist.get('target')] if exist.get('mode') == 'map'
                       else (exist.get('targets') or []))
            for et in targets:
                if et.get('kind') != 'register':
                    continue
                if et.get('device') != dname or int(et.get('channel') or 0) != ch:
                    continue
                other = ('线性映射' if exist.get('mode') == 'map' else '阈值开关')
                if other == what:
                    continue            # 同类规则之间没问题（阈值之间靠仲裁）
                chans = []
                for d in self.cfg.get('devices', []):
                    if d['device_name'] == dname:
                        chans = d.get('write_channels') or []
                label = chans[ch] if ch < len(chans) else ('通道%d' % ch)
                raise ValueError('寄存器通道「%s %s」已经被%s规则「%s」占用了，'
                                 '同一通道不能混用映射和阈值（会互相覆盖）'
                                 % (dname, label, other, exist['name']))

    @staticmethod
    def _norm_cond(c, tag):
        """规范化网页传来的条件：单个值(> >= < <=) 或 区间(outside / inside)"""
        c = c or {}
        op = str(c.get('op') or '').strip()
        if op in ('outside', 'inside'):
            rng = c.get('range')
            if rng is None:
                rng = [c.get('lo'), c.get('hi')]
            try:
                lo, hi = float(rng[0]), float(rng[1])
            except (TypeError, ValueError, IndexError, KeyError):
                raise ValueError('%s条件：区间要写成 [下限, 上限]' % tag)
            if lo >= hi:
                raise ValueError('%s条件：区间下限必须小于上限' % tag)
            return {'op': op, 'lo': lo, 'hi': hi}
        if op not in ('>', '>=', '<', '<='):
            raise ValueError('%s条件只能是「高于 / 低于 / 区间」' % tag)
        try:
            v = float(c.get('value'))
        except (TypeError, ValueError):
            raise ValueError('%s条件缺少数值' % tag)
        return {'op': op, 'value': v}

    def _resolve_target(self, spec, tgt=None):
        """把网页提交的目标解析成规则里的 target，并返回一句人话描述"""
        tgt = tgt if tgt is not None else spec.get('target')
        if not tgt:
            # 老写法：只给 target_channel（只能打 DO）
            tgt = {'kind': 'coil', 'channel': spec.get('target_channel', -1)}
        kind = str(tgt.get('kind') or 'coil').lower()
        on = bool(tgt.get('on', spec.get('on', True)))

        if kind == 'coil':
            ctl = self.controller_dev()
            if ctl is None:
                raise ValueError('配置里没有可控 DO 设备')
            try:
                ch = int(tgt.get('channel'))
            except (TypeError, ValueError):
                raise ValueError('DO 通道号必须是整数')
            if not 0 <= ch < ctl['reg_count']:
                raise ValueError('DO 通道越界：%d（范围 0~%d）' % (ch, ctl['reg_count'] - 1))
            nm = ctl['display_names'][ch] if ch < len(ctl['display_names']) else 'DO%d' % ch
            return ({'kind': 'coil', 'channel': ch, 'on': on},
                    '%s %s' % ('打开' if on else '关闭', nm))

        if kind == 'register':
            dname = str(tgt.get('device') or '').strip()
            dev = next((d for d in self.cfg.get('devices', [])
                        if d['device_name'] == dname), None)
            if dev is None:
                raise ValueError('找不到目标设备：%s' % dname)
            if dev['type'] != 'register' or not dev.get('controllable'):
                raise ValueError('目标必须是可写的寄存器设备（灯带这类）')
            try:
                ch = int(tgt.get('channel'))
            except (TypeError, ValueError):
                raise ValueError('寄存器通道号必须是整数')
            if not 0 <= ch < dev['reg_count']:
                raise ValueError('寄存器通道越界：%d（范围 0~%d）'
                                 % (ch, dev['reg_count'] - 1))
            rng = dev.get('write_range') or [0, 65535]
            # 「打开」= 拉到该设备的最大值，「关闭」= 归零（灯带 255 / 0 最直观）
            value = int(rng[1] if on else rng[0])
            release_value = int(rng[0] if on else rng[1])
            chans = dev.get('write_channels') or []
            ch_name = chans[ch] if ch < len(chans) else '通道%d' % ch
            label = '%s %s' % (dev['display_name'], ch_name)
            return ({'kind': 'register', 'device': dname, 'channel': ch,
                     'value': value, 'release_value': release_value},
                    '%s %s = %d' % ('写', label, value))

        raise ValueError('目标类型只能是 coil（线圈）或 register（寄存器）')

    def add_rule(self, spec):
        """网页新增一条联动规则（阈值型 或 范围映射型）

        阈值型支持：
          * 条件：一条或多条，行间用 且(and) / 或(or)，每条可"取反(非)"
          * 字段：可以来自不同的传感器（第 3 题：多传感器组合条件）
          * 目标：一个或多个（线圈 DO / 寄存器灯带通道都要得）
          * 动作：打开 / 关闭（寄存器是 写满值 / 归零）
        """
        spec = spec or {}
        if str(spec.get('mode') or 'threshold').lower() == 'map':
            return self._add_map_rule(spec)

        kmap = self._key_device_map()

        # ---------- 条件（一条或多条） ----------
        raw_conds = spec.get('conditions')
        if not isinstance(raw_conds, list) or not raw_conds:
            raw_conds = [{'source_key': spec.get('source_key'),
                          'trigger': spec.get('trigger'),
                          'release': spec.get('release')}]
        groups = []
        for i, c in enumerate(raw_conds):
            if not isinstance(c, dict):
                raise ValueError('第 %d 个条件格式不对' % (i + 1))
            key = str(c.get('source_key') or '').strip()
            dev = kmap.get(key)
            if dev is None:
                raise ValueError('第 %d 个条件：不认识的传感器字段 %s' % (i + 1, key))
            trig = self._norm_cond(c.get('trigger'), '第 %d 个条件的触发' % (i + 1))
            rel = self._norm_cond(c.get('release'), '第 %d 个条件的解除' % (i + 1))
            join = str(c.get('join') or 'or').lower()
            if join not in ('and', 'or'):
                raise ValueError('条件之间的连接只能用 且(and) 或 或(or)')
            groups.append({'source': {'device': dev, 'keys': [key]},
                           'trigger': trig, 'release': rel,
                           'join': ('or' if i == 0 else join),
                           'neg': bool(c.get('neg', False))})

        # ---------- 目标（一个或多个） ----------
        raw_tgts = spec.get('targets')
        if not isinstance(raw_tgts, list) or not raw_tgts:
            raw_tgts = [spec.get('target') or
                        {'kind': 'coil', 'channel': spec.get('target_channel', -1)}]
        targets, texts, seen = [], [], set()
        for t in raw_tgts:
            if not isinstance(t, dict):
                raise ValueError('目标格式不对')
            obj, txt = self._resolve_target(spec, t)
            tk = R._target_key(obj)
            if tk in seen:
                raise ValueError('同一个目标重复选了两次：%s' % txt)
            seen.add(tk)
            self._check_reg_channel_free(obj, '阈值开关')
            targets.append(obj)
            texts.append(txt)

        # ---------- 名字 ----------
        first_key = str(raw_conds[0].get('source_key') or '').strip()
        name = str(spec.get('name') or '').strip()
        if not name:
            short = (targets[0].get('device') or ('DO%d' % targets[0].get('channel', 0)))
            name = '%s-%s联动' % (short, first_key)
        names = {r['name'] for r in self.cfg.get('rules', [])}
        if name in names:
            i = 2
            while '%s(%d)' % (name, i) in names:
                i += 1
            name = '%s(%d)' % (name, i)

        rule = {
            'name': name,
            'created_at': time.strftime('%Y-%m-%d %H:%M'),
            'enabled': True,
            'any': groups,
            'min_interval': float(spec.get('min_interval', 10)),
            'targets': targets,
        }
        raw = dict(self.cfg)
        raw['rules'] = list(self.cfg.get('rules', [])) + [rule]
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
        np_, nt_ = len(groups), len(targets)
        self._record('新增规则', name,
                     '%d 个条件 → %d 个目标（%s）' % (np_, nt_, '、'.join(texts)))
        return name

    def _add_map_rule(self, spec):
        """范围映射型规则：传感器范围线性映射成灯带通道输出"""
        key = str(spec.get('source_key') or '').strip()
        dev_src = self._key_device_map().get(key)
        if dev_src is None:
            raise ValueError('不认识的传感器字段：%s' % key)

        tgt = spec.get('target') or {}
        dname = str(tgt.get('device') or '').strip()
        dev = next((d for d in self.cfg.get('devices', [])
                    if d['device_name'] == dname), None)
        if dev is None:
            raise ValueError('找不到目标设备：%s' % dname)
        if dev['type'] != 'register' or not dev.get('controllable'):
            raise ValueError('映射目标必须是可写的寄存器设备（如灯带）')
        ch = int(tgt.get('channel', -1))
        if not 0 <= ch < dev['reg_count']:
            raise ValueError('通道越界：%d' % ch)

        inp = spec.get('input') or [0, 100]
        outr = spec.get('output') or [0, 255]
        in_lo, in_hi = float(inp[0]), float(inp[1])
        out_lo, out_hi = int(outr[0]), int(outr[1])
        if in_lo >= in_hi:
            raise ValueError('输入下限必须小于上限')

        ch_names = dev.get('write_channels') or []
        ch_name = ch_names[ch] if ch < len(ch_names) else '通道%d' % ch
        name = str(spec.get('name') or '').strip() or ('%s-%s映射' % (ch_name, key))
        names = {r['name'] for r in self.cfg.get('rules', [])}
        if name in names:
            i = 2
            while '%s(%d)' % (name, i) in names:
                i += 1
            name = '%s(%d)' % (name, i)

        self._check_reg_channel_free({'kind': 'register', 'device': dname, 'channel': ch},
                                     '线性映射')

        rule = {
            'name': name,
            'created_at': time.strftime('%Y-%m-%d %H:%M'),
            'mode': 'map',
            'enabled': True,
            'source': {'device': dev_src, 'keys': [key]},
            'input': [in_lo, in_hi],
            'output': [out_lo, out_hi],
            'target': {'kind': 'register', 'device': dname, 'channel': ch},
            'cooldown': float(spec.get('cooldown', 3)),
            'change_threshold': int(spec.get('change_threshold', 5)),
        }
        raw = dict(self.cfg)
        raw['rules'] = list(self.cfg.get('rules', [])) + [rule]
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
        self._record('新增规则', name, '范围映射：%s %g~%g → %s %d~%d'
                     % (key, in_lo, in_hi, ch_name, out_lo, out_hi))
        return name

    def test_rule(self, name):
        """立即执行一次（不看条件），用于验证接线/映射"""
        rule = next((r for r in self.cfg.get('rules', []) if r['name'] == name), None)
        if rule is None:
            raise ValueError('找不到规则：%s' % name)
        with self.lock:
            if self.bus is None:
                raise ValueError('串口未就绪，无法测试')
            if rule.get('mode') == 'map':
                src = rule['source']
                bucket = {}
                for it in self.state.get('sensors', []):
                    if it.get('ok') and it.get('values'):
                        bucket[it['key']] = {v['ch']: v['value'] for v in it['values']}
                v = bucket.get(src['device'], {}).get(src['keys'][0])
                if v is None:
                    raise ValueError('当前没有 %s 的数据，无法测试' % src['device'])
                in_lo, in_hi = rule['input']
                out_lo, out_hi = rule['output']
                ratio = 0.0 if in_hi == in_lo else (float(v) - in_lo) / (in_hi - in_lo)
                ratio = max(0.0, min(1.0, ratio))
                out = int(round(out_lo + ratio * (out_hi - out_lo)))
                ok, tx, rx, err = self._apply_rule_action(rule['target'], out, rule)
                self._record('规则测试', name,
                             '手动测试：%s=%.1f → 输出 %d（%s）'
                             % (src['keys'][0], float(v), out, '成功' if ok else '失败：' + err),
                             ok, tx, rx)
                return {'value': out, 'ok': ok}

            # 阈值型：每个目标都按"动作态"试一遍（关闭类目标要关、寄存器要写满值）
            txs, rxs, errs, details = [], [], [], []
            ok_all = True
            for t in (rule.get('targets') or []):
                want = R._target_want(t, True)
                ok, tx, rx, err = self._apply_rule_action(t, want, rule)
                ok_all = ok_all and ok
                if tx:
                    txs.append(tx)
                if rx:
                    rxs.append(rx)
                if err:
                    errs.append(err)
                details.append(R._target_text(t, want))
            self._record('规则测试', name,
                         '手动测试：' + '、'.join(details)
                         + ('（成功）' if ok_all else '（失败：%s）' % '; '.join(errs)),
                         ok_all, ' | '.join(txs), ' | '.join(rxs))
            return {'targets': len(rule.get('targets') or []), 'ok': ok_all}

    def delete_rule(self, name):
        rules = self.cfg.get('rules', [])
        if not any(r['name'] == name for r in rules):
            raise ValueError('找不到规则：%s' % name)
        raw = dict(self.cfg)
        raw['rules'] = [r for r in rules if r['name'] != name]
        saved = C.save(raw)
        with self.lock:
            self.cfg = saved
            self._cfg_mtime = C.mtime()
            self._rule_state.pop(name, None)
        self._record('删除规则', name, '已从配置中移除')
        return True

    # ========================================================= MQTT 上报
    #  链路：poll_once() 采到 state → telemetry.build_messages() 整形 →
    #        mqtt_link 发到 ThingsBoard；平台下发 RPC → mqtt_rpc 里的 handler 控设备。
    #  全部是"可选功能"：配置关掉 / paho 没装 / 连不上，都不影响采集和页面。
    def _mqtt_cfg(self):
        mq = self.cfg.get('mqtt')
        return dict(mq) if isinstance(mq, dict) else {}

    def _mqtt_sig_of(self, mq):
        return json.dumps(mq or {}, sort_keys=True, ensure_ascii=False, default=str)

    def _mqtt_device_names(self, mq=None):
        """gateway 模式要代哪些子设备上报（统一由 telemetry.declared_devices 决定）

        包含：改名后的传感器设备 + actuator_reports 里的执行器上报设备
        """
        try:
            return telemetry.declared_devices(self.cfg)
        except Exception:
            return []

    def _init_mqtt(self):
        """按配置起 MQTT；出任何问题都只记 mqtt_error，不往外抛"""
        mq = self._mqtt_cfg()
        self._mqtt_sig = self._mqtt_sig_of(mq)
        self.mqtt_mock = bool(self._mqtt_mock_force or mq.get('mock'))
        self._mock_sensors = (telemetry.MockSensors(self.cfg.get('devices'))
                              if self.mqtt_mock else None)
        if not mq.get('enabled'):
            self.mqtt = None
            self.mqtt_error = ''
            return None
        try:
            router = mqtt_rpc.RpcRouter()
            mqtt_rpc.install_defaults(router, self)
            link = mqtt_link.MqttLink(mq, on_rpc=router.dispatch,
                                      logger=self._mqtt_log)
            link.set_device_names(self._mqtt_device_names(mq))
            self.mqtt = link
            if link.start():
                self.mqtt_error = ''
            else:
                self.mqtt_error = link.last_error or 'MQTT 启动失败'
        except Exception as e:
            self.mqtt = None
            self.mqtt_error = 'MQTT 初始化失败: %s' % e
        return self.mqtt

    def _teardown_mqtt(self):
        link, self.mqtt = getattr(self, 'mqtt', None), None
        if link is not None:
            try:
                link.stop()
            except Exception:
                pass

    def _apply_mqtt_config(self):
        """配置热加载后：mqtt 段没变就不动连接，变了才重建"""
        mq = self._mqtt_cfg()
        if self._mqtt_sig_of(mq) == getattr(self, '_mqtt_sig', None):
            return
        self._teardown_mqtt()
        self._init_mqtt()

    def set_mqtt_mock(self, on=True):
        """开/关模拟数据（仿真平台没开时用来验证链路）"""
        self._mqtt_mock_force = bool(on)
        self.mqtt_mock = bool(self._mqtt_mock_force or self._mqtt_cfg().get('mock'))
        self._mock_sensors = (telemetry.MockSensors(self.cfg.get('devices'))
                              if self.mqtt_mock else None)
        return self.mqtt_mock

    def _mqtt_log(self, detail, ok=True):
        """链路层事件（连上/断开/RPC 回执）写进操作记录"""
        self._record('MQTT', 'ThingsBoard', detail, bool(ok))

    def _mqtt_publish_soon(self, delay=0.3):
        """执行器状态变了 → 去抖后立刻推一次，不用等下一个采集周期"""
        if getattr(self, 'mqtt', None) is None:
            return
        try:
            with self._mqtt_pt_lock:
                if self._mqtt_pt_timer is not None:
                    self._mqtt_pt_timer.cancel()
                t = threading.Timer(max(0.0, float(delay)), self._mqtt_publish_now)
                t.daemon = True
                self._mqtt_pt_timer = t
                t.start()
        except Exception:
            pass

    def _mqtt_publish_now(self):
        """无视节流，立即推一次"""
        self._last_mqtt_pub = 0.0
        try:
            self._mqtt_publish_state()
        except Exception:
            pass

    def _mqtt_publish_state(self):
        """把当前 state 推上去；按 publish_interval 节流。返回实际发出的条数"""
        link = getattr(self, 'mqtt', None)
        if link is None:
            return 0
        gap = float(self._mqtt_cfg().get('publish_interval') or 0)
        now = time.time()
        if gap > 0 and (now - self._last_mqtt_pub) < gap:
            return 0
        self._last_mqtt_pub = now
        try:
            # 只写设备（灯带）的值以 _reg_values 为准，避免 state 里的旧快照值把新写入盖掉
            self.state['reg_values'] = {k: dict(v) for k, v in self._reg_values.items()}
            msgs = telemetry.build_messages(self.cfg, self.state, self._mock_sensors)
        except Exception as e:
            link.note_error('遥测构建失败: %s' % e)
            return 0
        return link.publish_messages(msgs)

    def mqtt_status(self):
        """给 /api/mqtt 和 /api/status 用的状态快照"""
        mq = self._mqtt_cfg()
        base = {'enabled': bool(mq.get('enabled')),
                # 用来确认"当前跑的这份代码支持哪些能力"（重启后能对上就说明是最新版）
                'features': ['gateway_connect', 'device_map', 'actuator_reports',
                             'push_on_change', 'only_devices', 'mock_sensors'],
                'mock': bool(self.mqtt_mock),
                'mode': mq.get('mode') or 'device',
                'host': mq.get('host') or '',
                'port': mq.get('port') or 1883,
                'auth_mode': mq.get('auth_mode') or 'username',
                'connected': False,
                'error': self.mqtt_error}
        link = getattr(self, 'mqtt', None)
        if link is None:
            return base
        st = link.status()
        st['enabled'] = base['enabled']
        st['mock'] = base['mock']
        return st

    def mqtt_preview(self, force_mock=None):
        """看看这一轮"打算发什么"，不真发（调试/验收用）"""
        mq = self._mqtt_cfg()
        mock = self._mock_sensors
        if force_mock is True:
            mock = telemetry.MockSensors(self.cfg.get('devices'))
        try:
            self.state['reg_values'] = {k: dict(v) for k, v in self._reg_values.items()}
            msgs = telemetry.build_messages(self.cfg, self.state, mock)
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        return {'ok': True,
                'mode': mq.get('mode') or 'device',
                'key_style': mq.get('key_style') or 'prefixed',
                'messages': [{'topic': t, 'payload': p} for t, p in msgs]}

    # ========================================================= 线程
    def _loop(self):
        while not self._stop.is_set():
            try:
                self.poll_once()
                self._mqtt_publish_state()      # 每轮采完顺手推一次（内部节流）
            except Exception as e:
                self.state['error'] = '采集异常: %s' % e
            self._stop.wait(max(1.0, float(self.poll_interval())))

    def start(self):
        self.poll_once()
        self._mqtt_publish_state()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._teardown_mqtt()
        with self.lock:
            self._close_bus()
