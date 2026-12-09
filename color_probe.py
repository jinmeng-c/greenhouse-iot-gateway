# -*- coding: utf-8 -*-
"""
灯带通道探测：逐个寄存器写 0x00FF / 0x0000，观察仿真里灯带的变化

用法（先在终端把网页服务停掉，释放串口）：
    cd D:\Docker\greenhouse
    python color_probe.py

每个寄存器会：
    1. 写 0x00FF（全亮）→ 停 3 秒（你观察灯带）
    2. 写 0x0000（熄灭）→ 停 1.5 秒
把"哪个寄存器 → 灯带哪个颜色/段"对应关系记下来，再回来告诉我。
"""
import sys
import time

sys.path.insert(0, r'D:\Docker\greenhouse')
import config_loader as C
from modbus_core import ModbusSession

SLAVE = 7
REGS = [0, 1, 2, 3, 4, 5]
VALUE = 0x00FF

cfg = C.load()
s = cfg['serial']
print('串口 %s @ %s' % (s['port'], s['baudrate']))
bus = ModbusSession(s['port'], int(s['baudrate']), timeout=0.8, retries=2)

try:
    for reg in REGS:
        print('\n>>> 寄存器 %d：写 0x%04X（全亮）—— 请看灯带' % (reg, VALUE))
        try:
            bus.write_register(SLAVE, reg, VALUE)
            print('    应答: %s' % bus.last_frame.hex(' ').upper())
        except Exception as e:
            print('    写失败（该寄存器可能不支持）: %s' % str(e)[:40])
        time.sleep(3.0)

        print('    写 0x0000（熄灭）')
        try:
            bus.write_register(SLAVE, reg, 0x0000)
        except Exception as e:
            print('    写失败: %s' % str(e)[:40])
        time.sleep(1.5)

    print('\n=== 测试结束 ===')
    print('请告诉我：每个寄存器点亮时，灯带是"整条亮"、"只有某段亮"、还是"某个颜色亮"？')
    print('例如："reg0 → 整条红色，reg1 → 整条绿色，reg2 → 整条蓝色" 这种。')
finally:
    bus.close()
