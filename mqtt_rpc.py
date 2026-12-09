# -*- coding: utf-8 -*-
"""ThingsBoard RPC 方法注册表 + 温室网关默认执行器控制

结构上刻意拆成两层：

    MqttLink（传输）  --on_rpc-->  RpcRouter（注册表）  -->  具体 handler

以后要加新方法，只要写一个 `@router.register('方法名')` 的函数，**不用动传输层**。

默认支持的方法（不区分大小写）：

| 方法 | 参数 | 作用 |
|---|---|---|
| setLight / setColor | {"channel":0-4, "value":0-255} | 控灯带某个通道的亮度 |
| setLight（数组形式） | {"values":[255,0,128,0,255]}   | 一次写多个通道 |
| setAll | {"value":0-255} | 灯带全部通道写同一个值 |
| setDO / setCoil | {"channel":0-6, "on":true} | 控 7 路继电器（水肥机/风扇…） |
| setState | {"state":true} | 兼容 ThingsBoard 仪表板按钮的默认方法名 |
| getState | {} | 回读当前执行器状态（按钮旁边显示用） |
| ping | {} | 连通性测试，回 {"ok":true,"pong":true} |

"按钮超时"的两个常见原因，这里都处理了：
  1. 收到 RPC 不回 response —— MqttLink 一定会回；
  2. 回错话题（网关设备要回 v1/gateway/rpc）—— MqttLink 按来路自动选。
"""


def _pick(params, *names, **kw):
    """从参数字典里按候选名取第一个非 None 的值"""
    default = kw.get('default')
    for n in names:
        if n in params and params[n] is not None:
            return params[n]
    return default


def _as_int(v, name, lo=None, hi=None):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError('%s 必须是整数（当前 %r）' % (name, v))
    if lo is not None and n < lo:
        raise ValueError('%s 不能小于 %d（当前 %d）' % (name, lo, n))
    if hi is not None and n > hi:
        raise ValueError('%s 不能大于 %d（当前 %d）' % (name, hi, n))
    return n


def _as_bool(v, default=False):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v).strip().lower() in ('1', 'true', 'on', 'yes', '开', '打开', '开启')


class RpcRouter:
    """方法名 -> 处理函数 的注册表"""

    def __init__(self):
        self._map = {}

    def register(self, *names):
        def deco(fn):
            for n in names:
                self._map[str(n).strip().lower()] = fn
            return fn
        return deco

    def methods(self):
        return sorted(self._map)

    def has(self, method):
        return str(method or '').strip().lower() in self._map

    def dispatch(self, method, params, ctx=None):
        key = str(method or '').strip().lower()
        fn = self._map.get(key)
        if fn is None:
            return {'ok': False,
                    'error': '不支持的方法 %r（可用：%s）' % (method, ', '.join(self.methods()))}
        if params is None:
            params = {}
        if not isinstance(params, dict):
            params = {'value': params}
        try:
            res = fn(params, ctx or {})
        except Exception as e:
            return {'ok': False, 'error': str(e), 'method': method}
        if res is None:
            res = {'ok': True}
        elif not isinstance(res, dict):
            res = {'ok': True, 'result': res}
        res.setdefault('ok', True)
        res.setdefault('method', method)
        return res


# ---------------------------------------------------------------- 默认处理器
def _find_light(gh, params):
    """定位要写的寄存器型灯具设备（默认第一台可控寄存器设备 = 灯带）"""
    name = _pick(params, 'device', 'deviceName', 'dev')
    if name:
        return name
    for d in gh.cfg.get('devices') or []:
        if d.get('type') == 'register' and d.get('controllable'):
            return d['device_name']
    return None


def _is_mock(gh):
    return bool(getattr(gh, 'mqtt_mock', False))


def install_defaults(router, gh):
    """把温室网关的执行器控制挂到 router 上（gh = Greenhouse 实例）"""
    if getattr(router, '_gh_installed', None) is gh:
        return router
    router._gh_installed = gh

    # ---------------- 灯带：单通道 ----------------
    @router.register('setlight', 'set_light', 'setcolor', 'set_color',
                     'setbrightness', 'set_brightness', 'setlamp')
    def _rpc_set_light(params, ctx):
        dev = _find_light(gh, params)
        if not dev:
            raise ValueError('配置里没有可写的灯具设备')

        # 数组形式：{"values": [255,0,128,0,255]} 一次写多个通道
        values = _pick(params, 'values', 'colors', 'channels_values')
        if isinstance(values, (list, tuple)):
            done = []
            for ch, val in enumerate(values):
                v = _as_int(val, 'values[%d]' % ch, 0, 65535)
                if _is_mock(gh):
                    done.append({'channel': ch, 'value': v, 'mock': True})
                    continue
                r = gh.set_register(dev, v, ch)
                done.append({'channel': ch, 'value': v, 'reg': r.get('reg')})
            return {'ok': True, 'device': dev, 'written': done,
                    'mock': True if _is_mock(gh) else False}

        ch = _as_int(_pick(params, 'channel', 'ch', 'index', default=0), 'channel', 0, 63)
        val = _as_int(_pick(params, 'value', 'brightness', 'level', 'v',
                            default=0), 'value', 0, 65535)
        if _is_mock(gh):
            return {'ok': True, 'mock': True, 'device': dev,
                    'channel': ch, 'value': val}
        r = gh.set_register(dev, val, ch)
        return {'ok': True, 'device': dev, 'channel': r.get('channel', ch),
                'channel_name': r.get('channel_name'), 'reg': r.get('reg'),
                'value': val}

    # ---------------- 灯带：全通道 ----------------
    @router.register('setall', 'set_all', 'setlightall')
    def _rpc_set_all(params, ctx):
        dev = _find_light(gh, params)
        if not dev:
            raise ValueError('配置里没有可写的灯具设备')
        val = _as_int(_pick(params, 'value', 'brightness', 'level', default=0),
                      'value', 0, 65535)
        if _is_mock(gh):
            return {'ok': True, 'mock': True, 'device': dev, 'value': val}
        r = gh.set_register_all(dev, val)
        return {'ok': True, 'device': dev, 'value': val, 'result': r}

    # ---------------- 继电器：单路 ----------------
    @router.register('setdo', 'set_do', 'setcoil', 'setcoils', 'setrelay',
                     'setoutput')
    def _rpc_set_do(params, ctx):
        ctl = gh.controller_dev()
        if ctl is None:
            raise ValueError('配置里没有可控的线圈设备')
        ch = _as_int(_pick(params, 'channel', 'ch', 'index', default=0), 'channel', 0, 63)
        on = _as_bool(_pick(params, 'on', 'state', 'value', 'enable'), True)
        if _is_mock(gh):
            return {'ok': True, 'mock': True, 'channel': ch, 'on': on}
        r = gh.set_do(ch, on)
        return {'ok': True, 'channel': ch, 'on': on, 'result': r}

    # ---------------- ThingsBoard 按钮默认方法 ----------------
    @router.register('setstate')
    def _rpc_set_state(params, ctx):
        """仪表板 RPC 按钮最常见的默认方法

        - 给了 channel 且 device 是线圈设备 → 走继电器
        - 否则 → 灯带全通道 255/0（课程演示用灯带）
        """
        state = _as_bool(_pick(params, 'state', 'on', 'value'), True)
        dev = _pick(params, 'device', 'deviceName')

        if dev:
            for d in gh.cfg.get('devices') or []:
                if d.get('device_name') == dev:
                    if d.get('type') == 'coil':
                        ch = _as_int(_pick(params, 'channel', 'ch', default=0),
                                     'channel', 0, 63)
                        if _is_mock(gh):
                            return {'ok': True, 'mock': True, 'channel': ch, 'on': state}
                        gh.set_do(ch, state)
                        return {'ok': True, 'device': dev, 'channel': ch, 'on': state}
                    val = 255 if state else 0
                    if _is_mock(gh):
                        return {'ok': True, 'mock': True, 'device': dev, 'value': val}
                    gh.set_register_all(dev, val)
                    return {'ok': True, 'device': dev, 'value': val}

        # 没指定设备：默认控灯带
        light = _find_light(gh, {})
        if not light:
            raise ValueError('配置里没有可写的灯具设备，请用 setDO 指定通道')
        ctl = gh.controller_dev()
        if ctl is not None and _pick(params, 'channel', 'ch') is not None:
            ch = _as_int(_pick(params, 'channel', 'ch'), 'channel', 0, 63)
            if _is_mock(gh):
                return {'ok': True, 'mock': True, 'channel': ch, 'on': state}
            gh.set_do(ch, state)
            return {'ok': True, 'channel': ch, 'on': state}

        val = 255 if state else 0
        if _is_mock(gh):
            return {'ok': True, 'mock': True, 'device': light, 'value': val}
        gh.set_register_all(light, val)
        return {'ok': True, 'device': light, 'value': val}

    # ---------------- 回读状态 ----------------
    @router.register('getstate', 'state', 'getstatus', 'status')
    def _rpc_get_state(params, ctx):
        st = getattr(gh, 'state', None) or {}
        regs = {}
        for dev, chans in (st.get('reg_values') or {}).items():
            regs[dev] = {str(k): v for k, v in (chans or {}).items()}
        return {
            'ok': True,
            'online': bool(st.get('online')),
            'do': {d.get('name'): bool(d.get('on')) for d in (st.get('do') or [])},
            'reg_values': regs,
            'mock': _is_mock(gh),
        }

    # ---------------- ThingsBoard Switch Control 默认方法：setValue / getValue ----------------

    def _params_dict(params):
        """把 params 统一成 dict（兼容 bool/int/None）"""
        if params is None:
            return {}
        if isinstance(params, dict):
            return params
        return {'_raw': params}

    def _resolve_do_channel(target_name, params, ctx):
        """根据子设备名 / 设备名 / 通道号，解析出 DO 通道

        优先级：params.channel → 子设备名 → params.device → ctx.device
        """
        p = _params_dict(params)
        ch = _pick(p, 'channel', 'ch', 'index')
        if ch is not None:
            return int(ch)

        mq = gh.cfg.get('mqtt') or {}
        actuator_reports = mq.get('actuator_reports') or []
        ctl = gh.controller_dev()
        ctl_keys = (ctl or {}).get('telemetry_key') or []

        search_name = target_name or _pick(p, 'device', 'deviceName', 'dev') or ctx.get('device', '')
        if not search_name:
            return None

        for rep in actuator_reports:
            if rep.get('name') == search_name:
                keys = rep.get('keys') or []
                for k in keys:
                    try:
                        return ctl_keys.index(k)
                    except ValueError:
                        pass
        return None

    def _resolve_light_target(name):
        """子设备名 → 灯带通道 {device, channel}（配置里 light_channels 定义）"""
        if not name:
            return None
        for item in (gh.cfg.get('mqtt') or {}).get('light_channels') or []:
            if not isinstance(item, dict):
                continue
            if str(item.get('name') or '').strip() != name:
                continue
            try:
                return {'device': str(item.get('device') or '').strip(),
                        'channel': int(item.get('channel'))}
            except (TypeError, ValueError):
                return None
        return None

    @router.register('setvalue')
    def _rpc_set_value(params, ctx):
        """ThingsBoard Switch Control 默认的"设值"方法

        - 子设备（alarm_light1~4）从 ctx.device 自动路由到对应 DO 通道
        - params 可以是 boolean（Switch Control 默认）或 {"value": bool} 字典
        """
        target_device = ctx.get('device', '')

        # 灯带通道（Knob / 滑块）：params 直接是 0-255 的数字
        light = _resolve_light_target(target_device)
        if light is not None:
            p = _params_dict(params)
            raw = params if isinstance(params, (int, float)) and not isinstance(params, bool) \
                else _pick(p, 'value', 'level', 'brightness', '_raw')
            val = _as_int(raw, 'value', 0, 65535)
            if _is_mock(gh):
                return {'ok': True, 'mock': True, 'device': target_device,
                        'channel': light['channel'], 'value': val}
            gh.set_register(light['device'], val, light['channel'])
            return {'ok': True, 'device': target_device,
                    'channel': light['channel'], 'value': val}

        ch = _resolve_do_channel(target_device, params, ctx)

        if ch is None:
            raise ValueError(
                '找不到对应的 DO 通道：请在 ThingsBoard 给子设备建立关联关系，'
                '或在参数里加 {"channel":0}（当前 device=%r, params=%r）'
                % (target_device, params))

        # Switch Control 默认直接传 boolean；也支持 {"value": true} 字典
        if isinstance(params, bool):
            on = params
        elif isinstance(params, (int, float)):
            on = bool(params)
        else:
            on = _as_bool(_pick(_params_dict(params), 'value', 'state', 'on', 'enabled'), False)

        if _is_mock(gh):
            return {'ok': True, 'mock': True, 'channel': ch, 'on': on}
        r = gh.set_do(ch, on)
        return {'ok': True, 'channel': ch, 'on': on, 'device': target_device,
                'result': r}

    @router.register('getvalue', 'get_value', 'readvalue', 'read_value')
    def _rpc_get_value(params, ctx):
        """ThingsBoard Switch Control 默认的"读值"方法

        子设备（alarm_light1~4）→ 返回布尔值（True/False）
        没指定设备 → 返回完整状态字典
        """
        target_device = ctx.get('device', '')

        # 灯带通道：返回该通道的记忆值（数字，旋钮直接可用）
        light = _resolve_light_target(target_device)
        if light is not None:
            rv = ((getattr(gh, 'state', None) or {}).get('reg_values') or {}) \
                .get(light['device']) or {}
            for cand in (light['channel'], str(light['channel'])):
                if cand in rv:
                    try:
                        return float(rv[cand])
                    except (TypeError, ValueError):
                        break
            return 0.0

        ch = _resolve_do_channel(target_device, params, ctx)

        if ch is not None:
            st = getattr(gh, 'state', None) or {}
            do_list = st.get('do') or []
            do = do_list[ch] if 0 <= ch < len(do_list) else {}
            return bool(do.get('on', False))

        st = getattr(gh, 'state', None) or {}
        regs = {}
        for dev, chans in (st.get('reg_values') or {}).items():
            regs[dev] = {str(k): v for k, v in (chans or {}).items()}
        return {
            'ok': True,
            'online': bool(st.get('online')),
            'do': {d.get('name'): bool(d.get('on')) for d in (st.get('do') or [])},
            'reg_values': regs,
            'mock': _is_mock(gh),
        }

    # ---------------- 连通性 ----------------
    @router.register('ping')
    def _rpc_ping(params, ctx):
        return {'ok': True, 'pong': True, 'mock': _is_mock(gh)}

    return router
