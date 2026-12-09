# -*- coding: utf-8 -*-
"""
诊断脚本：按 config.yaml 逐项探测所有设备（含控制器 DO/DI）
用法：  python probe.py
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_LIBS = os.path.join(_HERE, 'libs')
if os.path.isdir(_LIBS):
    sys.path.insert(0, _LIBS)

import config_loader as C
from modbus_core import ModbusSession

cfg = C.load()
s = cfg['serial']
print('=== 配置文件 %s ===' % C.CONFIG_PATH)
print('=== 串口 %s @ %d 8N1  周期 %ss ===' % (s['port'], s['baudrate'], s['poll_interval']))

bus = ModbusSession(s['port'], int(s['baudrate']), timeout=float(s['timeout']))
try:
    for d in cfg['devices']:
        if d['type'] == 'coil':
            print('\n[控制器] %s  从站 0x%02X  线圈基址 %d(0x%02X)  通道 %d'
                  % (d['display_name'], d['slave_addr'], d['reg_addr'],
                     d['reg_addr'], d['reg_count']))
            try:
                bits = bus.read_coils(d['slave_addr'], d['reg_addr'], d['reg_count'])
                print('  DO 帧=%s' % bus.last_frame.hex(' ').upper())
                for i, b in enumerate(bits):
                    nm = d['display_names'][i] if i < len(d['display_names']) else 'ch%d' % i
                    print('    DO%d %-12s %s' % (i, nm, '运行中' if b else '已停止'))
            except Exception as e:
                print('  DO 读取失败: %s' % e)
        else:
            print('\n[传感器] %s  从站 0x%02X  寄存器 %d+%d  除数 %s'
                  % (d['display_name'], d['slave_addr'], d['reg_addr'],
                     d['reg_count'], d['scale']))
            try:
                vals = bus.read_registers(d['slave_addr'], d['reg_addr'], d['reg_count'])
                print('  帧=%s' % bus.last_frame.hex(' ').upper())
                for i, raw in enumerate(vals):
                    key = d['telemetry_key'][i] if i < len(d['telemetry_key']) else 'v%d' % i
                    unit = d['units'][i] if i < len(d['units']) else ''
                    print('    %-12s = %-8s %-6s (raw %d)'
                          % (key, round(raw / d['scale'], 1), unit, raw))
            except Exception as e:
                print('  读取失败: %s' % e)
finally:
    bus.close()
