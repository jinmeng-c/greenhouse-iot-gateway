# -*- coding: utf-8 -*-
import json
import urllib.error
import urllib.request


def post(url, payload):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'},
                                 method='POST')
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print('HTTP %s  %s' % (r.status, r.read().decode()))
    except urllib.error.HTTPError as e:
        print('HTTP %s  %s' % (e.code, e.read().decode()))


base = 'http://127.0.0.1:8000/api/control'
print('--- 正常参数（设备离线，应返回可读错误而非崩溃）---')
post(base, {'ch': 3, 'on': True})
print('--- 通道越界 ch=9 ---')
post(base, {'ch': 9, 'on': True})
print('--- 缺少 ch ---')
post(base, {'on': True})
