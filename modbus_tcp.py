# -*- coding: utf-8 -*-
"""
Modbus TCP 协议实现 —— 面向对象设计
=====================================

作业要求：「使用 ModbusTCP 协议，先设计类，再实现读写传感数据」

类设计（继承 / 组合 / 多态）：

    ModbusError(Exception)                  协议或通信异常

    ModbusTcpClient                         一条 Modbus TCP 连接
      ├ 负责 MBAP 帧封装/解析、事务号、异常码、统计
      ├ 读：read_coils / read_discrete_inputs / read_holding_registers / read_input_registers
      └ 写：write_coil / write_register / write_coils / write_registers

    Point                     (抽象基类)    一个数据点位
      ├ CoilPoint              线圈点位   (功能码 01 读 / 05 写)
      ├ RegisterPoint          保持寄存器 (功能码 03 读 / 06 写)
      └ InputRegisterPoint     输入寄存器 (功能码 04 读，只读)

    SensorDevice                            一台从站（一个 unit id）
      ├ 组合若干个 Point
      ├ read_all(client)      读这台设备的全部点位
      └ write(client, ...)    写这台设备的某个点位

    SensorHub                               多台设备的集线器
      ├ 组合一个 ModbusTcpClient + 若干个 SensorDevice
      └ poll() / write()      一次连接里把多台设备都读 / 写一遍
"""
import socket
import struct
import time

# Modbus 标准异常码
MODBUS_EXC = {
    1: '非法功能码', 2: '非法数据地址', 3: '非法数据值',
    4: '从站设备故障', 5: '确认（处理中）', 6: '从站设备忙',
    8: '存储奇偶校验错', 10: '网关路径不可用', 11: '网关目标无响应',
}


class ModbusError(Exception):
    """Modbus 通信 / 协议异常"""


# ======================================================================
#  一、通信层：一条 Modbus TCP 连接
# ======================================================================
class ModbusTcpClient(object):
    """Modbus TCP 客户端：封装 MBAP 帧收发，提供读/写方法

    典型用法：
        with ModbusTcpClient('10.201.73.77', 502, unit=1) as c:
            c.read_holding_registers(2, 2)   -> [24, 25]
            c.write_register(2, 100)
    """

    def __init__(self, host, port=502, unit=1, timeout=2.0):
        self.host = str(host)
        self.port = int(port)
        self.unit = int(unit)
        self.timeout = float(timeout)
        self.sock = None
        self._tid = 0                     # 事务号，自增
        # —— 统计与留痕（页面/日志用）——
        self.tx = 0
        self.rx = 0
        self.last_tx = b''
        self.last_rx = b''

    # ---------------- 连接管理 ----------------
    def connect(self):
        if self.sock is not None:
            return self
        try:
            self.sock = socket.create_connection((self.host, self.port),
                                                 timeout=self.timeout)
        except OSError as e:
            raise ModbusError('连接 %s:%d 失败：%s' % (self.host, self.port, e))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(self.timeout)
        return self

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def is_open(self):
        return self.sock is not None

    def set_timeout(self, timeout):
        """改超时（连接已建立时同时改 socket 的）"""
        self.timeout = float(timeout)
        if self.sock is not None:
            try:
                self.sock.settimeout(self.timeout)
            except OSError:
                pass

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()
        return False

    # ---------------- 底层：发一帧收一帧 ----------------
    def _recv_exact(self, n):
        buf = b''
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                raise ModbusError('等待应答超时（%g 秒）' % self.timeout)
            if not chunk:
                raise ModbusError('连接被对端关闭')
            buf += chunk
        return buf

    def _transact(self, func, payload):
        """发送一条 PDU 请求并返回应答里的数据区（已去掉从站号/功能码）"""
        self.connect()
        self._tid = (self._tid + 1) & 0xFFFF
        pdu = struct.pack('>B', func) + payload
        # MBAP: 事务号(2) 协议号(2)=0 长度(2) 从站号(1) + PDU
        frame = struct.pack('>HHH', self._tid, 0, len(pdu) + 1) \
            + struct.pack('>B', self.unit) + pdu
        self.last_tx = frame
        self.sock.sendall(frame)
        self.tx += len(frame)

        head = self._recv_exact(6)
        tid, proto, length = struct.unpack('>HHH', head)
        if proto != 0:
            raise ModbusError('协议标识不是 0（%d），可能不是 Modbus TCP' % proto)
        if not 2 <= length <= 260:
            raise ModbusError('长度字段异常（%d）' % length)
        body = self._recv_exact(length)
        self.last_rx = head + body
        self.rx += len(self.last_rx)

        if tid != self._tid:
            raise ModbusError('事务号不匹配（发 %d / 收 %d）' % (self._tid, tid))
        unit, rfunc = body[0], body[1]
        if unit != self.unit:
            raise ModbusError('从站号不匹配（发 %d / 收 %d）' % (self.unit, unit))
        if rfunc & 0x80:                       # 最高位置 1 = 异常应答
            code = body[2] if len(body) > 2 else 0
            raise ModbusError('从站异常应答 0x%02X（%s）'
                              % (code, MODBUS_EXC.get(code, '未知')))
        if rfunc != func:
            raise ModbusError('功能码不匹配（发 %d / 收 %d）' % (func, rfunc))
        return body[2:]                        # 去掉 从站号 + 功能码

    # ---------------- 读 ----------------
    def _read_bits(self, func, addr, count):
        data = self._transact(func, struct.pack('>HH', int(addr), int(count)))
        if not data:
            raise ModbusError('应答缺少字节数')
        bits = []
        for byte in data[1:1 + data[0]]:
            for k in range(8):
                bits.append((byte >> k) & 1)
        return bits[:int(count)]

    def _read_words(self, func, addr, count):
        data = self._transact(func, struct.pack('>HH', int(addr), int(count)))
        if not data:
            raise ModbusError('应答缺少字节数')
        raw = data[1:1 + data[0]]
        n = min(int(count), len(raw) // 2)
        return list(struct.unpack('>%dH' % n, raw[:n * 2]))

    def read_coils(self, addr, count=1):
        """功能码 01：读线圈，返回 0/1 列表"""
        return self._read_bits(1, addr, count)

    def read_discrete_inputs(self, addr, count=1):
        """功能码 02：读离散输入，返回 0/1 列表"""
        return self._read_bits(2, addr, count)

    def read_holding_registers(self, addr, count=1):
        """功能码 03：读保持寄存器，返回 16 位无符号整数列表"""
        return self._read_words(3, addr, count)

    def read_input_registers(self, addr, count=1):
        """功能码 04：读输入寄存器"""
        return self._read_words(4, addr, count)

    def read(self, func, addr, count=1):
        """按功能码统一入口（多态分派）"""
        table = {1: self.read_coils, 2: self.read_discrete_inputs,
                 3: self.read_holding_registers, 4: self.read_input_registers}
        if func not in table:
            raise ModbusError('不支持的功能码：%s' % func)
        return table[func](addr, count)

    # ---------------- 写 ----------------
    def write_coil(self, addr, on=True):
        """功能码 05：写单个线圈（0xFF00 开 / 0x0000 关）"""
        value = 0xFF00 if on else 0x0000
        data = self._transact(5, struct.pack('>HH', int(addr), value))
        if len(data) < 4:
            raise ModbusError('写线圈应答太短')
        return bool(on)

    def write_register(self, addr, value):
        """功能码 06：写单个保持寄存器"""
        data = self._transact(6, struct.pack('>HH', int(addr), int(value) & 0xFFFF))
        if len(data) < 4:
            raise ModbusError('写寄存器应答太短')
        return int(value) & 0xFFFF

    def write_coils(self, addr, bits):
        """功能码 15：写多个线圈"""
        n = len(bits)
        data = bytearray((n + 7) // 8)
        for i, b in enumerate(bits):
            if b:
                data[i // 8] |= 1 << (i % 8)
        payload = struct.pack('>HHB', int(addr), n, len(data)) + bytes(data)
        self._transact(15, payload)
        return n

    def write_registers(self, addr, values):
        """功能码 16：写多个保持寄存器"""
        vals = [int(v) & 0xFFFF for v in values]
        payload = struct.pack('>HHB', int(addr), len(vals), len(vals) * 2) \
            + struct.pack('>%dH' % len(vals), *vals)
        self._transact(16, payload)
        return len(vals)

    # ---------------- 统计 ----------------
    def stats(self):
        return {'tx': self.tx, 'rx': self.rx,
                'last_tx': self.last_tx.hex(' ').upper(),
                'last_rx': self.last_rx.hex(' ').upper()}


# ======================================================================
#  二、点位层：一个「数据点」（抽象基类 + 三个子类）
# ======================================================================
class Point(object):
    """数据点位（抽象基类）

    子类只负责两件事：怎么读、值怎么表示。这样加新类型不用改调用方（开闭原则）。
    """
    kind = 'point'
    func = 3

    def __init__(self, name, addr, count=1, unit=''):
        self.name = str(name)
        self.addr = int(addr)
        self.count = max(1, int(count))
        self.unit = str(unit)
        self.value = None
        self.updated_at = 0.0

    def read_from(self, client):
        """从客户端读一次，子类实现"""
        raise NotImplementedError

    def write_to(self, client, value):
        """往客户端写一次，子类实现"""
        raise ModbusError('点位「%s」不可写' % self.name)

    def is_writable(self):
        return False

    def to_dict(self):
        return {'name': self.name, 'kind': self.kind, 'func': self.func,
                'addr': self.addr, 'count': self.count, 'unit': self.unit,
                'value': self.value, 'writable': self.is_writable()}

    def __repr__(self):
        return '<%s %s addr=%d count=%d>' % (type(self).__name__, self.name,
                                             self.addr, self.count)


class CoilPoint(Point):
    """线圈点位：功能码 01 读 / 05 写，值是 0/1"""
    kind = 'coil'
    func = 1
    reader = 'read_coils'

    def read_from(self, client):
        self.value = getattr(client, self.reader)(self.addr, self.count)
        self.updated_at = time.time()
        return self.value

    def write_to(self, client, value):
        on = bool(int(value))
        client.write_coil(self.addr, on)
        self.value = [1 if on else 0]
        self.updated_at = time.time()
        return on

    def is_writable(self):
        return self.count == 1


class DiscreteInputPoint(CoilPoint):
    """离散输入点位：功能码 02，只读（继承 CoilPoint，只改读法并禁写）"""
    kind = 'discrete'
    func = 2
    reader = 'read_discrete_inputs'

    def is_writable(self):
        return False


class RegisterPoint(Point):
    """保持寄存器点位：功能码 03 读 / 06 写，支持换算系数"""
    kind = 'register'
    func = 3
    reader = 'read_holding_registers'

    def __init__(self, name, addr, count=1, unit='', scale=1.0):
        Point.__init__(self, name, addr, count, unit)
        self.scale = float(scale) or 1.0
        self.raw = []

    def read_from(self, client):
        self.raw = getattr(client, self.reader)(self.addr, self.count)
        if self.scale == 1:
            self.value = list(self.raw)          # 不做无谓的除法，保持整数显示
        else:
            self.value = [round(v / self.scale, 2) for v in self.raw]
        self.updated_at = time.time()
        return self.value

    def write_to(self, client, value):
        v = int(value) & 0xFFFF
        client.write_register(self.addr, v)
        self.raw = [v]
        self.value = [round(v / self.scale, 2)]
        self.updated_at = time.time()
        return v

    def is_writable(self):
        return self.count == 1


class InputRegisterPoint(RegisterPoint):
    """输入寄存器点位：功能码 04，只读（继承 RegisterPoint，改读法 + 禁写）"""
    func = 4
    reader = 'read_input_registers'

    def is_writable(self):
        return False


# ======================================================================
#  三、设备层：一台从站
# ======================================================================
class SensorDevice(object):
    """一台从站设备（一个 unit id）：组合若干数据点位"""

    def __init__(self, unit_id, name='', points=None):
        self.unit_id = int(unit_id)
        self.name = str(name or ('从站%d' % unit_id))
        self.points = list(points or [])
        self.online = False
        self.last_error = ''
        self.last_ms = 0

    def add(self, point):
        self.points.append(point)
        return self          # 支持链式： dev.add(p1).add(p2)

    def point(self, name):
        for p in self.points:
            if p.name == name:
                return p
        return None

    def read_all(self, client):
        """读这台设备的全部点位，返回逐点结果（含 TX/RX 帧）"""
        client.unit = self.unit_id
        t0 = time.time()
        results = []
        for i, p in enumerate(self.points):
            item = {'i': i, 'name': p.name, 'func': p.func, 'addr': p.addr,
                    'count': p.count, 'ok': False, 'tx': '', 'rx': '',
                    'error': '', 'values': [], 'bits': []}
            try:
                v = p.read_from(client)
                item['ok'] = True
                if isinstance(p, RegisterPoint):
                    item['values'] = v
                else:
                    item['bits'] = v
            except ModbusError as e:
                item['error'] = str(e)
                self.online = False
                self.last_error = str(e)
            item['tx'] = client.last_tx.hex(' ').upper()
            item['rx'] = client.last_rx.hex(' ').upper() if item['ok'] else ''
            results.append(item)
        self.last_ms = int((time.time() - t0) * 1000)
        self.online = any(r['ok'] for r in results) if results else False
        if self.online:
            self.last_error = ''
        return results

    def write(self, client, point_name, value):
        """写这台设备的某个点位"""
        client.unit = self.unit_id
        p = self.point(point_name)
        if p is None:
            raise ModbusError('设备「%s」没有点位「%s」' % (self.name, point_name))
        if not p.is_writable():
            raise ModbusError('点位「%s」不可写（可能是只读或多寄存器）' % point_name)
        v = p.write_to(client, value)
        return {'ok': True, 'name': p.name, 'value': v,
                'tx': client.last_tx.hex(' ').upper(),
                'rx': client.last_rx.hex(' ').upper()}

    def to_dict(self):
        return {'unit_id': self.unit_id, 'name': self.name, 'online': self.online,
                'last_error': self.last_error, 'last_ms': self.last_ms,
                'points': [p.to_dict() for p in self.points]}

    def __repr__(self):
        return '<SensorDevice unit=%d %s points=%d>' % (self.unit_id, self.name,
                                                        len(self.points))


# ======================================================================
#  四、集线器：多台设备，一条连接
# ======================================================================
class SensorHub(object):
    """多台从站的集线器：一条 TCP 连接里把 N 台设备都读/写一遍"""

    def __init__(self, host, port=502, timeout=2.0, devices=None):
        self.client = ModbusTcpClient(host, port, timeout=timeout)
        self.devices = list(devices or [])

    def add(self, device):
        self.devices.append(device)
        return self

    def device(self, unit_id):
        for d in self.devices:
            if d.unit_id == int(unit_id):
                return d
        return None

    def poll(self):
        """连一次，逐台设备读"""
        t0 = time.time()
        out = []
        try:
            self.client.connect()
            for d in self.devices:
                out.append({'unit_id': d.unit_id, 'name': d.name,
                            'results': d.read_all(self.client),
                            'ms': d.last_ms})
        except ModbusError as e:
            return {'ok': False, 'error': str(e), 'devices': out,
                    'ms': int((time.time() - t0) * 1000)}
        finally:
            self.client.close()
        ok = any(any(r['ok'] for r in d['results']) for d in out)
        return {'ok': ok, 'error': '', 'devices': out,
                'ms': int((time.time() - t0) * 1000)}

    def write(self, unit_id, point_name, value):
        """连一次，写一个点位"""
        d = self.device(unit_id)
        if d is None:
            raise ModbusError('没有从站 %s' % unit_id)
        try:
            self.client.connect()
            return d.write(self.client, point_name, value)
        finally:
            self.client.close()
