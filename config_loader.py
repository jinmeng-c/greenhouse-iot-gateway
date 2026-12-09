# -*- coding: utf-8 -*-
"""
配置文件 config.yaml 的读取 / 校验 / 备份 / 热加载

- 网页修改 → validate() → 备份旧文件 → 写盘 → 采集线程自动重载
- 校验不通过抛 ConfigError，网页把消息回显给用户
"""
import os
import shutil
import sys
import time

try:
    import yaml
except ImportError:
    sys.stderr.write(
        '\n[缺少依赖] 没有安装 PyYAML，配置文件 config.yaml 无法解析。\n'
        '请先安装（任选其一）：\n'
        '    pip install pyyaml\n'
        '    pip install pyyaml -i https://pypi.tuna.tsinghua.edu.cn/simple\n'
        '或者直接双击项目里的「安装依赖.bat」一次装齐。\n\n')
    raise SystemExit(1)

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, 'config.yaml')
BACKUP_DIR = os.path.join(BASE, 'config_backups')

READ_FUNCS = (1, 3, 4)          # 1=读线圈  3=读保持寄存器
WRITE_FUNCS = (5, 15)        # 5=写单线圈 15=写多线圈


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- 基础
def mtime():
    try:
        return os.path.getmtime(CONFIG_PATH)
    except OSError:
        return 0.0


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return list(v)
    return [v]


def _int(v, name, lo, hi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ConfigError('%s 必须是整数（当前 %r）' % (name, v))
    if not lo <= n <= hi:
        raise ConfigError('%s 超出范围 %d~%d（当前 %d）' % (name, lo, hi, n))
    return n


def _float(v, name, lo, hi):
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise ConfigError('%s 必须是数字（当前 %r）' % (name, v))
    if not lo <= n <= hi:
        raise ConfigError('%s 超出范围 %g~%g（当前 %g）' % (name, lo, hi, n))
    return n


# ---------------------------------------------------------------- 规范化
def normalize(cfg):
    """把配置补全成程序内部统一的结构（网页提交的字段可能不全）"""
    if not isinstance(cfg, dict):
        raise ConfigError('配置根节点必须是字典')

    serial = cfg.get('serial') or {}
    serial['port'] = str(serial.get('port') or 'COM200').strip()
    serial['baudrate'] = _int(serial.get('baudrate', 9600), '波特率', 300, 4000000)
    serial['poll_interval'] = _float(serial.get('poll_interval', 5), '采集周期', 1, 3600)
    serial['timeout'] = _float(serial.get('timeout', 0.8), '串口超时', 0.05, 10)
    serial['tcp_timeout'] = _float(serial.get('tcp_timeout', 2.0), 'TCP 超时', 0.2, 30)
    cfg['serial'] = serial

    cfg['auto_control'] = bool(cfg.get('auto_control', True))   # 自动控制总开关

    status = cfg.get('status') or {}
    status['heartbeat_seconds'] = _int(status.get('heartbeat_seconds', 300), '状态巡检间隔', 5, 86400)
    status['log_on_change'] = bool(status.get('log_on_change', True))
    cfg['status'] = status

    devices = cfg.get('devices')
    if not isinstance(devices, list) or not devices:
        raise ConfigError('devices 至少需要一个设备')

    seen = set()
    out = []
    for i, d in enumerate(devices):
        if not isinstance(d, dict):
            raise ConfigError('第 %d 个设备格式不对' % (i + 1))
        name = str(d.get('device_name') or '').strip()
        if not name:
            raise ConfigError('第 %d 个设备缺少 device_name' % (i + 1))
        if name in seen:
            raise ConfigError('设备名重复：%s' % name)
        seen.add(name)

        # 通讯方式：serial=串口 RTU（默认） / tcp=Modbus TCP（独立 IP/端口）
        proto = str(d.get('protocol') or 'serial').strip().lower()
        if proto in ('rtu', 'com', 'uart'):
            proto = 'serial'
        elif proto in ('modbus_tcp', 'modbustcp', 'eth', 'ethernet'):
            proto = 'tcp'
        if proto not in ('serial', 'tcp'):
            raise ConfigError('%s 的 protocol 只能是 serial 或 tcp（当前 %r）'
                              % (name, d.get('protocol')))

        funcs = [int(x) for x in _as_list(d.get('func_code'))] or [3]
        if funcs[0] not in READ_FUNCS:
            raise ConfigError('%s 的读功能码只能是 1、3 或 4（当前 %s）' % (name, funcs[0]))
        dtype = d.get('type') or ('coil' if funcs[0] == 1 else 'register')
        if dtype not in ('coil', 'register'):
            raise ConfigError('%s 的 type 只能是 coil 或 register' % name)
        if (dtype == 'coil') != (funcs[0] == 1):
            raise ConfigError('%s：type 与读功能码不匹配（coil 配 1，register 配 3 或 4）' % name)

        item = {
            'device_name': name,
            'display_name': str(d.get('display_name') or name).strip(),
            'type': dtype,
            # TCP 设备的 slave_addr 就是 Modbus unit id，没填默认 1
            'slave_addr': _int(d.get('slave_addr', 1 if proto == 'tcp' else None),
                               '%s 的从站地址' % name, 1, 247),
            'protocol': proto,
            'func_code': funcs,
            'reg_addr': _int(d.get('reg_addr', 0), '%s 的寄存器地址' % name, 0, 65535),
            'reg_count': _int(d.get('reg_count', 1), '%s 的寄存器数量' % name, 1, 125),
            'scale': _float(d.get('scale', 1), '%s 的换算除数' % name, 0.001, 10000),
            'controllable': bool(d.get('controllable', dtype == 'coil')),
            # readable=false：该设备不支持回读（有些仿真节点只实现"写"），
            # 采集时跳过读取，页面显示"不支持回读"，不算故障
            'readable': bool(d.get('readable', True)),
        }
        # TCP 设备：必须有 IP；端口默认 502
        if proto == 'tcp':
            ip = str(d.get('ip') or d.get('host') or '').strip()
            if not ip:
                raise ConfigError('%s 是 TCP 设备，必须填写 ip' % name)
            if any(c.isspace() for c in ip):
                raise ConfigError('%s 的 ip 里不能有空格（当前 %r）' % (name, ip))
            item['ip'] = ip
            item['port'] = _int(d.get('port', 502), '%s 的 TCP 端口' % name, 1, 65535)
        # 设备分类：sensor=只读传感器 / actuator=线圈型开关执行器 / light=灯具等寄存器型可调设备
        cat = str(d.get('category') or '').strip().lower()
        if cat not in ('sensor', 'actuator', 'light'):
            if dtype == 'coil' and item['controllable']:
                cat = 'actuator'
            elif dtype == 'register' and item['controllable']:
                cat = 'light'
            else:
                cat = 'sensor'
        if cat == 'light':                 # 灯具类必须是可写的，否则写不了
            item['controllable'] = True
        item['category'] = cat

        # 寄存器型设备也可以可控（灯带/亮度/阀位这类用 06 写数值的设备）
        if item['controllable'] and dtype == 'register':
            wf = _int(d.get('write_func', 6), '%s 的写功能码' % name, 0, 16)
            if wf not in (6, 16):
                raise ConfigError('%s 的写功能码只能是 6 或 16（当前 %d）' % (name, wf))
            rng = d.get('write_range') or [0, 65535]
            if not isinstance(rng, (list, tuple)) or len(rng) != 2:
                raise ConfigError('%s 的 write_range 要写成 [最小值, 最大值]' % name)
            lo = _int(rng[0], '%s 的写入下限' % name, 0, 65535)
            hi = _int(rng[1], '%s 的写入上限' % name, 0, 65535)
            if lo >= hi:
                raise ConfigError('%s 的写入范围：下限必须小于上限（当前 %d~%d）' % (name, lo, hi))
            item['write_func'] = wf
            item['write_range'] = [lo, hi]
            # 多通道写入：每个通道一个名字（默认用 display_names 或"通道N"）
            chans = [str(x) for x in _as_list(d.get('write_channels'))]
            if not chans:
                chans = [str(x) for x in _as_list(d.get('display_names'))]
            if len(chans) < item['reg_count']:
                chans = chans + ['通道%d' % (k + 1)
                                 for k in range(len(chans), item['reg_count'])]
            item['write_channels'] = chans[:item['reg_count']]
            # 总开关寄存器（灯带的 reg5）：写颜色前程序会自动先把它拉满
            if d.get('enable_reg') is not None:
                item['enable_reg'] = _int(d['enable_reg'],
                                          '%s 的总开关寄存器' % name, 0, 65535)
                item['enable_value'] = _int(d.get('enable_value', 255),
                                            '%s 的总开关值' % name, 0, 65535)
                item['enable_always'] = bool(d.get('enable_always', True))
            if wf not in item['func_code']:
                item['func_code'] = item['func_code'] + [wf]

        # 32 位数值合并：combine: hi_lo（高字在前） / lo_hi（低字在前）
        comb = str(d.get('combine') or '').strip().lower()
        if comb in ('hi_lo', 'high_low', 'big', 'big_endian'):
            comb = 'hi_lo'
        elif comb in ('lo_hi', 'low_high', 'little', 'little_endian'):
            comb = 'lo_hi'
        elif comb in ('', 'none', '0', 'false'):
            comb = ''
        else:
            raise ConfigError('%s 的 combine 只能是 hi_lo 或 lo_hi（当前 %r）' % (name, comb))
        if comb:
            if item['reg_count'] < 2 or item['reg_count'] % 2:
                raise ConfigError('%s 开了 32 位合并，寄存器数量必须是偶数且 >= 2（当前 %d）'
                                  % (name, item['reg_count']))
        item['combine'] = comb
        n_val = item['reg_count'] // 2 if comb else item['reg_count']

        keys = [str(x) for x in _as_list(d.get('telemetry_key'))]
        if not keys:
            # 串口 / TCP 通用：缺省通道 key 自动补 v1、v2 …（与前端补齐口径一致）
            keys = ['v%d' % (k + 1) for k in range(n_val)]
        item['telemetry_key'] = keys[:n_val]
        units = [str(x) for x in _as_list(d.get('units'))]
        item['units'] = (units or [''] * n_val)[:n_val]
        dnames = [str(x) for x in _as_list(d.get('display_names'))]
        item['display_names'] = dnames or [item['display_name']]

        if item['type'] == 'coil' and len(item['display_names']) < item['reg_count']:
            raise ConfigError('%s 有 %d 个通道，但 display_names 只给了 %d 个'
                              % (name, item['reg_count'], len(item['display_names'])))
        out.append(item)

    # 允许没有可控设备（设计上支持增删设备）；此时网页上不显示开关区，
    # 下发开关指令会返回"配置里没有可控设备"
    cfg['devices'] = out

    # ---- 门锁（执行器上某一路线圈，默认 DO7） ----
    door = cfg.get('door')
    if door is None:
        door = {}
    if not isinstance(door, dict):
        raise ConfigError('door 必须写成字典')
    door['enabled'] = bool(door.get('enabled', False))
    door['channel'] = _int(door.get('channel', 7), '门锁通道', 0, 125)
    door['pulse_seconds'] = _float(door.get('pulse_seconds', 5), '自动上锁秒数', 1, 300)
    door['verify_window'] = _int(door.get('verify_window', 30), '刷脸有效期', 5, 600)
    door['invert'] = bool(door.get('invert', False))
    # 人脸验证成功后的联动开锁：开 → 等 face_unlock_seconds 秒 → 自动关回
    door['face_auto_unlock'] = bool(door.get('face_auto_unlock', True))
    door['face_unlock_seconds'] = _float(door.get('face_unlock_seconds', 1.5),
                                         '人脸联动开锁秒数', 1, 2)
    if door['enabled']:
        coil = next((d for d in out if d['type'] == 'coil'
                     and d['category'] == 'actuator' and d['controllable']), None)
        if coil is None:
            raise ConfigError('door.enabled=true，但配置里没有可控的线圈执行器')
        if door['channel'] >= coil['reg_count']:
            raise ConfigError('door.channel=%d 超出控制器通道范围（0~%d）'
                              % (door['channel'], coil['reg_count'] - 1))
    cfg['door'] = door

    # ---- 传感器清单（规则链、各传感器独立自动控制都以它为准） ----
    sensor_names = [d['device_name'] for d in out
                    if d['type'] == 'register' and d['category'] != 'light'
                    and d.get('readable', True)]

    # 每个传感器的独立自动控制开关（顶层的 auto_control 总开关在它之上）
    raw_sa = cfg.get('sensor_auto')
    if not isinstance(raw_sa, dict):
        raw_sa = {}
    cfg['sensor_auto'] = {n: bool(raw_sa.get(n, True)) for n in sensor_names}

    # 左侧「规则链」下面挂哪些传感器。
    # 文件里没写这一项 = 默认全部传感器；写了空列表 = 真的一个都不要（允许清空）
    raw_chain = [str(x).strip() for x in _as_list(cfg.get('rule_chain_sensors'))]
    chain, seen_chain = [], set()
    for n in raw_chain:
        if n in sensor_names and n not in seen_chain:
            chain.append(n)
            seen_chain.add(n)
    if 'rule_chain_sensors' in cfg and isinstance(cfg.get('rule_chain_sensors'), list):
        cfg['rule_chain_sensors'] = chain
    else:
        cfg['rule_chain_sensors'] = chain or list(sensor_names)

    cfg['plant'] = normalize_plant(cfg.get('plant'))
    cfg['mqtt'] = normalize_mqtt(cfg.get('mqtt'))
    cfg['rules'] = normalize_rules(cfg.get('rules') or [], out)
    return cfg


# ---------------------------------------------------------------- 植物识别 / 补光
PLANT_STAGE_CN = {
    'squaring': '抽芽期',
    'blooming': '开花期',
    'fruiting': '结果期',
    'fructescence': '成熟期',
}
PLANT_CHANNELS = ('red1', 'red2', 'blue1', 'blue2', 'white')
DEFAULT_PLANT_MODEL = (r'D:\Docker\YOLOv11目标识别\runs\detect'
                       r'\pitaya_yolo11n\weights\best.pt')
DEFAULT_PLANT_PYTHON = (r'D:\Docker\YOLOv11目标识别\2026-11-12'
                        r'\pitaya-vision\work\.venv\Scripts\python.exe')
DEFAULT_PLANT_SAMPLE_DIR = (r'D:\Docker\YOLOv11目标识别'
                            r'\火龙果生长各阶段图片\images_original')
# 依据：抽芽期以均衡白光促生长；开花期蓝光偏高促花芽分化；
# 结果期红光偏高、白光中等促果实膨大与转色；成熟期红光为主、少蓝光利于增糖上色。
DEFAULT_PLANT_STRATEGIES = {
    'squaring':     {'red1': 120, 'red2': 120, 'blue1': 120, 'blue2': 120, 'white': 80},
    'blooming':     {'red1': 100, 'red2': 100, 'blue1': 180, 'blue2': 180, 'white': 60},
    'fruiting':     {'red1': 200, 'red2': 200, 'blue1': 100, 'blue2': 100, 'white': 80},
    'fructescence': {'red1': 220, 'red2': 220, 'blue1': 60, 'blue2': 60, 'white': 100},
}


def normalize_plant(pl):
    """生长阶段识别与补光策略段：补默认值 + 校验 0~255

    服务路径/模型不存在时不在这里报错，运行时自动降级为
    {"ok": false, "error": "识别服务不可用"}，不影响网关启动。
    """
    if pl is None:
        pl = {}
    if not isinstance(pl, dict):
        raise ConfigError('plant 必须写成字典')
    out = dict(pl)
    out['enabled'] = bool(pl.get('enabled', False))
    out['model'] = str(pl.get('model') or DEFAULT_PLANT_MODEL).strip()
    out['python'] = str(pl.get('python') or DEFAULT_PLANT_PYTHON).strip()
    out['host'] = str(pl.get('host') or '127.0.0.1').strip()
    out['port'] = _int(pl.get('port', 8765), '识别服务端口', 1, 65535)
    out['timeout'] = _float(pl.get('timeout', 10), '识别超时', 1, 60)
    out['threshold'] = _float(pl.get('threshold', 0.5), '识别置信度阈值', 0, 1)
    out['light_device'] = str(pl.get('light_device') or 'light_strip').strip()
    out['sample_dir'] = str(pl.get('sample_dir')
                            or DEFAULT_PLANT_SAMPLE_DIR).strip()
    raw = pl.get('strategies')
    if not isinstance(raw, dict):
        raw = {}
    strategies = {}
    for stage, cn in PLANT_STAGE_CN.items():
        row = raw.get(stage)
        if not isinstance(row, dict):
            row = DEFAULT_PLANT_STRATEGIES[stage]
        strategies[stage] = {
            key: _int(row.get(key, DEFAULT_PLANT_STRATEGIES[stage][key]),
                      '%s 的 %s' % (cn, key), 0, 255)
            for key in PLANT_CHANNELS
        }
    out['strategies'] = strategies
    out['stage_cn'] = dict(PLANT_STAGE_CN)
    return out


# ---------------------------------------------------------------- MQTT 上报
MQTT_MODES = ('device', 'gateway')
MQTT_AUTH_MODES = ('username', 'client_id')
MQTT_KEY_STYLES = ('prefixed', 'flat')


def normalize_mqtt(mq):
    """ThingsBoard 上报段：补默认值 + 校验

    - enabled=false 时只补默认值，不做强制校验（老配置原样能跑，不影响启动）
    - 未知字段原样保留，方便后期加功能
    """
    if mq is None:
        mq = {}
    if not isinstance(mq, dict):
        raise ConfigError('mqtt 必须写成字典')
    out = dict(mq)

    out['enabled'] = bool(out.get('enabled', False))

    out['mode'] = str(out.get('mode') or 'device').strip().lower()
    if out['mode'] not in MQTT_MODES:
        raise ConfigError('mqtt.mode 只能是 device 或 gateway（当前 %r）' % out['mode'])

    out['host'] = str(out.get('host') or '').strip()
    out['port'] = _int(out.get('port', 1883), 'MQTT 端口', 1, 65535)
    out['access_token'] = str(out.get('access_token') or '').strip()

    # 令牌放哪：本平台 1883 口要放 username；标准 ThingsBoard 放 clientId
    out['auth_mode'] = str(out.get('auth_mode') or 'username').strip().lower()
    if out['auth_mode'] not in MQTT_AUTH_MODES:
        raise ConfigError('mqtt.auth_mode 只能是 username 或 client_id（当前 %r）'
                          % out['auth_mode'])
    out['client_id'] = str(out.get('client_id') or '').strip() or 'greenhouse-gateway'
    out['username'] = str(out.get('username') or '').strip()
    out['password'] = str(out.get('password') or '')

    out['keepalive'] = _int(out.get('keepalive', 60), 'MQTT 心跳', 5, 3600)
    out['qos'] = _int(out.get('qos', 0), 'MQTT QoS', 0, 2)
    out['retain'] = bool(out.get('retain', False))

    out['publish_interval'] = _float(out.get('publish_interval', 5), '上报周期', 0, 3600)
    out['rpc_ack_timeout'] = _float(out.get('rpc_ack_timeout', 0.6),
                                    'RPC 回执时限', 0.05, 60)
    out['mock'] = bool(out.get('mock', False))

    out['key_style'] = str(out.get('key_style') or 'prefixed').strip().lower()
    if out['key_style'] not in MQTT_KEY_STYLES:
        raise ConfigError('mqtt.key_style 只能是 prefixed 或 flat（当前 %r）'
                          % out['key_style'])

    out['telemetry_topic'] = (str(out.get('telemetry_topic') or '').strip()
                              or 'v1/devices/me/telemetry')
    out['gateway_telemetry_topic'] = (str(out.get('gateway_telemetry_topic')
                                          or '').strip()
                                      or 'v1/gateway/telemetry')
    out['rpc_request_topic'] = (str(out.get('rpc_request_topic') or '').strip()
                                or 'v1/devices/me/rpc/request/+')
    out['rpc_response_topic'] = (str(out.get('rpc_response_topic') or '').strip()
                                 or 'v1/devices/me/rpc/response/')
    out['gateway_rpc_topic'] = (str(out.get('gateway_rpc_topic') or '').strip()
                                or 'v1/gateway/rpc')
    out['gateway_connect_topic'] = (str(out.get('gateway_connect_topic') or '').strip()
                                    or 'v1/gateway/connect')

    # gateway 模式要代哪些子设备上报：名字必须和 ThingsBoard 里的设备名一模一样。
    # 留空 = 用设备台账里所有"可读的寄存器型设备"。
    only = out.get('only_devices')
    if isinstance(only, str):
        only = [x for x in only.replace('，', ',').split(',')]
    elif not isinstance(only, (list, tuple)):
        only = []
    out['only_devices'] = [str(x).strip() for x in only if str(x).strip()]

    # 设备改名：采集侧 device_name → ThingsBoard 里的设备名
    #   例：device6: light  （光照采集卡上报到 TB 的 light 设备）
    dmap = out.get('device_map')
    if not isinstance(dmap, dict):
        dmap = {}
    out['device_map'] = {str(k).strip(): str(v).strip()
                         for k, v in dmap.items()
                         if str(k).strip() and str(v).strip()}

    # 执行器状态上报：把线圈的某几路 DO 当成一台"设备"发上去
    #   - name: ThingsBoard 里的设备名（会自动加进 gateway 声明）
    #   - keys: 取控制器 telemetry_key 里的哪几路（留空 = 全部 7 路）
    reps = out.get('actuator_reports')
    if not isinstance(reps, (list, tuple)):
        reps = []
    clean_reps = []
    for r in reps:
        if not isinstance(r, dict):
            continue
        name = str(r.get('name') or '').strip()
        if not name:
            continue
        keys = r.get('keys') or []
        if isinstance(keys, str):
            keys = [x for x in keys.replace('，', ',').split(',')]
        clean_reps.append({'name': name,
                           'keys': [str(k).strip() for k in keys if str(k).strip()]})
    out['actuator_reports'] = clean_reps

    # 只写设备（灯带）的记忆值上报：
    #   name   = ThingsBoard 里的设备名
    #   device = config 里的 device_name（要带 telemetry_key，用来给通道起名）
    rreps = out.get('register_reports')
    if not isinstance(rreps, (list, tuple)):
        rreps = []
    clean_rreps = []
    for r in rreps:
        if not isinstance(r, dict):
            continue
        name = str(r.get('name') or '').strip()
        dev = str(r.get('device') or '').strip()
        if name and dev:
            clean_rreps.append({'name': name, 'device': dev})
    out['register_reports'] = clean_rreps

    # 灯带按通道拆成独立设备（仪表板每个旋钮绑一台，RPC 才能区分通道）
    #   name = ThingsBoard 设备名，device = 采集侧设备名，channel = 通道号
    lchs = out.get('light_channels')
    if not isinstance(lchs, (list, tuple)):
        lchs = []
    clean_lchs = []
    for r in lchs:
        if not isinstance(r, dict):
            continue
        name = str(r.get('name') or '').strip()
        dev = str(r.get('device') or '').strip()
        if not name or not dev:
            continue
        try:
            ch = int(r.get('channel'))
        except (TypeError, ValueError):
            continue
        if ch >= 0:
            clean_lchs.append({'name': name, 'device': dev, 'channel': ch})
    out['light_channels'] = clean_lchs

    if out['enabled']:
        if not out['host']:
            raise ConfigError('mqtt.enabled 为真时必须填 mqtt.host')
        if not out['access_token']:
            raise ConfigError('mqtt 已开启，但 access_token 是空的（ThingsBoard 的访问令牌）')
    return out



# ---------------------------------------------------------------- 联动规则
def _cond(d, tag):
    if not isinstance(d, dict):
        raise ConfigError('%s 必须写成 {op: ">", value: 1500} 这种形式' % tag)
    op = str(d.get('op') or '').strip()
    if op in ('outside', 'inside'):
        rng = d.get('range')
        if rng is None and d.get('lo') is not None and d.get('hi') is not None:
            rng = [d.get('lo'), d.get('hi')]        # 兼容已规范化的 lo/hi 形式（网页回写）
        if not isinstance(rng, (list, tuple)) or len(rng) != 2:
            raise ConfigError('%s 的 range 要写成 [下限, 上限]' % tag)
        lo = _float(rng[0], '%s 的下限' % tag, -1e12, 1e12)
        hi = _float(rng[1], '%s 的上限' % tag, -1e12, 1e12)
        if lo >= hi:
            raise ConfigError('%s 的下限必须小于上限' % tag)
        return {'op': op, 'lo': lo, 'hi': hi}
    if op not in ('>', '>=', '<', '<=', '=='):
        raise ConfigError('%s 的 op 只能是 > >= < <= == outside inside（当前 %r）' % (tag, op))
    return {'op': op, 'value': _float(d.get('value'), '%s 的 value' % tag, -1e12, 1e12)}


def _normalize_map_rule(r, name, by_name):
    """范围映射规则：传感器范围 → 执行器输出范围"""
    src = r.get('source') or {}
    dev = str(src.get('device') or '').strip()
    if dev not in by_name:
        raise ConfigError('规则「%s」的 source.device 不存在：%s' % (name, dev))
    keys = [str(x) for x in _as_list(src.get('keys') or src.get('key'))]
    if len(keys) != 1:
        raise ConfigError('规则「%s」的范围映射只能选一个传感器字段' % name)

    inp = r.get('input') or []
    outr = r.get('output') or []
    if not (isinstance(inp, (list, tuple)) and len(inp) == 2):
        raise ConfigError('规则「%s」的 input 要写成 [下限, 上限]' % name)
    if not (isinstance(outr, (list, tuple)) and len(outr) == 2):
        raise ConfigError('规则「%s」的 output 要写成 [下限, 上限]' % name)
    in_lo = _float(inp[0], '规则「%s」的输入下限' % name, -1e9, 1e9)
    in_hi = _float(inp[1], '规则「%s」的输入上限' % name, -1e9, 1e9)
    if in_lo >= in_hi:
        raise ConfigError('规则「%s」的输入下限必须小于上限' % name)
    out_lo = _int(outr[0], '规则「%s」的输出下限' % name, 0, 65535)
    out_hi = _int(outr[1], '规则「%s」的输出上限' % name, 0, 65535)

    t = r.get('target') or {}
    dname = str(t.get('device') or '').strip()
    d = by_name.get(dname)
    if not d or d['type'] != 'register' or not d.get('controllable'):
        raise ConfigError('规则「%s」的映射目标必须是可写的寄存器设备（灯带这类）' % name)
    ch = _int(t.get('channel'), '规则「%s」的通道' % name, 0, d['reg_count'] - 1)

    return {
        'name': name,
        'created_at': str(r.get('created_at') or '').strip(),
        'mode': 'map',
        'enabled': bool(r.get('enabled', True)),
        'source': {'device': dev, 'keys': keys},
        'input': [in_lo, in_hi],
        'output': [out_lo, out_hi],
        'target': {'kind': 'register', 'device': dname, 'channel': ch},
        'cooldown': _float(r.get('cooldown', 3), '规则「%s」的冷却秒' % name, 0, 3600),
        'change_threshold': _int(r.get('change_threshold', 5),
                                 '规则「%s」的变化阈值' % name, 0, 65535),
    }


def normalize_rules(rules, devices):
    """支持两种写法：单条件（source/trigger）与多条件 OR（any: [...]）"""
    by_name = {d['device_name']: d for d in devices}
    ctl = next((d for d in devices if d['type'] == 'coil' and d.get('controllable')), None)
    out, seen = [], set()

    for i, r in enumerate(rules or []):
        if not isinstance(r, dict):
            raise ConfigError('第 %d 条规则格式不对' % (i + 1))
        name = str(r.get('name') or ('规则%d' % (i + 1))).strip()
        if name in seen:
            raise ConfigError('规则名重复：%s' % name)
        seen.add(name)

        if str(r.get('mode') or '').lower() == 'map':
            out.append(_normalize_map_rule(r, name, by_name))
            continue

        raw_groups = r.get('any')
        if raw_groups is None and isinstance(r.get('groups'), list) and r['groups']:
            raw_groups = r['groups']
        if raw_groups is None:
            raw_groups = [{'source': r.get('source'),
                           'trigger': r.get('trigger'),
                           'release': r.get('release')}]
        if not isinstance(raw_groups, list) or not raw_groups:
            raise ConfigError('规则「%s」的 any 必须是非空列表' % name)

        groups = []
        for j, g in enumerate(raw_groups):
            if not isinstance(g, dict):
                raise ConfigError('规则「%s」第 %d 个条件格式不对' % (name, j + 1))
            src = g.get('source') or {}
            dev = str(src.get('device') or '').strip()
            if dev not in by_name:
                raise ConfigError('规则「%s」的 source.device 不存在：%s' % (name, dev))
            keys = [str(x) for x in _as_list(src.get('keys') or src.get('key'))]
            if not keys:
                raise ConfigError('规则「%s」缺少 source.keys' % name)
            agg = str(src.get('agg') or 'first').lower()
            if agg not in ('first', 'min', 'max', 'avg', 'sum'):
                raise ConfigError('规则「%s」的 agg 只能是 first/min/max/avg/sum' % name)
            trigger = _cond(g.get('trigger'), '规则「%s」第 %d 个条件的触发' % (name, j + 1))
            release = (_cond(g['release'], '规则「%s」第 %d 个条件的解除' % (name, j + 1))
                       if g.get('release') else None)
            # 条件之间的连接符：and=且 / or=或（第一个条件前面没有连接符）
            join = str(g.get('join') or 'or').strip().lower()
            if join in ('and', '&&', '且'):
                join = 'and'
            elif join in ('or', '||', '或'):
                join = 'or'
            else:
                raise ConfigError('规则「%s」第 %d 个条件的 join 只能是 and(且) 或 or(或)'
                                  % (name, j + 1))
            if j == 0:
                join = 'or'
            # 取反（非）：这个条件成立算不成立，反之亦然
            neg = bool(g.get('neg', False))
            groups.append({'source': {'device': dev, 'keys': keys, 'agg': agg},
                           'trigger': trigger, 'release': release,
                           'join': join, 'neg': neg})

        raw_targets = r.get('targets') or ([r['target']] if r.get('target') else [])
        if not raw_targets:
            raise ConfigError('规则「%s」没有 targets（要对谁动作）' % name)

        targets = []
        for t in raw_targets:
            kind = str(t.get('kind') or 'coil').lower()
            if kind == 'coil':
                if ctl is None:
                    raise ConfigError('规则「%s」要控制 DO，但配置里没有可控线圈设备' % name)
                ch = _int(t.get('channel'), '规则「%s」的 DO 通道' % name, 0, ctl['reg_count'] - 1)
                targets.append({'kind': 'coil', 'device': ctl['device_name'],
                                'channel': ch, 'on': bool(t.get('on', True))})
            elif kind == 'register':
                dname = str(t.get('device') or '').strip()
                d = by_name.get(dname)
                if not d or d['type'] != 'register' or not d.get('controllable'):
                    raise ConfigError('规则「%s」的 register 目标不可写：%s' % (name, dname))
                ch = _int(t.get('channel'), '规则「%s」的寄存器通道' % name, 0, d['reg_count'] - 1)
                val = _int(t.get('value', 0), '规则「%s」的写入值' % name, 0, 65535)
                rv = _int(t.get('release_value', 0), '规则「%s」的释放值' % name, 0, 65535)
                targets.append({'kind': 'register', 'device': dname, 'channel': ch,
                                'value': val, 'release_value': rv})
            else:
                raise ConfigError('规则「%s」的 target.kind 只能是 coil 或 register' % name)

        first = groups[0]
        out.append({
            'name': name,
            'created_at': str(r.get('created_at') or '').strip(),
            'mode': 'threshold',
            'enabled': bool(r.get('enabled', True)),
            'groups': groups,
            'source': first['source'],
            'trigger': first['trigger'],
            'release': first['release'],
            'min_interval': _float(r.get('min_interval', 10),
                                   '规则「%s」的最小间隔' % name, 0, 3600),
            'targets': targets,
        })
    return out


# ---------------------------------------------------------------- 读写
def load(path=CONFIG_PATH):
    if not os.path.exists(path):
        raise ConfigError('找不到配置文件：%s' % path)
    try:
        with open(path, encoding='utf-8') as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigError('YAML 语法错误：%s' % e)
    return normalize(raw or {})


def dumps(cfg):
    return yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, width=200)


def backup(reason='save'):
    if not os.path.exists(CONFIG_PATH):
        return ''
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = time.strftime('%Y%m%d_%H%M%S')
    dst = os.path.join(BACKUP_DIR, 'config_%s_%s.yaml' % (stamp, reason))
    shutil.copy2(CONFIG_PATH, dst)
    return dst


def save(cfg, do_backup=True):
    """校验 → 备份旧文件 → 原子写入，返回规范化后的配置"""
    cfg = normalize(cfg)
    text = dumps(cfg)
    if do_backup:
        backup()
    tmp = CONFIG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, CONFIG_PATH)
    return cfg


def _stamp_of(path):
    """从备份文件名里取时间戳（config_20261102_094157_save.yaml → '20261102094157'）

    ★ 不能用文件 mtime 排序：backup() 用的是 shutil.copy2，会把被备份的
      config.yaml 的 mtime 原样带过来，所以 mtime 其实是"这份配置被写进
      config.yaml 的时间"，不是"做备份的时间"，跟文件名里的时间戳差一截。
    """
    parts = os.path.basename(path).split('_')
    if len(parts) >= 3 and parts[0] == 'config' \
            and parts[1].isdigit() and parts[2].isdigit():
        return parts[1] + parts[2]
    return os.path.basename(path)


def _fmt_stamp(stamp):
    """'20261102094157' → '2026-11-02 09:41:57'（解析不了就原样返回）"""
    if len(stamp) == 14 and stamp.isdigit():
        return '%s-%s-%s %s:%s:%s' % (stamp[0:4], stamp[4:6], stamp[6:8],
                                      stamp[8:10], stamp[10:12], stamp[12:14])
    return stamp


def _backup_files(skip_before_restore=False):
    """按"做备份的时间"从新到旧列出备份文件"""
    if not os.path.isdir(BACKUP_DIR):
        return []
    files = [os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR)
             if f.endswith('.yaml')]
    if skip_before_restore:
        normal = [p for p in files if '_before_restore' not in os.path.basename(p)]
        files = normal or files        # 只剩 _before_restore 时也得能恢复
    files.sort(key=_stamp_of, reverse=True)
    return files


def list_backups(limit=20):
    out = []
    for p in _backup_files()[:limit]:
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        out.append({'name': os.path.basename(p),
                    'time': _fmt_stamp(_stamp_of(p)),
                    'size': size})
    return out


def restore_latest():
    """恢复最近一次备份（恢复前把当前配置也备份成 _before_restore）

    ★ 挑选时**跳过 _before_restore**：那是"恢复前自动存下的当前配置"，
      如果它也参与挑选，第二次点「恢复上一版」就会把刚恢复掉的状态又换
      回来（来回跳），而不是继续往前翻。
    """
    files = _backup_files(skip_before_restore=True)
    if not files:
        raise ConfigError('还没有任何备份')
    latest = files[0]
    with open(latest, encoding='utf-8') as f:
        raw = yaml.safe_load(f) or {}
    cfg = normalize(raw)
    backup(reason='before_restore')
    tmp = CONFIG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(dumps(cfg))
    os.replace(tmp, CONFIG_PATH)
    return os.path.basename(latest), cfg
