# -*- coding: utf-8 -*-
"""
Modbus TCP 监控门面（兼容层）
=============================

真正的类设计在 `modbus_tcp.py`：
    ModbusTcpClient / Point(CoilPoint, DiscreteInputPoint, RegisterPoint, InputRegisterPoint)
    / SensorDevice / SensorHub

这个文件给 Flask 接口用，做两件额外的事：
    1. **连接复用**：同一目标（IP/端口/从站号）保持一条长连接，
       不要每次读到重新连 —— 很多仿真服务端（比如 MThings）受不了频繁建连，
       会被顶成"异常码 0x03 / 连接重置"。
    2. **失败重试**：整批点位都失败时，丢掉旧连接重连一次再读。
"""
import threading
import time

from modbus_tcp import (CoilPoint, DiscreteInputPoint, InputRegisterPoint,
                        ModbusError, ModbusTcpClient, RegisterPoint, SensorDevice)

__all__ = ['read_points', 'write_point', 'close_all', 'ModbusError',
           'ModbusTcpClient', 'SensorDevice', 'CoilPoint', 'DiscreteInputPoint',
           'RegisterPoint', 'InputRegisterPoint']

_CACHE = {}
_LOCK = threading.Lock()


def _key(host, port, unit):
    return (str(host), int(port), int(unit))


def _acquire(host, port, unit, timeout):
    """取（或建）一条可复用的连接"""
    k = _key(host, port, unit)
    with _LOCK:
        c = _CACHE.get(k)
        if c is not None and c.is_open():
            c.set_timeout(timeout)
            return c
    c = ModbusTcpClient(host, port, unit=unit, timeout=timeout)
    c.connect()
    with _LOCK:
        old = _CACHE.get(k)
        if old is not None and old.is_open():
            c.close()
            return old
        _CACHE[k] = c
    return c


def _drop(host, port, unit):
    k = _key(host, port, unit)
    with _LOCK:
        c = _CACHE.pop(k, None)
    if c is not None:
        c.close()


def close_all():
    """关掉所有缓存的连接（服务退出时用）"""
    with _LOCK:
        items = list(_CACHE.values())
        _CACHE.clear()
    for c in items:
        c.close()


def _make_point(i, spec):
    """按 {func, addr, count} 造出对应的点位对象（多态）"""
    func = int(spec.get('func') or 3)
    name = str(spec.get('name') or ('点位%d' % (i + 1)))
    addr = int(spec.get('addr') or 0)
    count = max(1, min(125, int(spec.get('count') or 1)))
    table = {1: CoilPoint, 2: DiscreteInputPoint, 3: RegisterPoint, 4: InputRegisterPoint}
    if func not in table:
        raise ModbusError('不支持的功能码：%d' % func)
    return table[func](name, addr, count)


def _empty(i, spec, err):
    return {'i': i, 'func': int(spec.get('func') or 3),
            'addr': int(spec.get('addr') or 0),
            'count': int(spec.get('count') or 1),
            'ok': False, 'tx': '', 'rx': '', 'error': err,
            'values': [], 'bits': []}


def _first_error(results):
    for r in results:
        if r.get('error'):
            return r['error']
    return '所有点位都读失败'


def read_points(host, port=502, unit=1, points=None, timeout=2.0):
    """读一批点位（兼容旧接口，返回结构没变）

    返回: {'ok': bool, 'error': 原因, 'ms': 耗时, 'results': [...]}
    """
    points = points or []
    try:
        dev = SensorDevice(unit, '从站%d' % unit)
        for i, p in enumerate(points):
            dev.add(_make_point(i, p))
    except ModbusError as e:
        return {'ok': False, 'error': str(e),
                'results': [_empty(i, p, str(e)) for i, p in enumerate(points)],
                'ms': 0}

    t0 = time.time()
    results, last_err = [], ''
    for attempt in (1, 2):                     # 整批失败就重连再试一次
        try:
            client = _acquire(host, port, unit, timeout)
            results = dev.read_all(client)
        except ModbusError as e:
            last_err = str(e)
            _drop(host, port, unit)
            continue
        if any(r['ok'] for r in results):
            last_err = ''
            break
        last_err = _first_error(results)
        _drop(host, port, unit)

    ms = int((time.time() - t0) * 1000)
    ok = any(r['ok'] for r in results)
    if not results:                            # 连不上，一个结果都没拿到
        results = [_empty(i, p, last_err or '连接失败') for i, p in enumerate(points)]
    return {'ok': ok, 'error': ('' if ok else (last_err or '读取失败')),
            'results': results, 'ms': ms}


def write_point(host, port=502, unit=1, func=3, addr=0, value=0, timeout=2.0):
    """写一个点位（01/05 写线圈，03/06 写保持寄存器），失败重连后再试一次"""
    func = int(func)
    if func == 1:
        p = CoilPoint('写入点', addr, 1)
    elif func == 3:
        p = RegisterPoint('写入点', addr, 1)
    else:
        raise ModbusError('只能写 01（线圈）或 03（保持寄存器）的点位，当前 %d' % func)
    dev = SensorDevice(unit, '从站%d' % unit)
    dev.add(p)

    last_err = None
    for attempt in (1, 2):
        try:
            client = _acquire(host, port, unit, timeout)
            return dev.write(client, '写入点', value)
        except ModbusError as e:
            last_err = e
            _drop(host, port, unit)
    raise ModbusError(str(last_err) if last_err else '写入失败')
