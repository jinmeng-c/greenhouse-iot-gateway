# -*- coding: utf-8 -*-
"""
Modbus RTU 基础库（针对本虚拟仿真环境加固）

支持功能码：
    01  读线圈          → ADAM-4150 的 DO0~DO9
    02  读离散输入      → ADAM-4150 的 DI0~DI7
    03  读保持寄存器    → 485 传感器
    05  写单个线圈      → 开关 DO

加固点（仿真助手会"延迟一帧 + 应答发两遍"）：
    * 每帧校验从站地址与功能码，不符即丢弃重来
    * 每次收发前后 drain() 排空缓冲
"""
import struct

import serial


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack('<H', crc)


class ModbusError(Exception):
    pass


class ModbusSession:
    def __init__(self, port='COM200', baudrate=9600, timeout=0.5, retries=3):
        self.ser = serial.Serial(port=port, baudrate=baudrate, bytesize=8,
                                 parity='N', stopbits=1, timeout=timeout)
        self.retries = retries
        self.tx = self.rx = self.stale = self.crc_err = 0
        self.last_frame = b''
        self.last_tx = b''          # 最近一次发出的请求帧（用于操作日志留痕）

    def close(self):
        if self.ser.is_open:
            self.ser.close()

    # ---------------- 底层 ----------------
    def drain(self, quiet=0.08):
        old = self.ser.timeout
        self.ser.timeout = quiet
        try:
            while True:
                b = self.ser.read(256)
                if not b:
                    return
                self.rx += len(b)
        finally:
            self.ser.timeout = old

    def _send(self, addr, func, payload: bytes = b''):
        body = struct.pack('>BB', addr, func) + payload
        frame = body + crc16(body)
        self.last_tx = frame
        self.ser.write(frame)
        self.tx += len(frame)
        return frame

    def _recv(self, addr, func):
        """读一帧数据应答（01/02/03 用），返回 (kind, frame)"""
        hdr = self.ser.read(3)
        if len(hdr) < 3:
            return None
        if hdr[1] & 0x80:
            return ('exc', hdr + self.ser.read(2))
        n = hdr[2]
        if n > 64:
            return None
        rest = self.ser.read(n + 2)
        if len(rest) < n + 2:
            return None
        self.rx += 3 + len(rest)
        return ('ok', hdr + rest)

    def _read_data(self, addr, func, payload: bytes, retries=None):
        retries = retries or self.retries
        for _ in range(retries):
            self.drain()
            self._send(addr, func, payload)
            for _ in range(4):
                got = self._recv(addr, func)
                if got is None:
                    break
                kind, frame = got
                if kind == 'exc':
                    raise ModbusError('从站 0x%02X 异常应答，异常码=0x%02X' % (addr, frame[2]))
                if frame[0] != addr or frame[1] != func:
                    self.stale += 1
                    continue
                if crc16(frame[:-2]) != frame[-2:]:
                    self.crc_err += 1
                    continue
                self.last_frame = frame
                self.drain()
                return frame[3:-2]
        raise ModbusError('从站 0x%02X 功能码 %02X 无有效应答' % (addr, func))

    # ---------------- 读 ----------------
    def read_coils(self, addr, start=0, count=8):
        data = self._read_data(addr, 0x01, struct.pack('>HH', start, count))
        bits = []
        for byte in data:
            for i in range(8):
                bits.append(bool(byte >> i & 1))
        return bits[:count]

    def read_discrete_inputs(self, addr, start=0, count=8):
        data = self._read_data(addr, 0x02, struct.pack('>HH', start, count))
        bits = []
        for byte in data:
            for i in range(8):
                bits.append(bool(byte >> i & 1))
        return bits[:count]

    def read_input_registers(self, addr, start=0, count=1):
        """功能码 04：读输入寄存器（部分光照/辐射传感器用它）"""
        payload = struct.pack('>HH', start, count)
        data = self._read_data(addr, 0x04, payload)
        n = min(count, len(data) // 2)
        return list(struct.unpack('>%dH' % n, data[:n * 2]))

    def read_registers(self, addr, start=0, count=1):
        data = self._read_data(addr, 0x03, struct.pack('>HH', start, count))
        return [(data[i] << 8) | data[i + 1] for i in range(0, len(data), 2)]

    # ---------------- 写 ----------------
    def _write_verify(self, addr, func, frame, err_msg):
        """
        发写指令并校验应答。
        注意：有的仿真设备（比如 7 号灯带）应答是"缩水版"——只有 7 字节而不是 8 字节，
        但 CRC 是按它自己的长度算的。所以这里按**实际收到的长度**校验 CRC，不死等 8 字节。
        """
        old_timeout = self.ser.timeout
        for _ in range(self.retries):
            self.drain()
            self.last_tx = frame
            self.ser.write(frame)
            self.tx += len(frame)
            self.ser.timeout = 0.35          # 应答可能偏短，别死等到超时
            try:
                resp = self.ser.read(8)
            finally:
                self.ser.timeout = old_timeout
            if not resp:
                continue
            if resp[0] != addr or resp[1] != func:
                self.stale += 1
                continue
            if len(resp) < 4:
                continue
            if crc16(resp[:-2]) != resp[-2:]:
                self.crc_err += 1
                continue
            self.last_frame = resp
            self.drain()
            return True
        raise ModbusError(err_msg)

    def write_register(self, addr, reg, value):
        """功能码 06：写单个保持寄存器（灯带亮度/颜色这类设备用）"""
        payload = struct.pack('>HH', reg, int(value) & 0xFFFF)
        body = struct.pack('>BB', addr, 0x06) + payload
        frame = body + crc16(body)
        return self._write_verify(addr, 0x06, frame,
                                  '写寄存器 %d 失败（从站 0x%02X）' % (reg, addr))

    def write_coils(self, addr, start, bits):
        """功能码 0F：一次写多个连续线圈（批量开关用，比逐个写快 6 倍）"""
        n = len(bits)
        data = bytearray((n + 7) // 8)
        for i, b in enumerate(bits):
            if b:
                data[i // 8] |= 1 << (i % 8)
        payload = struct.pack('>HHB', start, n, len(data)) + bytes(data)
        body = struct.pack('>BB', addr, 0x0F) + payload
        frame = body + crc16(body)
        return self._write_verify(addr, 0x0F, frame,
                                  '批量写线圈失败（从站 0x%02X）' % addr)

    def write_coil(self, addr, coil, on=True):
        """功能码 05：on=True → 0xFF00，on=False → 0x0000"""
        payload = struct.pack('>HH', coil, 0xFF00 if on else 0x0000)
        body = struct.pack('>BB', addr, 0x05) + payload
        frame = body + crc16(body)
        return self._write_verify(addr, 0x05, frame,
                                  '写线圈 %d 失败（从站 0x%02X）' % (coil, addr))
