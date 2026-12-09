# -*- coding: utf-8 -*-
"""
温室网关 Web 界面

    python app.py                 # 默认端口取 config.yaml（网页端口见 config.py）
    python app.py --port 8001
    python app.py --interval 3    # 临时改采集周期（不写回配置文件）

接口：
    GET  /api/status          当前采集结果
    GET  /api/log             操作记录
    GET  /api/config          读取 config.yaml（设备台账）
    POST /api/config          保存配置（校验 + 自动备份 + 热生效）
    POST /api/config/restore  恢复最近一次备份
    GET  /api/config/backups  备份列表
    POST /api/control         {"ch":3,"on":true}     单个 DO
    POST /api/all             {"on":true}            全部执行器
"""
import math
import os
import sys
import time

# 便携模式：同级有 libs/ 目录时优先从那里加载依赖（打包发给别人时无需 pip install）
_LIBS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'libs')
if os.path.isdir(_LIBS):
    sys.path.insert(0, _LIBS)

# ---- 解释器守护 ----
# 人脸识别要 torch，而系统 Python 3.10 装不上（c10.dll 加载失败）。
# 被用错解释器拉起时（直接 python app.py、或点编辑器右上角 ▶），
# 自动换成 conda 的 OpenCV 环境重启一次，否则会出现"网页能开、人脸验证永远失败"。
# 换机器时用环境变量 GH_PYTHON 指定一个装了 torch 的解释器即可，
# 例如：set GH_PYTHON=D:\Python311\python.exe
_CONDA_PY = os.environ.get('GH_PYTHON', r'D:\Aanconda\envs\OpenCV\python.exe')


def _has_torch():
    import importlib.util
    try:
        return importlib.util.find_spec('torch') is not None
    except (ImportError, ValueError):
        return False


if (not _has_torch() and os.path.isfile(_CONDA_PY)
        and os.environ.get('GH_SWITCHED') != '1'
        and os.path.normcase(sys.executable) != os.path.normcase(_CONDA_PY)):
    import subprocess
    print('当前解释器 %s 里没有 torch，改用 %s 启动…' % (sys.executable, _CONDA_PY))
    os.environ['GH_SWITCHED'] = '1'
    raise SystemExit(subprocess.call([_CONDA_PY] + sys.argv))

import auth
import auth_api
import config
import config_loader as C
import door_api
import media_api
import media_hub
import mqtt_rpc
import plant_api
import plate_api
import rules as R
import tcp_monitor as TCP
import web_common
from flask import Flask, jsonify, render_template, request

from controller import Greenhouse

# ==========================================================
#  想换显示哪个页面，只改下面这一行（改完重启 python app.py）
# ==========================================================
PAGE = 'index_v2.html'      # 粉色马卡龙版；换成 'index_v2.html' 就是深色·左侧栏版
# ==========================================================

KEY_CN = {'temperature': '温度', 'humidity': '湿度', 'co2': 'CO₂',
          'N': '氮', 'P': '磷', 'K': '钾', 'light': '光照'}

app = Flask(__name__)
# 改模板不用重启：Flask 的 templates_auto_reload 默认跟随 debug，debug=False 时
# 会把模板缓存住 —— 改了 templates/*.html 不重启死活不生效（今天踩过这个坑）
app.config['TEMPLATES_AUTO_RELOAD'] = True
# 登录会话签名密钥（auth.yaml 里持久化，重启不掉线）
app.secret_key = auth.secret_key()
# 会话 / admin 的有效期都从 auth.yaml 读（默认 12 小时）：
# 期间刷新页面不掉管理员身份，到期或退出登录则真的失效
app.config['PERMANENT_SESSION_LIFETIME'] = auth.session_ttl()
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# 只读的 POST 接口：登录即可，不要求人脸验证
# 全局权限闸门（登录 / pending 只读 / 人脸验证）见 web_common.install_guard
web_common.install_guard(app, readonly_post={'/api/tcp/read', '/api/face/verify',
                                             '/api/plant/predict',
                                             '/api/plant/predict_path',
                                             '/api/plant/samples',
                                             '/api/plant/sample'})


# ---------------------------------------------------------------- 蓝图注册
app.register_blueprint(auth_api.bp)
app.register_blueprint(plate_api.bp)
app.register_blueprint(door_api.bp)
app.register_blueprint(plant_api.bp)
app.register_blueprint(media_api.bp)


gh = Greenhouse()
web_common.bind_gateway(gh)
plant_api.autostart(gh.cfg.get('plant') or {})


def _rule_rows():
    """把规则整理成网页表格要用的结构（支持多条件 OR）"""
    rows = []
    for r in gh.cfg.get('rules', []):
        if r.get('mode') == 'map':
            src = r['source']
            tgt = r['target']
            tname = _light_channel_name(tgt.get('device'), tgt.get('channel'))
            rows.append({
                'name': r['name'],
                'mode': 'map',
                'enabled': r.get('enabled', True),
                'active': gh._rule_state.get(r['name'], {}).get('active', False),
                'cond': '%s %g~%g' % ('/'.join(KEY_CN.get(k, k) for k in src['keys']),
                                      r['input'][0], r['input'][1]),
                'action': '%s %d~%d' % (tname, r['output'][0], r['output'][1]),
                'release': '按数值线性下发',
            })
            continue
        conds, rels = [], []
        for i, g in enumerate(r.get('groups', [])):
            src = g['source']
            who = '/'.join(KEY_CN.get(k, k) for k in src['keys'])
            if g.get('neg'):
                who += '(非)'
            txt = '%s %s' % (who, R.cond_text(g['trigger']))
            conds.append(txt if i == 0
                         else (('且 ' if g.get('join') == 'and' else '或 ') + txt))
            if g.get('release'):
                rels.append('%s %s' % (who, R.cond_text(g['release'])))
            else:
                rels.append('%s 恢复正常' % who)
        acts = []
        for t in r['targets']:
            if t['kind'] == 'coil':
                acts.append('%s %s' % ('打开' if t.get('on', True) else '关闭',
                                       _do_name(t['channel'])))
            else:
                acts.append('%s 通道%d = %d' % (t.get('device'), t['channel'], t.get('value', 0)))
        rows.append({
            'name': r['name'],
            'enabled': r.get('enabled', True),
            'active': gh._rule_state.get(r['name'], {}).get('active', False),
            'cond': ' '.join(conds),
            'action': '、'.join(acts),
            'release': ' 且 '.join(rels),
        })
    return rows


def _unit_for(device_name, keys):
    """按设备配置取通道单位（℃ / %RH / ppm / mg/kg …）"""
    for d in gh.cfg.get('devices', []):
        if d['device_name'] != device_name:
            continue
        units = d.get('units') or []
        tkeys = d.get('telemetry_key') or []
        for k in keys:
            if k in tkeys:
                idx = tkeys.index(k)
                if idx < len(units) and units[idx]:
                    return units[idx]
        # 取不到就用第一个非空单位
        for u in units:
            if u:
                return u
    return ''


def _light_channel_name(device_name, ch):
    d = next((x for x in gh.cfg.get('devices', [])
              if x['device_name'] == device_name), None)
    if d is None:
        return '%s 通道%d' % (device_name, ch)
    names = d.get('write_channels') or []
    return names[ch] if ch < len(names) else '%s 通道%d' % (
        d.get('display_name', device_name), ch)


def _do_name(ch):
    ctl = gh.controller_dev()
    if ctl and ch < len(ctl.get('display_names', [])):
        return ctl['display_names'][ch]
    return 'DO%d' % ch


def _json_safe(obj, depth=0):
    """把 state 里可能出现的不合规值（NaN/inf/bytes/奇怪对象）转成可序列化形式，
    避免某个异常值把 /api/status 打成 500（页面就会误报"服务断开"）。"""
    if depth > 8:
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _json_safe(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v, depth + 1) for v in obj]
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, bytes):
        return obj.hex(' ').upper()
    return str(obj)


def _page_ctx():
    """两个页面共用的模板变量（线圈通道名、灯具、串口参数）"""
    ctl = gh.controller_dev()
    do_channels = []
    if ctl:
        do_channels = [(i, ctl['display_names'][i] if i < len(ctl['display_names'])
                        else 'DO%d' % i) for i in range(ctl['reg_count'])]
    lights = [d for d in gh.cfg['devices'] if d.get('category') == 'light']
    return dict(app_version=config.APP_VERSION,
                started=gh.started_at,
                do_channels=do_channels,
                reg_devices=lights,
                do_base=ctl['reg_addr'] if ctl else 0,
                slave=ctl['slave_addr'] if ctl else 0,
                baud=gh.cfg['serial']['baudrate'],
                port=gh.cfg['serial']['port'],
                interval=gh.cfg['serial']['poll_interval'])


@app.get('/')
def index():
    """只渲染 PAGE 指定的那一个页面（换页面改文件顶部的 PAGE 常量，然后重启）"""
    return render_template(PAGE, **_page_ctx())


@app.post('/api/tcp/read')
def api_tcp_read():
    """Modbus TCP 读一次（只读监控）

    请求：{"host":"10.201.73.77","port":502,"unit":1,"timeout":2,
           "points":[{"func":3,"addr":2,"count":1}, ...]}
    """
    data = request.get_json(silent=True) or {}
    host = str(data.get('host') or '').strip()
    if not host:
        return jsonify({'ok': False, 'error': '缺少 host（IP 地址）'}), 400
    try:
        port = int(data.get('port') or 502)
        unit = int(data.get('unit') or 1)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '端口 / 从站号必须是整数'}), 400
    if not 1 <= port <= 65535:
        return jsonify({'ok': False, 'error': '端口要在 1~65535'}), 400
    if not 0 <= unit <= 255:
        return jsonify({'ok': False, 'error': '从站号要在 0~255'}), 400
    points = data.get('points')
    if not isinstance(points, list) or not points:
        return jsonify({'ok': False, 'error': 'points 不能为空'}), 400
    if len(points) > 32:
        return jsonify({'ok': False, 'error': '一次最多 32 个点位'}), 400
    for p in points:
        if not isinstance(p, dict):
            return jsonify({'ok': False, 'error': 'points 里每一项要是对象'}), 400
        try:
            f = int(p.get('func') or 3)
        except (TypeError, ValueError):
            f = 3
        if f not in (1, 2, 3, 4):
            return jsonify({'ok': False, 'error': '功能码只能是 1/2/3/4（当前 %d）' % f}), 400
    try:
        timeout = min(10.0, max(0.3, float(data.get('timeout') or 2)))
    except (TypeError, ValueError):
        timeout = 2.0
    res = TCP.read_points(host, port, unit, points, timeout)
    res.update({'host': host, 'port': port, 'unit': unit})
    return jsonify(res)


@app.post('/api/tcp/write')
def api_tcp_write():
    """Modbus TCP 写一个点位（作业要求的"读写传感数据"里的写）

    功能码 01 → 写线圈（值 0/1，实际发 05）
    功能码 03 → 写保持寄存器（值 0~65535，实际发 06）
    请求：{"host":"10.201.73.77","port":502,"unit":1,"func":3,"addr":2,"value":100}
    """
    data = request.get_json(silent=True) or {}
    host = str(data.get('host') or '').strip()
    if not host:
        return jsonify({'ok': False, 'error': '缺少 host（IP 地址）'}), 400
    try:
        port = int(data.get('port') or 502)
        unit = int(data.get('unit') or 1)
        func = int(data.get('func') or 3)
        addr = int(data.get('addr') or 0)
        value = int(data.get('value'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '端口/从站号/功能码/地址/写入值都必须是整数'}), 400
    if not 1 <= port <= 65535:
        return jsonify({'ok': False, 'error': '端口要在 1~65535'}), 400
    if not 0 <= unit <= 255:
        return jsonify({'ok': False, 'error': '从站号要在 0~255'}), 400
    if func not in (1, 3):
        return jsonify({'ok': False, 'error': '只能写 01（线圈）或 03（保持寄存器）的点位'}), 400
    if func == 1 and value not in (0, 1):
        return jsonify({'ok': False, 'error': '写线圈的值只能是 0 或 1'}), 400
    if func == 3 and not 0 <= value <= 65535:
        return jsonify({'ok': False, 'error': '寄存器写入值要在 0~65535'}), 400
    try:
        r = TCP.write_point(host, port, unit, func, addr, value)
    except TCP.ModbusError as e:
        gh._record('TCP写入', '%s:%d 从站%d' % (host, port, unit),
                   '功能码%d 地址%d → %d 失败：%s' % (func, addr, value, e), False)
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '写入失败：%s' % e}), 500
    r.update({'host': host, 'port': port, 'unit': unit})
    gh._record('TCP写入', '%s:%d 从站%d' % (host, port, unit),
               '功能码%d 地址%d → %d' % (func, addr, value), True, r['tx'], r['rx'])
    return jsonify(r)


@app.get('/api/status')
def api_status():
    st = dict(gh.state)
    # 门锁倒计时按"现在"实时算（采集周期 3 秒，不重算会一跳一跳）
    st['door'] = gh._door_state()
    st['log'] = gh.recent_log(20)
    st['rule_log'] = [r for r in gh.recent_log(60)
                      if r.get('action') in ('联动规则', '规则开关', '规则设置', '自动控制')][:20]
    st['cfg_ts'] = gh._cfg_mtime
    st['mqtt'] = gh.mqtt_status()
    return jsonify(_json_safe(st))


@app.get('/api/log')
def api_log():
    return jsonify(_json_safe(gh.recent_log(50)))


# ---------------------------------------------------------------- 配置
@app.get('/api/config')
def api_config_get():
    return jsonify({'ok': True, 'config': gh.cfg,
                    'backups': C.list_backups(5)})


@app.post('/api/config')
def api_config_post():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'ok': False, 'error': '请求体必须是 JSON 对象'}), 400
    payload = data.get('config', data)
    try:
        cfg = gh.apply_config(payload)
        return jsonify({'ok': True, 'config': cfg})
    except C.ConfigError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '保存失败: %s' % e}), 500


@app.post('/api/config/restore')
def api_config_restore():
    try:
        name, cfg = gh.restore_backup()
        return jsonify({'ok': True, 'restored': name, 'config': cfg})
    except C.ConfigError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '恢复失败: %s' % e}), 500


@app.get('/api/config/backups')
def api_config_backups():
    return jsonify({'ok': True, 'backups': C.list_backups(20)})


# ---------------------------------------------------------------- 控制
@app.post('/api/control')
def api_control():
    data = request.get_json(silent=True) or request.form or request.args
    try:
        ch = int(data.get('ch'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '缺少参数 ch（DO 通道号）'}), 400
    on = str(data.get('on', '')).lower() in ('1', 'true', 'on', 'yes')
    # 门锁开锁必须走 /api/door/unlock（人脸验证后），普通开关接口一律拦掉；
    # 关门是安全方向，直接放行
    if on and gh.door_channel() is not None and ch == gh.door_channel():
        return jsonify({'ok': False, 'error': '开锁需要人脸验证',
                        'need_face': True, 'door': True}), 403
    try:
        return jsonify({'ok': True, 'result': gh.set_do(ch, on)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/register')
def api_register():
    """寄存器型设备写数值：{"device":"light_strip","channel":2,"value":255}"""
    data = request.get_json(silent=True) or request.form or request.args
    device = data.get('device')
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（设备名）'}), 400
    try:
        value = int(data.get('value'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '缺少参数 value（必须是整数）'}), 400
    channel = data.get('channel', 0)
    try:
        return jsonify({'ok': True,
                        'result': gh.set_register(device, value, channel)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/register/enable')
def api_register_enable():
    """设备总开关：{"device":"light_strip","on":true}（灯带的 reg5 总开关）"""
    data = request.get_json(silent=True) or request.form or request.args
    device = data.get('device')
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（设备名）'}), 400
    on = str(data.get('on', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        return jsonify({'ok': True, 'result': gh.set_enable(device, on)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/register/all')
def api_register_all():
    """某个寄存器型设备的所有通道写同一个值：{"device":"light_strip","value":0}"""
    data = request.get_json(silent=True) or request.form or request.args
    device = data.get('device')
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（设备名）'}), 400
    try:
        value = int(data.get('value'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '缺少参数 value（必须是整数）'}), 400
    try:
        return jsonify({'ok': True, 'result': gh.set_register_all(device, value)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/all')
def api_all():
    data = request.get_json(silent=True) or request.form or request.args
    on = str(data.get('on', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        return jsonify({'ok': True, 'result': gh.set_all(on)})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/tcp/coil')
def api_tcp_coil():
    """TCP 线圈单路写：{"device":"deng1","ch":0,"on":true}

    走独立链路，不经过门锁、规则、ThingsBoard。
    """
    data = request.get_json(silent=True) or request.form or request.args
    device = str(data.get('device') or '').strip()
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（TCP 线圈设备名）'}), 400
    try:
        ch = int(data.get('ch'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': '缺少参数 ch（通道号）'}), 400
    on = str(data.get('on', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        return jsonify({'ok': True, 'result': gh.set_tcp_do(device, ch, on)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/tcp/coil/all')
def api_tcp_coil_all():
    """TCP 线圈整台写：{"device":"deng1","on":true}"""
    data = request.get_json(silent=True) or request.form or request.args
    device = str(data.get('device') or '').strip()
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（TCP 线圈设备名）'}), 400
    on = str(data.get('on', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        return jsonify({'ok': True, 'result': gh.set_tcp_all(device, on)})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.get('/api/scan')
def api_scan():
    """扫描从站：?start=1&end=16（新加设备时用来确认地址和原始值）"""
    try:
        start = int(request.args.get('start', 1))
        end = int(request.args.get('end', 16))
    except ValueError:
        return jsonify({'ok': False, 'error': 'start/end 必须是整数'}), 400
    try:
        found = gh.scan_slaves(start, end)
        return jsonify({'ok': True, 'found': found})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.get('/api/rules/meta')
def api_rules_meta():
    """新增规则表单的候选：可选的传感器字段 + 可选的 DO 目标"""
    sources, seen = [], set()
    for d in gh.cfg.get('devices', []):
        if d['type'] != 'register' or not d.get('readable', True):
            continue
        units = d.get('units') or []
        for i, k in enumerate(d.get('telemetry_key', [])):
            if k in seen:
                continue
            seen.add(k)
            sources.append({'key': k, 'device': d['device_name'],
                            'unit': units[i] if i < len(units) else ''})
    ctl = gh.controller_dev()
    targets = []
    if ctl:
        names = ctl.get('display_names') or []
        for ch in range(ctl['reg_count']):
            targets.append({'channel': ch,
                            'name': names[ch] if ch < len(names) else 'DO%d' % ch})
    lights = []
    for d in gh.cfg.get('devices', []):
        if d['type'] == 'register' and d.get('controllable'):
            names = d.get('write_channels') or []
            for ch in range(d['reg_count']):
                lights.append({'device': d['device_name'],
                               'channel': ch,
                               'name': names[ch] if ch < len(names) else '通道%d' % ch})
    return jsonify({'ok': True, 'sources': sources, 'targets': targets,
                    'lights': lights})


@app.get('/api/rules')
def api_rules_get():
    """规则结构化数据（阈值编辑弹窗用）"""
    rows = []
    for r in gh.cfg.get('rules', []):
        if r.get('mode') == 'map':
            src = r['source']
            tgt = r['target']
            rows.append({'name': r['name'], 'mode': 'map',
                         'created_at': r.get('created_at', ''),
                         'enabled': r.get('enabled', True),
                         'min_interval': r.get('cooldown', 3),
                         'target': _light_channel_name(tgt.get('device'), tgt.get('channel')),
                         'source_text': ','.join(src['keys']),
                         'input': list(r['input']), 'output': list(r['output']),
                         'cooldown': r.get('cooldown', 3),
                         'change_threshold': r.get('change_threshold', 5),
                         'groups': []})
            continue
        groups = []
        for g in r.get('groups', []):
            src = g['source']
            groups.append({
                'device': src['device'], 'keys': src['keys'],
                'unit': _unit_for(src['device'], src['keys']),
                'join': g.get('join', 'or'),
                'neg': bool(g.get('neg', False)),
                'trigger': {k: v for k, v in g['trigger'].items()},
                'release': ({k: v for k, v in g['release'].items()}
                            if g.get('release') else None),
            })
        acts = []
        for t in r['targets']:
            if t['kind'] == 'coil':
                acts.append('%s %s' % ('打开' if t.get('on', True) else '关闭',
                                       _do_name(t['channel'])))
            else:
                acts.append('%s 通道%d = %d' % (t.get('device'), t['channel'], t.get('value', 0)))
        tgt_names = []
        for t in r['targets']:
            if t['kind'] == 'coil':
                tgt_names.append(_do_name(t['channel']))
            else:
                d0 = next((x for x in gh.cfg.get('devices', [])
                           if x['device_name'] == t.get('device')), None)
                tgt_names.append((d0 or {}).get('display_name', t.get('device', '?')))
        # 目标明细（一个规则可以有多个目标，页面要逐个列出来）
        tgts = []
        for t in r['targets']:
            if t['kind'] == 'coil':
                tgts.append({'kind': 'coil', 'channel': t['channel'],
                             'name': _do_name(t['channel']),
                             'on': bool(t.get('on', True))})
            else:
                d0 = next((x for x in gh.cfg.get('devices', [])
                           if x['device_name'] == t.get('device')), None)
                chans = (d0 or {}).get('write_channels') or []
                ch = int(t.get('channel') or 0)
                nm = chans[ch] if ch < len(chans) else ('通道%d' % ch)
                tgts.append({'kind': 'register', 'device': t.get('device'),
                             'channel': ch,
                             'name': '%s %s' % ((d0 or {}).get('display_name',
                                                               t.get('device')), nm),
                             'value': t.get('value', 0),
                             'release_value': t.get('release_value', 0)})
        rows.append({'name': r['name'], 'created_at': r.get('created_at', ''),
                     'enabled': r.get('enabled', True),
                     'min_interval': r.get('min_interval', 10),
                     'target': '、'.join(tgt_names) or r['name'],
                     'action': '、'.join(acts), 'targets': tgts, 'groups': groups})
    return jsonify({'ok': True, 'auto_control': bool(gh.cfg.get('auto_control', True)),
                    'rules': rows})


@app.post('/api/rules')
def api_rules_post():
    """保存阈值/启用状态：{"rules":[{"name":..,"enabled":..,"groups":[{"trigger":..,"release":..}]}]}"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('rules'), list):
        return jsonify({'ok': False, 'error': '请求体要包含 rules 列表'}), 400
    try:
        gh.update_rules(data['rules'])
        return jsonify({'ok': True})
    except C.ConfigError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '保存失败: %s' % e}), 500


@app.post('/api/rules/add')
def api_rules_add():
    """新增规则：{name?, target_channel, source_key, trigger:{op,value}, release:{op,value}, min_interval}"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'ok': False, 'error': '请求体必须是 JSON'}), 400
    try:
        name = gh.add_rule(data)
        return jsonify({'ok': True, 'name': name})
    except (ValueError, C.ConfigError) as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '新增失败: %s' % e}), 500


@app.post('/api/rules/test')
def api_rules_test():
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    if not name:
        return jsonify({'ok': False, 'error': '缺少参数 name'}), 400
    try:
        r = gh.test_rule(name)
        return jsonify({'ok': True, 'result': r})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '测试失败: %s' % e}), 500


@app.post('/api/rules/delete')
def api_rules_delete():
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    if not name:
        return jsonify({'ok': False, 'error': '缺少参数 name'}), 400
    try:
        gh.delete_rule(name)
        return jsonify({'ok': True})
    except (ValueError, C.ConfigError) as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '删除失败: %s' % e}), 500


@app.post('/api/auto')
def api_auto():
    """自动控制总开关：{"enabled": true}"""
    data = request.get_json(silent=True) or request.form or request.args
    enabled = str(data.get('enabled', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        v = gh.set_auto_control(enabled)
        return jsonify({'ok': True, 'auto_control': v})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/chain/sensors')
def api_chain_sensors():
    """左侧「规则链」的传感器清单：{"action":"add"|"remove","device":"CO2"}"""
    data = request.get_json(silent=True) or request.form or request.args
    device = data.get('device')
    action = str(data.get('action') or '').lower()
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（设备名）'}), 400
    if action not in ('add', 'remove'):
        return jsonify({'ok': False, 'error': 'action 只能是 add 或 remove'}), 400
    try:
        chain = gh.chain_add(device) if action == 'add' else gh.chain_remove(device)
        return jsonify({'ok': True, 'chain': chain})
    except (ValueError, C.ConfigError) as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '操作失败: %s' % e}), 500


@app.post('/api/sensor/auto')
def api_sensor_auto():
    """某个传感器的独立自动控制开关：{"device":"CO2","enabled":true}"""
    data = request.get_json(silent=True) or request.form or request.args
    device = data.get('device')
    if not device:
        return jsonify({'ok': False, 'error': '缺少参数 device（设备名）'}), 400
    enabled = str(data.get('enabled', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        v = gh.set_sensor_auto(device, enabled)
        return jsonify({'ok': True, 'device': device, 'enabled': v})
    except (ValueError, C.ConfigError) as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': '保存失败: %s' % e}), 500


@app.post('/api/rule/toggle')
def api_rule_toggle():
    """规则启用/停用：{"name":"CO2过高开风扇","enabled":true}"""
    data = request.get_json(silent=True) or request.form or request.args
    name = data.get('name')
    if not name:
        return jsonify({'ok': False, 'error': '缺少参数 name（规则名）'}), 400
    enabled = str(data.get('enabled', '')).lower() in ('1', 'true', 'on', 'yes')
    try:
        gh.toggle_rule(name, enabled)
        return jsonify({'ok': True})
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/serial/reopen')
def api_serial_reopen():
    """手动重开串口（页面上的「⟳ 串口重连」）"""
    ok = gh.reopen_serial()
    if ok:
        return jsonify({'ok': True, 'port': gh.cfg['serial']['port']})
    return jsonify({'ok': False, 'error': gh.ser_error}), 500


# ---------------------------------------------------------------- MQTT 上报
@app.get('/api/mqtt')
def api_mqtt_status():
    """MQTT 连接状态 + 收发统计 + RPC 记录"""
    st = gh.mqtt_status()
    st['rpc_methods'] = _rpc_methods()
    return jsonify(_json_safe(st))


def _rpc_methods():
    """支持的 RPC 方法清单（按需现建一个 router，不碰正在跑的那个）"""
    try:
        r = mqtt_rpc.RpcRouter()
        mqtt_rpc.install_defaults(r, gh)
        return r.methods()
    except Exception:
        return []


@app.get('/api/mqtt/preview')
def api_mqtt_preview():
    """看一眼这一轮打算发什么，不真的发（调试/验收用）"""
    force = request.args.get('mock')
    fm = None if force is None else (force.lower() in ('1', 'true', 'yes'))
    return jsonify(_json_safe(gh.mqtt_preview(force_mock=fm)))


@app.post('/api/mqtt/publish')
def api_mqtt_publish():
    """立刻推一次（不等下一个采集周期）"""
    try:
        gh._last_mqtt_pub = 0.0          # 清掉节流
        n = gh._mqtt_publish_state()
        return jsonify({'ok': True, 'sent': n, 'status': gh.mqtt_status()})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.post('/api/mqtt/mock')
def api_mqtt_mock():
    """临时开关模拟数据（不写回配置文件）"""
    data = request.get_json(silent=True) or {}
    on = data.get('enabled')
    on = True if on is None else bool(on)
    return jsonify({'ok': True, 'mock': gh.set_mqtt_mock(on)})


if __name__ == '__main__':
    import argparse

    ap = argparse.ArgumentParser(description='温室网关 Web 服务')
    ap.add_argument('--port', type=int, default=config.WEB_PORT)
    ap.add_argument('--host', default='127.0.0.1',
                    help='监听地址；手机/模拟器要访问时用 --host 0.0.0.0')
    ap.add_argument('--interval', type=float, default=None,
                    help='临时改采集周期秒（不写回配置文件）')
    ap.add_argument('--mqtt-mock', action='store_true',
                    help='MQTT 上报改用模拟数据（仿真平台没开时验证链路用）')
    ap.add_argument('--mqtt-off', action='store_true',
                    help='本次启动不开 MQTT（临时压掉配置里的 enabled）')
    args = ap.parse_args()
    if args.interval:
        gh.cfg['serial']['poll_interval'] = args.interval
    if args.mqtt_off:
        gh.cfg.setdefault('mqtt', {})['enabled'] = False
        gh._apply_mqtt_config()
    if args.mqtt_mock:
        gh.set_mqtt_mock(True)

    # 端口被占用 = 已经有一个网关在跑。两个实例会用同一个 ThingsBoard 令牌
    # 互相踢下线（现象就是日志里每秒"已连接 / 断开 rc=128"），
    # 更麻烦的是 HTTP 请求会在两个进程之间乱跳：App 令牌存在各自内存里，
    # 表现就是"人脸验证成功了、下一个请求又说要重新验证"。所以直接拒绝启动。
    # 注意用 connect 探测而不是 bind：Windows 上 SO_REUSEADDR 允许多个进程
    # 同时 bind 8000，bind 探测根本发现不了第二个实例。
    import socket
    _probe = socket.socket()
    _probe.settimeout(0.6)
    try:
        _probe.connect(('127.0.0.1', args.port))
        _alive = True
    except OSError:
        _alive = False
    finally:
        _probe.close()
    if _alive:
        print('端口 %d 已被占用：已有网关在运行，请先关掉它再启动（或换 --port）' % args.port)
        raise SystemExit(1)

    gh.start()
    print('=' * 62)
    print(' %s %s  已启动' % (config.APP_NAME, config.APP_VERSION))
    print(' 串口 : %s @ %d  |  采集周期 %s 秒'
          % (gh.cfg['serial']['port'], gh.cfg['serial']['baudrate'],
             gh.cfg['serial']['poll_interval']))
    print(' 设备 : %s' % '、'.join(d['display_name'] for d in gh.cfg['devices']))
    mqs = gh.mqtt_status()
    if mqs.get('enabled'):
        print(' MQTT : %s:%s  模式=%s  认证=%s  上报周期=%ss  模拟数据=%s'
              % (mqs.get('host'), mqs.get('port'), mqs.get('mode'),
                 mqs.get('auth_mode'), gh._mqtt_cfg().get('publish_interval'),
                 '是' if mqs.get('mock') else '否'))
    else:
        print(' MQTT : 未启用（config.yaml → mqtt.enabled）')
    print(' 配置文件 : %s' % C.CONFIG_PATH)
    print(' 网页 : http://%s:%d' % (('127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host), args.port))
    print(' 提示 : 网页运行时串口被占用，别再开串口调试助手')
    print('=' * 62)
    try:
        app.run(host=args.host, port=args.port, threaded=True)
    finally:
        # 监控必须按需启停：进程退出时把 ffmpeg 一起收掉，别留着占摄像头
        try:
            media_hub.hub().stop(reason='shutdown', user='system')
        except Exception:
            pass
        gh.stop()
