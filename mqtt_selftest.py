# -*- coding: utf-8 -*-
"""MQTT 模块自测（临时脚本，跑完即删）

不启动 Flask 服务，分四块测：
  1. telemetry  遥测载荷构建（真实数据 / 模拟数据补齐 / 两种模式）
  2. mqtt_rpc   RPC 方法注册与执行器控制（假 Greenhouse，不碰串口）
  3. mqtt_link  RPC 回执路由（记录器接管 publish，验证话题与载荷）
  4. mqtt_link  真连 broker（认证 + 发遥测 + 自动重连）

注意：如果 ThingsBoard 上还有别的客户端（MQTTBox）连着同一个令牌，
第 4 段会出现反复断开 —— 这是"一个令牌只允许一个会话"的环境限制，不是代码问题。
"""
import concurrent.futures
import json
import sys
import time

sys.stdout.reconfigure(encoding='utf-8')

import config_loader as C
import telemetry
import mqtt_rpc
import mqtt_link

OK, FAIL = [], []


def check(name, cond, extra=''):
    (OK if cond else FAIL).append(name)
    print('  %s %s %s' % ('[PASS]' if cond else '[FAIL]', name, extra))


cfg = C.load()
mq = cfg['mqtt']
devices = cfg['devices']
print('=' * 72)
print('配置: %s:%s  mode=%s  auth=%s  token=%s'
      % (mq['host'], mq['port'], mq['mode'], mq['auth_mode'], mq['access_token']))
print('=' * 72)


# ---------------------------------------------------------------- 1. telemetry
print('\n[1] 遥测载荷构建')

real_state = {'sensors': [
    {'key': 'soil_th', 'ok': True, 'values': [
        {'ch': 'humidity', 'value': 61.2}, {'ch': 'temperature', 'value': 24.5}]},
    {'key': 'NPK', 'ok': True, 'values': [
        {'ch': 'N', 'value': 450.0}, {'ch': 'P', 'value': 380.0}, {'ch': 'K', 'value': 520.0}]},
    {'key': 'CO2', 'ok': True, 'values': [{'ch': 'co2', 'value': 812}]},
]}

def with_mqtt(**kw):
    """复制一份配置并覆盖 mqtt 段（不改原配置）"""
    c = json.loads(json.dumps(cfg))
    c['mqtt'].update(kw)
    return c


cfg_dev = with_mqtt(mode='device', only_devices=[])

msgs = telemetry.build_messages(cfg_dev, real_state, None)
check('真实数据 -> 1 条消息', len(msgs) == 1)
topic, payload = msgs[0]
check('topic 正确', topic == 'v1/devices/me/telemetry', topic)
check('prefixed 键名', 'soil_th_humidity' in payload and 'NPK_N' in payload,
      json.dumps(payload, ensure_ascii=False))
check('无 _mock 标记', '_mock' not in payload)

cfg_flat = with_mqtt(mode='device', key_style='flat', only_devices=[])
flat = telemetry.build_messages(cfg_flat, real_state, None)[0][1]
check('flat 键名', 'humidity' in flat and 'N' in flat, json.dumps(flat, ensure_ascii=False))

dead_state = {'sensors': [{'key': d['device_name'], 'ok': False, 'values': []}
                          for d in devices if d['type'] == 'register']}
mock = telemetry.MockSensors(devices)
filled = telemetry.build_messages(cfg_dev, dead_state, mock)[0][1]
check('离线时用模拟数据补齐', len(filled) > 5, json.dumps(filled, ensure_ascii=False)[:150])
check('带 _mock 标记', filled.get('_mock') == 1)

snap = mock.snapshot()
check('模拟值落在合理区间',
      all(0 <= v <= 3000 for chs in snap.values() for v in chs.values()),
      json.dumps(snap, ensure_ascii=False)[:120])

cfg_gw = with_mqtt(mode='gateway', only_devices=[])
gw_topic, gw_payload = telemetry.build_messages(cfg_gw, real_state, None)[0]
check('gateway topic', gw_topic == 'v1/gateway/telemetry', gw_topic)
check('gateway 载荷按设备名分组且是数组',
      isinstance(gw_payload.get('soil_th'), list) and 'values' in gw_payload['soil_th'][0],
      json.dumps(gw_payload, ensure_ascii=False)[:180])
check('gateway 载荷带毫秒 ts',
      isinstance(gw_payload['soil_th'][0].get('ts'), int) and gw_payload['soil_th'][0]['ts'] > 1e12,
      str(gw_payload['soil_th'][0].get('ts')))

# only_devices 白名单：只推指定的那几台
cfg_only = with_mqtt(mode='gateway', only_devices=['soil_th'],
                     device_map={}, actuator_reports=[])
_onl = telemetry.build_messages(cfg_only, real_state, None)[0][1]
check('only_devices 能过滤子设备', list(_onl.keys()) == ['soil_th'],
      json.dumps(list(_onl.keys()), ensure_ascii=False))

# device_map：采集侧的 device6 上报成 TB 里的 light
cfg_map = with_mqtt(mode='gateway', only_devices=[], device_map={'device6': 'light'},
                    actuator_reports=[])
_light_state = {'sensors': [{'key': 'device6', 'ok': True,
                             'values': [{'ch': 'light', 'value': 1234}]}]}
_map_pl = telemetry.build_messages(cfg_map, _light_state, None)[0][1]
check('device_map 把 device6 改名成 light',
      list(_map_pl.keys()) == ['light'], json.dumps(_map_pl, ensure_ascii=False)[:120])

# actuator_reports：四路报警灯当成一台设备上报
cfg_act = with_mqtt(mode='gateway', only_devices=[], device_map={},
                    actuator_reports=[{'name': 'alarm_lights',
                                       'keys': ['n_alarm', 'p_alarm',
                                                'k_alarm', 'th_alarm']}])
_do_state = {'sensors': [], 'do': [
    {'ch': 0, 'on': True}, {'ch': 1, 'on': False}, {'ch': 2, 'on': False},
    {'ch': 3, 'on': False}, {'ch': 4, 'on': False}, {'ch': 5, 'on': False},
    {'ch': 6, 'on': True}]}
_act_pl = telemetry.build_messages(cfg_act, _do_state, None)[0][1]
_act_vals = (_act_pl.get('alarm_lights') or [{}])[0].get('values') or {}
check('四路报警灯状态上报（1/0）',
      _act_vals == {'n_alarm': 1, 'p_alarm': 0, 'k_alarm': 0, 'th_alarm': 1},
      json.dumps(_act_vals, ensure_ascii=False))

# declared_devices 要包含传感器改名结果 + 执行器上报设备
_names = telemetry.declared_devices(with_mqtt(
    mode='gateway', only_devices=['soil_th', 'light'],
    device_map={'device6': 'light'},
    actuator_reports=[{'name': 'alarm_lights', 'keys': ['n_alarm']}]))
check('declared_devices 含执行器设备',
      'alarm_lights' in _names and 'light' in _names, str(_names))

# register_reports：只写设备（灯带）的记忆值
cfg_reg = with_mqtt(mode='gateway', only_devices=[], device_map={},
                    actuator_reports=[],
                    register_reports=[{'name': 'led_strip_lay2',
                                       'device': 'light_strip'}])
_ls_state = {'sensors': [],
             'reg_values': {'light_strip': {'0': 12, '2': 200}},
             'enables': {'light_strip': True}}
_reg_pl = telemetry.build_messages(cfg_reg, _ls_state, None)[0][1]
_reg_vals = ((_reg_pl.get('led_strip_lay2') or [{}])[0].get('values') or {})
check('灯带记忆值上报（通道名 + 总开关）',
      _reg_vals.get('red1') == 12.0 and _reg_vals.get('blue1') == 200.0
      and _reg_vals.get('enable') == 1,
      json.dumps(_reg_vals, ensure_ascii=False))

# 当前 config.yaml 的实况：四台报警灯各一台设备
_live_names = telemetry.declared_devices(cfg)
check('live 配置声明了 4 台报警灯设备',
      all(('alarm_light%d' % i) in _live_names for i in (1, 2, 3, 4)),
      str(_live_names))
check('live 配置里 light 是光照的改名结果',
      'light' in _live_names and 'device6' not in _live_names, str(_live_names))
check('live 配置声明含灯带设备',
      'led_strip_lay2' in _live_names, str(_live_names))


# ---------------------------------------------------------------- 2. RPC 路由
print('\n[2] RPC 路由与执行器控制')

# 执行器状态一变就推（不等 5 秒定时）
import controller as CTL

for _m in ('set_do', 'set_all', 'set_register', 'set_register_all', 'set_enable'):
    check('%s 挂了"状态变化即时推送"' % _m,
          hasattr(getattr(CTL.Greenhouse, _m), '__wrapped__'))
check('采集期间不触发推送（_mqtt_quiet 存在）',
      hasattr(CTL.Greenhouse, '_mqtt_publish_soon')
      and hasattr(CTL.Greenhouse, '_mqtt_publish_now'))


class FakeGH:
    def __init__(self, mock=False):
        self.cfg = cfg
        self.mqtt_mock = mock
        self.calls = []
        self.state = {'online': True,
                      'do': [{'name': '风扇', 'on': False},
                             {'name': '水肥一体机', 'on': False}],
                      'reg_values': {'light_strip': {0: 0, 1: 128}}}

    def controller_dev(self):
        for d in self.cfg['devices']:
            if d.get('controllable') and d['type'] == 'coil':
                return d
        return None

    def set_register(self, dev, val, ch):
        self.calls.append(('set_register', dev, val, ch))
        return {'device': dev, 'channel': ch, 'channel_name': 'c%d' % ch,
                'reg': ch, 'value': val}

    def set_register_all(self, dev, val):
        self.calls.append(('set_register_all', dev, val))
        return {'device': dev, 'value': val, 'ok_channels': 5, 'failed': []}

    def set_do(self, ch, on):
        self.calls.append(('set_do', ch, on))
        return {'ch': ch, 'on': on}


gh = FakeGH(mock=False)
router = mqtt_rpc.RpcRouter()
mqtt_rpc.install_defaults(router, gh)
print('  已注册方法:', ', '.join(router.methods()))

r = router.dispatch('setLight', {'channel': 2, 'value': 128})
check('setLight 调用了 set_register',
      ('set_register', 'light_strip', 128, 2) in gh.calls, json.dumps(r, ensure_ascii=False))

r = router.dispatch('setDO', {'channel': 5, 'on': True})
check('setDO 调用了 set_do', ('set_do', 5, True) in gh.calls,
      json.dumps(r, ensure_ascii=False))

n_before = len([c for c in gh.calls if c[0] == 'set_register'])
r = router.dispatch('setLight', {'values': [255, 0, 128, 0, 255]})
check('setLight 数组形式写多通道',
      len([c for c in gh.calls if c[0] == 'set_register']) - n_before == 5,
      json.dumps(r, ensure_ascii=False)[:120])

r = router.dispatch('setState', {'state': True})
check('setState 走灯带全通道',
      any(c[0] == 'set_register_all' for c in gh.calls), json.dumps(r, ensure_ascii=False))

r = router.dispatch('getState', {})
check('getState 回读 DO', '风扇' in (r.get('do') or {}),
      json.dumps(r, ensure_ascii=False)[:150])

check('ping 通', router.dispatch('ping', {}).get('pong') is True)
check('别名 setRelay 可用', router.dispatch('setRelay', {'channel': 1, 'on': True}).get('ok') is True)

r = router.dispatch('不存在的发方法', {})
check('未知方法返回错误', r.get('ok') is False and '不支持' in str(r.get('error')))

gh2 = FakeGH(mock=True)
router2 = mqtt_rpc.RpcRouter()
mqtt_rpc.install_defaults(router2, gh2)
r = router2.dispatch('setLight', {'channel': 1, 'value': 200})
check('mock 模式不下发真实指令', gh2.calls == [], str(gh2.calls))
check('mock 模式仍回 ok', r.get('ok') is True and r.get('mock') is True,
      json.dumps(r, ensure_ascii=False))


# ---------------------------------------------------------------- 3. RPC 回执路由
print('\n[3] RPC 回执路由（记录器接管 publish，不真发）')


def make_probe_link(cfg_used, handler):
    """造一个"已连上"的 link，把 publish 换成记录器"""
    lk = mqtt_link.MqttLink(cfg_used, on_rpc=handler, logger=lambda d, ok=True: None)
    lk._exec = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    recorded = []

    def _rec(topic, obj, qos=None, retain=None):
        recorded.append((topic, obj))
        lk.pub_ok += 1
        return True

    lk.publish = _rec
    lk._recorded = recorded
    return lk


class FakeMsg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = json.dumps(payload).encode()


lk = make_probe_link(mq, router.dispatch)

# gateway 模式的子设备声明
lk.set_device_names(['soil_th', 'NPK'])
lk._recorded.clear()
lk._declare_devices()
decl = [t for t, _ in lk._recorded]
names_sent = [p.get('device') for _, p in lk._recorded]
check('子设备声明发到 v1/gateway/connect',
      decl == ['v1/gateway/connect'] * 2 and names_sent == ['soil_th', 'NPK'],
      '%s %s' % (decl, names_sent))
check('声明后 declared 记住设备名', lk.declared == ['soil_th', 'NPK'], str(lk.declared))
lk._recorded.clear()

lk._on_message(None, None, FakeMsg('v1/devices/me/rpc/request/1001',
                                   {'method': 'setLight',
                                    'params': {'channel': 1, 'value': 200}}))
time.sleep(0.8)
ok_dev = (bool(lk._recorded)
          and lk._recorded[-1][0] == 'v1/devices/me/rpc/response/1001')
check('设备直连 RPC 回 v1/devices/me/rpc/response/{id}', ok_dev,
      json.dumps(lk._recorded[-1], ensure_ascii=False)[:180] if lk._recorded else '无回执')

lk._recorded.clear()
lk._on_message(None, None, FakeMsg('v1/gateway/rpc',
                                   {'device': 'gateway', 'id': 7,
                                    'data': {'method': 'setDO',
                                             'params': {'channel': 3, 'on': True}}}))
time.sleep(0.8)
gw_ok = False
if lk._recorded:
    t, p = lk._recorded[-1]
    gw_ok = (t == 'v1/gateway/rpc' and p.get('device') == 'gateway'
             and p.get('id') == 7 and isinstance(p.get('data'), dict))
check('网关 RPC 回 v1/gateway/rpc（带 device/id/data）', gw_ok,
      json.dumps(lk._recorded[-1], ensure_ascii=False)[:200] if lk._recorded else '无回执')

lk._recorded.clear()
lk._on_message(None, None, FakeMsg('v1/devices/me/rpc/request/1002',
                                   {'method': 'no_such', 'params': {}}))
time.sleep(0.8)
still_replied = bool(lk._recorded) and lk._recorded[-1][0].startswith(
    'v1/devices/me/rpc/response/')
check('不支持的方法也一定回执（否则按钮超时）', still_replied,
      json.dumps(lk._recorded[-1], ensure_ascii=False)[:160] if lk._recorded else '无回执')

# 慢处理器：超过 ack_timeout 要先回 queued，避免按钮转圈
cfg_slow = json.loads(json.dumps(cfg))
cfg_slow['mqtt']['rpc_ack_timeout'] = 0.2
slow_router = mqtt_rpc.RpcRouter()


@slow_router.register('slow')
def _slow(params, ctx):
    time.sleep(0.9)
    return {'ok': True, 'done': True}


lk2 = make_probe_link(cfg_slow['mqtt'], slow_router.dispatch)
t0 = time.time()
lk2._on_message(None, None, FakeMsg('v1/devices/me/rpc/request/2001',
                                    {'method': 'slow', 'params': {}}))
elapsed = time.time() - t0
queued = bool(lk2._recorded) and lk2._recorded[-1][1].get('queued') is True
check('慢操作先回 {"queued":true} 不阻塞', queued and elapsed < 0.6,
      '用时 %.2fs 载荷 %s' % (elapsed, json.dumps(lk2._recorded[-1][1], ensure_ascii=False)
                              if lk2._recorded else '-'))
time.sleep(1.0)
for x in (lk, lk2):
    try:
        x._exec.shutdown(wait=False)
    except Exception:
        pass


# ---------------------------------------------------------------- 4. 真连 broker
print('\n[4] 真连 broker（认证 + 发布）')

events = []
link = mqtt_link.MqttLink(mq, on_rpc=router.dispatch,
                          logger=lambda d, ok=True: events.append((ok, d)))
check('paho 可用', link.available, '' if link.available else link.last_error)
check('link.start() 返回 True', link.start(), link.last_error)

for _ in range(60):
    if link.connected:
        break
    time.sleep(0.2)
check('连上 broker（CONNACK 通过）', link.connected, link.last_error)
check('已订阅 RPC 话题', len(link.subscribed) >= 2, str(link.subscribed))

tele = telemetry.build_messages(cfg, real_state, None)
n = link.publish_messages(tele)
check('遥测发布成功（至少 1 条）', link.pub_ok >= 1, 'sent=%d pub_ok=%d' % (n, link.pub_ok))

# 观察 6 秒，看是否被外部客户端顶掉
time.sleep(6)
drops = len(link._drops)
if drops:
    print('  环境提示：6 秒内断开 %d 次 -> %s' % (drops, link.last_error))
    if drops >= 3:
        check('代码能识别"同一令牌被抢占"并给出提示',
              '只允许一个' in link.last_error, link.last_error[:80])
else:
    print('  6 秒内没有断开（当前没有别的客户端抢同一个令牌）')
    check('连接保持稳定', link.connected)

st = link.status()
print('\n  link.status():')
for k in ('connected', 'pub_ok', 'pub_fail', 'rpc_count', 'last_pub_ts',
          'last_topic', 'last_error'):
    print('    %-14s %s' % (k, st.get(k)))

link.stop()
time.sleep(0.3)
check('stop() 之后客户端已释放', link._client is None)

# ---------------------------------------------------------------- 汇总
print('\n' + '=' * 72)
print('通过 %d 项，失败 %d 项' % (len(OK), len(FAIL)))
if FAIL:
    print('失败项:')
    for f in FAIL:
        print('  - %s' % f)
print('=' * 72)
sys.exit(1 if FAIL else 0)
