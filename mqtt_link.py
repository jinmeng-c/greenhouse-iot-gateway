# -*- coding: utf-8 -*-
"""MQTT 传输层（ThingsBoard 兼容）

只干三件事：连、发、收 RPC。**不掺业务逻辑**，业务通过 on_rpc 回调注入。

设计要点：

1. 自动重连
   connect_async + loop_start，断线后 paho 自己按 1→30 秒退避重试。
   所以网络抖动 / MThings 断线 / 平台重启都不用管。

2. 两套 RPC 通道同时订阅（这是本平台最容易踩的坑）
   - v1/devices/me/rpc/request/+   普通设备直连 RPC，回 v1/devices/me/rpc/response/{id}
   - v1/gateway/rpc                网关设备 RPC，负载里带 device/id，
                                   回同一个话题 {"device":..., "id":..., "data":{...}}
   设备在 ThingsBoard 里勾了"是网关"之后，平台走的是第二套。
   两套都订阅，谁发过来就用谁的格式回 —— 这样不会出现"收得到但回错话题，
   仪表板按钮一直转圈直到超时"。

3. RPC 不阻塞网络线程
   paho 的回调跑在网络线程里，里面做串口操作会拖慢心跳。
   所以 RPC 交给单线程执行器跑；超过 ack_timeout 还没跑完，先回一个
   {"ok": true, "queued": true} 让平台按钮立刻结束等待，避免"按钮超时"。

4. paho-mqtt 1.x / 2.x 都能用
   2.x 回调多了 properties 参数、reason_code 也换了类型，这里统一兼容。
"""
import json
import threading
import time
import collections
import concurrent.futures

try:
    import paho.mqtt.client as mqtt
except ImportError:      # 环境里没装 paho：整个 MQTT 功能自动降级，不影响采集/页面
    mqtt = None


def _rc_value(reason_code):
    """把 paho 1.x 的 int 和 2.x 的 ReasonCode 统一成 int"""
    if reason_code is None:
        return 0
    for attr in ('value', 'rc'):
        v = getattr(reason_code, attr, None)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    try:
        return int(reason_code)
    except (TypeError, ValueError):
        return 0 if str(reason_code).lower() in ('success', '0', 'normal disconnection') else -1


class MqttLink:
    def __init__(self, cfg, on_rpc=None, logger=None):
        self.cfg = dict(cfg or {})
        self.on_rpc = on_rpc
        self._logger = logger
        self._lock = threading.RLock()
        self._client = None
        self._exec = None
        self._username = None
        self._password = None
        self.available = mqtt is not None

        self.connected = False
        self.connected_at = ''
        self.last_error = '' if self.available else '未安装 paho-mqtt（pip install paho-mqtt）'
        self.pub_ok = 0
        self.pub_fail = 0
        self.rpc_count = 0
        self.last_pub_ts = ''
        self.last_topic = ''
        self.last_payload = ''
        self.last_rpc = ''
        self.last_rpc_raw = ''
        self.subscribed = []
        self.declared = []                           # 已声明的子设备（gateway 模式用）
        self._device_names = []
        self._drops = collections.deque(maxlen=12)   # 最近断开时间，用来识别"互踢"
        self._last_hint = 0.0

    def set_device_names(self, names):
        """gateway 模式要代哪些子设备上报（连上后会逐个发 v1/gateway/connect）"""
        self._device_names = [str(n).strip() for n in (names or []) if str(n).strip()]

    # ------------------------------------------------------------ 日志
    def _log(self, detail, ok=True):
        if callable(self._logger):
            try:
                self._logger(detail, ok)
            except Exception:
                pass

    def note_error(self, msg):
        self.last_error = str(msg)

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if not self.available:
            return False
        with self._lock:
            if self._client is not None:
                return True
            try:
                if self._exec is None:
                    self._exec = concurrent.futures.ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix='mqtt-rpc')
                self._client = self._make_client()
                host = str(self.cfg.get('host') or '').strip()
                if not host:
                    raise ValueError('mqtt.host 为空')
                port = int(self.cfg.get('port') or 1883)
                keepalive = int(self.cfg.get('keepalive') or 60)
                # connect_async 不抛异常、由 loop_start 内部重试，断线自动恢复
                self._client.connect_async(host, port, keepalive)
                self._client.loop_start()
                self._log('开始连接 %s:%d（%s 模式，认证=%s）'
                          % (host, port, self.cfg.get('mode') or 'device',
                             self.cfg.get('auth_mode') or 'username'))
                return True
            except Exception as e:
                self.last_error = '启动失败: %s' % e
                self._log('启动失败: %s' % e, False)
                self._client = None
                return False

    def stop(self):
        with self._lock:
            client, self._client = self._client, None
            ex, self._exec = self._exec, None
        self.connected = False
        if client is not None:
            try:
                client.loop_stop()
            except Exception:
                pass
            try:
                client.disconnect()
            except Exception:
                pass
        if ex is not None:
            try:
                ex.shutdown(wait=False)
            except Exception:
                pass

    # ------------------------------------------------------------ 建客户端
    def _make_client(self):
        """按 auth_mode 决定令牌放哪（本平台 1883 口要放 username）"""
        token = str(self.cfg.get('access_token') or '').strip()
        auth = str(self.cfg.get('auth_mode') or 'username').strip().lower()
        cid = str(self.cfg.get('client_id') or '').strip() or 'greenhouse-gateway'

        if auth == 'client_id':
            # 标准 ThingsBoard：设备访问令牌就是 clientId
            cid = token or cid
            self._username = str(self.cfg.get('username') or '').strip() or None
        else:
            # 本平台 / 类似改造过的 broker：令牌放 username，clientId 随便
            self._username = (str(self.cfg.get('username') or '').strip()
                              or token or None)
        self._password = str(self.cfg.get('password') or '').strip() or None

        kw = {'client_id': cid}
        client = None
        try:                                   # paho 2.x
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, **kw)
        except (AttributeError, TypeError):     # paho 1.x
            client = mqtt.Client(**kw)

        if self._username:
            client.username_pw_set(self._username, self._password)
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        return client

    # ------------------------------------------------------------ 回调
    def _wanted_topics(self):
        req = str(self.cfg.get('rpc_request_topic')
                  or 'v1/devices/me/rpc/request/+').strip()
        gw = str(self.cfg.get('gateway_rpc_topic') or 'v1/gateway/rpc').strip()
        out = []
        if req:
            out.append(req)
        if gw:
            out.append(gw)
        return out

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        code = _rc_value(rc)
        if code != 0:
            self.connected = False
            self.last_error = '认证被拒 (rc=%d)：检查 access_token / auth_mode' % code
            self._log('连接被拒 rc=%d' % code, False)
            return
        self.connected = True
        self.connected_at = time.strftime('%H:%M:%S')
        self.last_error = ''
        self._log('已连接 %s:%s' % (self.cfg.get('host'), self.cfg.get('port')))
        subs = []
        for t in self._wanted_topics():
            try:
                client.subscribe(t, int(self.cfg.get('qos') or 0))
                subs.append(t)
            except Exception as e:
                self.last_error = '订阅失败 %s: %s' % (t, e)
        self.subscribed = subs
        # gateway 模式：替子设备上报前必须先声明一次，否则平台可能不认这些名字
        if str(self.cfg.get('mode') or 'device').lower() == 'gateway':
            self._declare_devices(client)

    def _declare_devices(self, client=None):
        """逐个发 v1/gateway/connect {"device": 名字}"""
        names = list(self._device_names)
        if not names:
            return
        topic = str(self.cfg.get('gateway_connect_topic') or 'v1/gateway/connect')
        ok = []
        for n in names:
            if self.publish(topic, {'device': n}):
                ok.append(n)
        self.declared = ok
        if not ok:
            self.last_error = self.last_error or '子设备声明失败'

    def _on_disconnect(self, client=None, userdata=None, *rest):
        """1.x: (client, userdata, rc) / 2.x: (client, userdata, flags, rc, properties)

        从右往左找第一个能当返回码用的参数，两种签名都能对上。
        """
        self.connected = False
        code = 0
        for a in reversed(rest):
            if isinstance(a, bool):
                continue
            if isinstance(a, int):
                code = a
                break
            val = getattr(a, 'value', None)
            if isinstance(val, int):
                code = val
                break
        if code:
            now = time.time()
            self._drops.append(now)
            self.last_error = '连接断开 (rc=%d)' % code
            # 同一个访问令牌被两个客户端抢时，会呈现"连上就断、断完重连"的死循环。
            # 这里把这层判断写出来，避免下次又从 token/端口/软件设置开始瞎找。
            recent = [t for t in self._drops if now - t <= 20]
            if len(recent) >= 3:
                self.last_error = (
                    '连接被反复断开（20 秒内 %d 次）：一个访问令牌同一时间只允许一个 '
                    'MQTT 会话，多半是别的客户端还连着同一个令牌'
                    '（MQTTBox / 另一个网关实例）。请只保留一个连接。' % len(recent))
                if now - self._last_hint > 30:
                    self._last_hint = now
                    self._log(self.last_error, False)
                    return
            self._log('连接断开 rc=%d' % code, False)

    def _on_message(self, client, userdata, msg):
        try:
            topic = msg.topic
            text = msg.payload.decode('utf-8', 'replace')
            payload = json.loads(text or '{}')
        except Exception:
            return
        try:
            req = str(self.cfg.get('rpc_request_topic')
                      or 'v1/devices/me/rpc/request/+').strip()
            gw = str(self.cfg.get('gateway_rpc_topic') or 'v1/gateway/rpc').strip()

            if gw and topic == gw:
                # 网关 RPC：{"device":"xxx","id":1,"data":{"method":..,"params":..}}
                # 不同 ThingsBoard 版本 id 位置不同：可能在顶层，也可能在 data 里
                data = payload.get('data')
                if not isinstance(data, dict):
                    data = payload  # 兼容直接把 method/params 放顶层的写法
                rid = payload.get('id')
                if rid is None:
                    rid = data.get('id')
                if data.get('method') is None and payload.get('method') is not None:
                    data = payload  # 少数版本把 method/params 直接放顶层
                self.last_rpc_raw = text[:400]
                if data.get('method') is not None:
                    self._run_rpc('gateway', payload.get('device') or '',
                                  rid, data.get('method'), data.get('params'))
                return

            if req.endswith('+') and topic.startswith(req[:-1]):
                rid = topic[len(req) - 1:]
                self._run_rpc('device', '', rid,
                              payload.get('method'), payload.get('params'))
            elif req.endswith('#') and topic.startswith(req[:-1]):
                self._run_rpc('device', '', topic.rsplit('/', 1)[-1],
                              payload.get('method'), payload.get('params'))
            elif req and topic == req:
                self._run_rpc('device', '', topic.rsplit('/', 1)[-1],
                              payload.get('method'), payload.get('params'))
        except Exception as e:
            self.last_error = 'RPC 处理异常: %s' % e

    # ------------------------------------------------------------ 发布
    def publish(self, topic, obj, qos=None, retain=None):
        with self._lock:
            client = self._client
        if client is None:
            self.last_error = 'MQTT 未启动'
            return False
        try:
            data = obj if isinstance(obj, (str, bytes)) else json.dumps(
                obj, ensure_ascii=False)
            info = client.publish(
                topic, data,
                qos=int(qos if qos is not None else (self.cfg.get('qos') or 0)),
                retain=bool(retain if retain is not None else self.cfg.get('retain', False)))
            if getattr(info, 'rc', 0) != 0:
                self.pub_fail += 1
                self.last_error = '发布被拒 rc=%s' % info.rc
                return False
            self.pub_ok += 1
            self.last_pub_ts = time.strftime('%H:%M:%S')
            self.last_topic = topic
            self.last_payload = str(data)[:300]
            return True
        except Exception as e:
            self.pub_fail += 1
            self.last_error = '发布异常: %s' % e
            return False

    def publish_messages(self, messages):
        ok = 0
        for topic, payload in messages or []:
            if self.publish(topic, payload):
                ok += 1
        return ok

    # ------------------------------------------------------------ RPC
    _RAW_METHODS = ('getvalue', 'get_value', 'readvalue', 'read_value')

    def _shape_reply(self, method, result):
        """Switch Control 的 getValue 需要裸布尔值，不能包 {"ok":..,"result":..}

        否则平台部件解析不了，界面会一直显示未连接/转圈。
        """
        if str(method or '').strip().lower() in self._RAW_METHODS:
            if isinstance(result, dict):
                inner = result.get('result')
                # 布尔（开关）和数字（灯带亮度）都要裸值
                if isinstance(inner, (bool, int, float)):
                    return inner
            if isinstance(result, (bool, int, float)):
                return result
        return result

    def _run_rpc(self, channel, dev, rid, method, params):
        self.rpc_count += 1
        self.last_rpc = '%s %s' % (method, json.dumps(params, ensure_ascii=False)[:120])
        if not callable(self.on_rpc):
            self._reply(channel, dev, rid, {'ok': False, 'error': '未注册 RPC 处理器'})
            return

        ex = self._exec
        if ex is None:
            result = self._call_handler(method, params, channel, dev, rid)
            self._reply(channel, dev, rid, self._shape_reply(method, result))
            return

        ack = float(self.cfg.get('rpc_ack_timeout') or 0.6)
        fut = ex.submit(self._call_handler, method, params, channel, dev, rid)
        try:
            result = fut.result(timeout=max(0.05, ack))
            done = True
        except Exception:
            result, done = None, False

        if done:
            self._reply(channel, dev, rid, self._shape_reply(method, result))
        else:
            # 串口忙 / 排队中：先回执让平台按钮立刻收工，避免"按钮超时"
            self._reply(channel, dev, rid, {'ok': True, 'queued': True,
                                            'method': method})

            def _after(f):
                try:
                    res = f.result()
                except Exception as e:
                    res = {'ok': False, 'error': str(e)}
                self._log('RPC 异步完成 %s -> %s'
                          % (method, json.dumps(res, ensure_ascii=False)[:160]),
                          bool(res.get('ok')) if isinstance(res, dict) else True)

            try:
                fut.add_done_callback(_after)
            except Exception:
                pass

    def _call_handler(self, method, params, channel, dev, rid):
        try:
            res = self.on_rpc(method, params, {'channel': channel, 'device': dev,
                                               'id': rid})
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        if res is None:
            return {'ok': True}
        if not isinstance(res, dict):
            return {'ok': True, 'result': res}
        res.setdefault('ok', True)
        return res

    def _reply(self, channel, dev, rid, result):
        try:
            if channel == 'gateway':
                topic = str(self.cfg.get('gateway_rpc_topic') or 'v1/gateway/rpc')
                # 注意：不能用 `result or {}`，否则 False 会被吞成 {}，平台就解析不到开关状态
                payload = {'device': dev, 'id': rid,
                           'data': result if result is not None else {}}
            else:
                base = str(self.cfg.get('rpc_response_topic')
                           or 'v1/devices/me/rpc/response/')
                topic = base + str(rid)
                payload = result if result is not None else {}
            if self.publish(topic, payload):
                self._log('RPC 回执 rpc=%s -> %s' % (rid, json.dumps(
                    result, ensure_ascii=False)[:120]))
        except Exception as e:
            self.last_error = 'RPC 回执失败: %s' % e

    # ------------------------------------------------------------ 状态
    def status(self):
        return {
            'available': self.available,
            'connected': self.connected,
            'mode': self.cfg.get('mode') or 'device',
            'auth_mode': self.cfg.get('auth_mode') or 'username',
            'host': self.cfg.get('host') or '',
            'port': self.cfg.get('port') or 1883,
            'client_id': self.cfg.get('client_id') or '',
            'telemetry_topic': (self.cfg.get('gateway_telemetry_topic')
                                if (self.cfg.get('mode') or 'device') == 'gateway'
                                else self.cfg.get('telemetry_topic'))
                               or 'v1/devices/me/telemetry',
            'subscribed': list(self.subscribed),
            'declared_devices': list(self.declared),
            'connected_at': self.connected_at,
            'last_error': self.last_error,
            'pub_ok': self.pub_ok,
            'pub_fail': self.pub_fail,
            'rpc_count': self.rpc_count,
            'last_pub_ts': self.last_pub_ts,
            'last_topic': self.last_topic,
            'last_payload': self.last_payload,
            'last_rpc': self.last_rpc,
            'last_rpc_raw': self.last_rpc_raw,
        }
