# -*- coding: utf-8 -*-
"""Modbus TCP 线圈模块（独立链路）
==================================

只负责“一台 TCP 线圈设备”的读与写，刻意不碰：

- 串口总线 / 主控制器 state['do']
- 门锁（人脸、自动上锁、反相）
- 联动规则、告警快照
- ThingsBoard 遥测

这样 MThings 那边断线、超时、异常码，都只影响 TCP 卡片自己，
不会再把串口控制器刚读到的 bits 覆盖成 None。

设备字典来自 config_loader 规范化后的 devices 项，用到的字段：
    ip / port / slave_addr / reg_addr / reg_count / display_names
"""
import time

import tcp_monitor as TCP

DEFAULT_TIMEOUT = 2.0


def _timeout(dev, timeout=None):
    if timeout is not None:
        return float(timeout)
    try:
        return float(dev.get('tcp_timeout') or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT


def _channel_name(dev, ch):
    names = dev.get('display_names') or []
    if 0 <= ch < len(names) and names[ch]:
        return str(names[ch])
    return '通道%d' % (ch + 1)


def state(dev, bits=None, error='', tx='', rx='', ms=0):
    """把位列表整理成前端好用的结构（写操作也能用 bits=None 生成空状态）"""
    count = max(1, int(dev.get('reg_count') or 1))
    chs = []
    for i in range(count):
        on = bool(bits[i]) if bits is not None and i < len(bits) else False
        chs.append({'ch': i, 'name': _channel_name(dev, i), 'on': on})
    return {
        'device': dev.get('device_name', ''),
        'ok': bits is not None and not error,
        'error': error,
        'tx': tx or '',
        'rx': rx or '',
        'ms': ms,
        'chs': chs,
    }


def read(dev, timeout=None):
    """读整台设备的线圈，返回 {'ok','bits','tx','rx','error','ms'}"""
    base = int(dev.get('reg_addr') or 0)
    count = max(1, int(dev.get('reg_count') or 1))
    point = {'func': 1, 'addr': base, 'count': count, 'name': dev.get('display_name') or '线圈'}
    r = TCP.read_points(dev.get('ip'), dev.get('port') or 502,
                        dev.get('slave_addr') or 1, [point], _timeout(dev, timeout))
    res = (r.get('results') or [{}])[0]
    bits = res.get('bits') or []
    ok = bool(r.get('ok')) and bool(bits)
    return {
        'ok': ok,
        'bits': [bool(b) for b in bits] if ok else None,
        'tx': res.get('tx', ''),
        'rx': res.get('rx', ''),
        'error': '' if ok else (res.get('error') or r.get('error') or 'TCP 读取失败'),
        'ms': r.get('ms', 0),
    }


def write(dev, ch, on, timeout=None):
    """写单路线圈（功能码 05），失败抛 ValueError，调用方决定怎么提示"""
    count = max(1, int(dev.get('reg_count') or 1))
    ch = int(ch)
    if ch < 0 or ch >= count:
        raise ValueError('通道 %d 超出范围（0~%d）' % (ch, count - 1))
    addr = int(dev.get('reg_addr') or 0) + ch
    tx = rx = ''
    try:
        r = TCP.write_point(dev.get('ip'), dev.get('port') or 502,
                            dev.get('slave_addr') or 1, 1, addr,
                            bool(on), _timeout(dev, timeout))
        if isinstance(r, dict):
            tx = r.get('tx', '')
            rx = r.get('rx', '')
    except TCP.ModbusError as e:
        raise ValueError('TCP 写入失败：%s' % e)
    except (OSError, ValueError) as e:
        raise ValueError('TCP 连接失败：%s' % e)
    return {'ok': True, 'device': dev.get('device_name', ''), 'ch': ch,
            'on': bool(on), 'addr': addr, 'tx': tx, 'rx': rx,
            'ts': time.strftime('%H:%M:%S')}


def write_all(dev, on, timeout=None):
    """写整台设备的线圈：逐路 05，返回每路结果"""
    count = max(1, int(dev.get('reg_count') or 1))
    states, tx, rx = [], '', ''
    for i in range(count):
        try:
            r = write(dev, i, on, timeout)
        except ValueError as e:
            raise ValueError('第 %d 路：%s' % (i + 1, e))
        tx, rx = r.get('tx', '') or tx, r.get('rx', '') or rx
        states.append(bool(on))
    return {'ok': True, 'device': dev.get('device_name', ''),
            'states': states, 'mode': '逐路 05', 'tx': tx, 'rx': rx}
