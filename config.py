# -*- coding: utf-8 -*-
"""
应用级常量（设备台账已迁移到 config.yaml，改设备请用网页「⚙ 设备配置」）
"""

APP_NAME = '温室网关'
APP_VERSION = 'v1.7.0'      # 页面右下角显示，用来确认版本
                            # v1.7.0 = 新增 MQTT 上报 ThingsBoard（遥测 + RPC 控制）
                            # v1.6.0 = TCP 融合进主干前的上一版
WEB_PORT = 8000             # 网页端口（可用 --port 覆盖）
