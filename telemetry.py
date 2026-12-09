# -*- coding: utf-8 -*-
"""遥测载荷构建 + 模拟数据源

职责边界：**只做数据整形**，不碰串口、不碰网络。所以可以单独跑、单独测。

把 controller.state['sensors'] 变成 ThingsBoard 能吃的 JSON，两种模式：

- mode: device   → 一个扁平对象
                  {"soil_th_humidity": 61.2, "CO2_co2": 812, ...}
                  发到 v1/devices/me/telemetry，全部挂在同一台设备下
- mode: gateway  → 按设备分组
                  {"soil_th": [{"ts": 1793897830000, "values": {...}}], ...}
                  发到 v1/gateway/telemetry，由网关替多台子设备上报

键名风格 key_style：
- prefixed（默认）: soil_th_humidity —— 不同设备的同名通道不会打架
- flat            : humidity          —— 照搬通道名，直观但可能重名

模拟数据：仿真平台没开、串口读不到时，用 MockSensors 补值跑通链路，
载荷里会多一个 "_mock": 1 字段，一眼能认出不是真实采集。
"""
import random
import time

SEP = '_'

# 通道名 → 模拟取值范围：(匹配关键词, 下限, 上限)，按顺序匹配，先具体后笼统
_HINTS = (
    ('humidity', 40.0, 90.0),
    ('humid', 40.0, 90.0),
    ('temp', 15.0, 35.0),
    ('co2', 400.0, 2000.0),
    ('light', 0.0, 2550.0),
    ('lux', 0.0, 2550.0),
    ('press', 950.0, 1050.0),
    ('ph', 5.5, 7.5),
)
# 氮磷钾这类单字母通道
_LETTER_RANGE = (300.0, 900.0)
_FALLBACK_RANGE = (100.0, 500.0)


def _range_for(ch):
    """按通道名猜一个合理的模拟范围（不是精确物理模型，够演示就行）"""
    c = str(ch or '').strip().lower()
    for kw, lo, hi in _HINTS:
        if kw in c:
            return lo, hi
    if c in ('n', 'p', 'k'):
        return _LETTER_RANGE
    return _FALLBACK_RANGE


class MockSensors:
    """随机游走式模拟传感器（仿真平台关着时用来跑通 MQTT 链路）

    按 config.yaml 里的设备台账建状态，所以新增设备/通道会自动带上，
    不用改这个文件。
    """

    def __init__(self, devices=None, seed=None, step_ratio=0.03):
        self._rnd = random.Random(seed)
        self._step_ratio = float(step_ratio)
        self._spec = []
        self.rebuild(devices or [])

    def rebuild(self, devices):
        """按设备台账重建模拟通道（配置热加载后调用）"""
        self._spec = []
        for d in devices or []:
            if not isinstance(d, dict) or d.get('type') != 'register':
                continue
            name = d.get('device_name')
            if not name:
                continue
            for ch in (d.get('telemetry_key') or []):
                lo, hi = _range_for(ch)
                cur = self._rnd.uniform(lo, hi)
                self._spec.append([name, str(ch), lo, hi, cur])

    def channels(self):
        return [(s[0], s[1]) for s in self._spec]

    def snapshot(self):
        """推进一步随机游走，返回 {设备名: {通道: 值}}"""
        out = {}
        for s in self._spec:
            name, ch, lo, hi, cur = s
            span = (hi - lo) or 1.0
            cur = cur + self._rnd.uniform(-span * self._step_ratio, span * self._step_ratio)
            cur = min(hi, max(lo, cur))
            s[4] = cur
            out.setdefault(name, {})[ch] = round(cur, 1)
        return out


def _collect(per_dev, key, vals):
    if vals:
        per_dev.setdefault(key, {}).update(vals)


def _only_list(mq):
    """only_devices 统一成字符串列表"""
    only = mq.get('only_devices') or []
    if isinstance(only, str):
        only = [x for x in only.replace('，', ',').split(',')]
    elif not isinstance(only, (list, tuple)):
        only = []
    return [str(x).strip() for x in only if str(x).strip()]


def _reports(mq):
    """actuator_reports：[{name, keys}] —— 把线圈某几路 DO 当成一台"设备"上报"""
    out = []
    for rep in mq.get('actuator_reports') or []:
        if not isinstance(rep, dict):
            continue
        name = str(rep.get('name') or '').strip()
        if not name:
            continue
        keys = rep.get('keys') or []
        if isinstance(keys, str):
            keys = [x for x in keys.replace('，', ',').split(',')]
        out.append({'name': name, 'keys': [str(k).strip() for k in keys if str(k).strip()]})
    return out


def _reg_reports(mq):
    """register_reports：[{name, device}] —— 只写设备（灯带）的记忆值当成一台"设备"上报"""
    out = []
    for rep in mq.get('register_reports') or []:
        if not isinstance(rep, dict):
            continue
        name = str(rep.get('name') or '').strip()
        dev = str(rep.get('device') or '').strip()
        if name and dev:
            out.append({'name': name, 'device': dev})
    return out


def _light_channels(mq):
    """light_channels：[{name, device, channel}] —— 把灯带某个通道当成独立"设备"

    仪表板每个旋钮绑一台，getValue/setValue 才能区分是哪个通道。
    """
    out = []
    for item in mq.get('light_channels') or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        dev = str(item.get('device') or '').strip()
        try:
            ch = int(item.get('channel'))
        except (TypeError, ValueError):
            continue
        if name and dev and ch >= 0:
            out.append({'name': name, 'device': dev, 'channel': ch})
    return out


def _register_channel_value(cfg, state, device_name, channel):
    """取某台只写设备某个通道的记忆值 → {value: 数值}"""
    rv = ((state or {}).get('reg_values') or {}).get(device_name) or {}
    for cand in (channel, str(channel)):
        if cand in rv:
            try:
                return {'value': float(rv[cand])}
            except (TypeError, ValueError):
                return {}
    return {}


def _register_values(cfg, state, device_name):
    """取某台"只写"设备最后写入的各通道值（controller._reg_values 的镜像）

    state['reg_values'] 的形状是 {设备名: {通道号: 值}}，这里按 telemetry_key
    换算成 {red1: 12, blue1: 200, ...}，并附上总开关状态 enable（1/0）。
    """
    dev = None
    for d in (cfg or {}).get('devices') or []:
        if d.get('device_name') == device_name:
            dev = d
            break
    if dev is None:
        return {}
    tk = [str(x) for x in (dev.get('telemetry_key') or [])]
    rv = ((state or {}).get('reg_values') or {}).get(device_name) or {}
    out = {}
    for i, key in enumerate(tk):
        # int 键优先：历史快照可能留下字符串键，两者混存时不能用旧值
        for cand in (i, str(i)):
            if cand in rv:
                try:
                    out[key] = float(rv[cand])
                except (TypeError, ValueError):
                    pass
                break
    return out


def _controller(cfg):
    """主控制器：第一台"可控的线圈设备"（和 controller.controller_dev() 同口径）"""
    for d in (cfg or {}).get('devices') or []:
        if d.get('controllable') and d.get('type') == 'coil':
            return d
    return None


def _actuator_values(cfg, state, keys):
    """从 state['do'] 取指定通道的开关，返回 {key: 1/0}；keys 为空 = 全部通道"""
    ctl = _controller(cfg)
    if ctl is None:
        return {}
    tk = [str(x) for x in (ctl.get('telemetry_key') or [])]
    dos = (state or {}).get('do') or []
    out = {}
    for k in (keys or tk):
        if k not in tk:
            continue
        idx = tk.index(k)
        if idx < len(dos):
            out[k] = 1 if dos[idx].get('on') else 0
    return out


def declared_devices(cfg):
    """网关模式最终会向哪些 ThingsBoard 设备上报（用于 v1/gateway/connect 声明）"""
    mq = (cfg or {}).get('mqtt') or {}
    if str(mq.get('mode') or 'device').strip().lower() != 'gateway':
        return []
    dmap = mq.get('device_map') or {}
    names = []
    want = _only_list(mq)
    if want:
        names.extend(want)
    else:
        for d in (cfg or {}).get('devices') or []:
            if d.get('type') == 'register' and d.get('readable', True):
                n = d.get('device_name')
                if n:
                    names.append(str(dmap.get(n, n)))
    for rep in _reports(mq):
        if rep['name'] not in names:
            names.append(rep['name'])
    for rep in _reg_reports(mq):
        if rep['name'] not in names:
            names.append(rep['name'])
    for ch in _light_channels(mq):
        if ch['name'] not in names:
            names.append(ch['name'])
    seen, out = set(), []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def build_messages(cfg, state, mock=None, now_ms=None):
    """把一轮采集结果变成 [(topic, payload), ...]

    cfg  —— 规范化后的整份配置（只读 cfg['mqtt'] 那一段）
    state —— controller.state
    mock —— MockSensors 实例（None 表示不补模拟数据）
    返回空列表表示这一轮没有可发的东西（比如一台设备都没读通）
    """
    mq = (cfg or {}).get('mqtt') or {}
    mode = str(mq.get('mode') or 'device').strip().lower()
    style = str(mq.get('key_style') or 'prefixed').strip().lower()
    ts = int(now_ms if now_ms is not None else time.time() * 1000)

    mock_map = mock.snapshot() if mock is not None else {}
    per_dev = {}
    used_mock = False

    for item in (state or {}).get('sensors') or []:
        if not isinstance(item, dict):
            continue
        key = item.get('key')
        if not key:
            continue
        vals = {}
        for v in item.get('values') or []:
            ch = v.get('ch')
            val = v.get('value')
            if ch is not None and val is not None:
                vals[str(ch)] = val
        if not vals:
            # 真实采集没拿到（设备离线/串口挂了）→ 用模拟数据补
            vals = dict(mock_map.get(key) or {})
            if vals:
                used_mock = True
        _collect(per_dev, key, vals)

    # 配置里有、但这一轮 state 里压根没出现的设备也补上
    # （刚启动、还没采过、或者整张卡都没生成时，模拟数据依然能发出去）
    if mock_map:
        for dev, vals in mock_map.items():
            if dev not in per_dev and vals:
                per_dev[dev] = dict(vals)
                used_mock = True

    # 设备改名：采集侧的 device_name → ThingsBoard 里的设备名（如 device6 → light）
    dmap = mq.get('device_map') or {}
    if isinstance(dmap, dict) and dmap:
        per_dev = {str(dmap.get(k, k)): v for k, v in per_dev.items()}

    # 执行器状态：把线圈的某几路 DO 当成独立"设备"上报
    # 显式配置了就一定发，不受 only_devices 限制
    reports = _reports(mq)
    report_names = set()
    for rep in reports:
        vals = _actuator_values(cfg, state, rep['keys'])
        if vals:
            per_dev.setdefault(rep['name'], {}).update(vals)
            report_names.add(rep['name'])

    # 只写设备的记忆值（灯带）：取"最后写进去多少"，因为它不回读
    for rep in _reg_reports(mq):
        vals = _register_values(cfg, state, rep['device'])
        if vals:
            per_dev.setdefault(rep['name'], {}).update(vals)
            report_names.add(rep['name'])

    # 灯带按通道拆成独立"设备"（led_red1/led_blue2/...），仪表板每个旋钮绑一台
    for ch in _light_channels(mq):
        vals = _register_channel_value(cfg, state, ch['device'], ch['channel'])
        if vals:
            per_dev.setdefault(ch['name'], {}).update(vals)
            report_names.add(ch['name'])

    if not per_dev:
        return []

    flag = {'_mock': 1} if used_mock else {}

    if mode == 'gateway':
        want = _only_list(mq)
        if want:
            allowed = set(want) | report_names
            per_dev = {k: v for k, v in per_dev.items() if k in allowed}
        if not per_dev:
            return []
        payload = {}
        for dev, vals in per_dev.items():
            payload[dev] = [{'ts': ts, 'values': dict(vals)}]
        topic = mq.get('gateway_telemetry_topic') or 'v1/gateway/telemetry'
        return [(topic, payload)]

    flat = {}
    for dev, vals in per_dev.items():
        for ch, val in vals.items():
            flat[('%s%s%s' % (dev, SEP, ch)) if style == 'prefixed' else ch] = val
    flat.update(flag)
    topic = mq.get('telemetry_topic') or 'v1/devices/me/telemetry'
    return [(topic, flat)]


def flatten_state(state, style='prefixed'):
    """给 /api/mqtt/preview 用：看看这一轮打算发什么（不真的发）"""
    out = {}
    for item in (state or {}).get('sensors') or []:
        for v in item.get('values') or []:
            k = ('%s%s%s' % (item['key'], SEP, v['ch'])) if style == 'prefixed' else v['ch']
            out[k] = v.get('value')
    return out
