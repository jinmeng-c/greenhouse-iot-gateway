# MQTT 上报 ThingsBoard · 接入说明（v1.7.0）

> 写入时间：2026-11-06 凌晨
> 对应作业第 2 题（上报遥测）+ 第 3 题（接收 RPC 控设备，解决按钮超时）
> 前情：链路已实测打通，本次是把"手工发"变成"程序自动发"

---

## 0. 先看这条 ⚠️（今晚查出来的，最影响你）

**一个访问令牌，同一时间只允许一个 MQTT 客户端在线。**

我实测：连上约 1~2 秒后必然被断开，即使一条消息都不发也一样；而另开一条连接会把前一条顶掉。
最后定位到本机上有个常驻进程（PID 10168，我这边没有任何 python 进程，所以是外部程序——大概率是**还没关掉的 MQTTBox**）一直占着这个令牌：

```
网关连上 → 顶掉 MQTTBox → MQTTBox 1 秒后自动重连 → 又把网关顶掉 → 循环
```

**这也就是你最早问的"一会连上一会断"的真正原因**，跟端口、token、软件设置都无关。

> 所以明天联调时：**跑 `python app.py` 之前先把 MQTTBox 关掉**。
> 代码里已经加了识别逻辑：真被抢占时 `/api/mqtt` 会直接告诉你原因，不用再猜。

---

## 1. 改了什么

新增 3 个模块，`controller.py` 只加了几个钩子，原有采集/规则/页面逻辑一行没动：

| 文件 | 职责 | 说明 |
|---|---|---|
| `mqtt_link.py` | 传输层：连接、自动重连、发布、收 RPC、回执、统计 | 不掺业务，业务靠 `on_rpc` 回调注入 |
| `mqtt_rpc.py` | RPC 方法注册表 + 执行器控制处理器 | 加新方法只要写个 `@router.register(...)` |
| `telemetry.py` | 遥测载荷构建 + 模拟数据源 | 纯数据整形，不碰串口/网络，可单测 |

数据流：

```
poll_once() 采到 state
      ↓
telemetry.build_messages()   —— 按 mode/key_style 整形（缺数据时可用 MockSensors 补）
      ↓
mqtt_link.publish()          —— 发到 ThingsBoard

ThingsBoard 下发 RPC
      ↓
mqtt_link._on_message()      —— 按话题判断是"直连 RPC"还是"网关 RPC"
      ↓
mqtt_rpc.RpcRouter.dispatch() —— 控灯带 / 控继电器 / 回读状态
      ↓
mqtt_link._reply()           —— 用对的话题回 response（这是"按钮不超时"的关键）
```

改动的既有文件：

- `controller.py`：新增「MQTT 上报」小节（`_init_mqtt` / `_mqtt_publish_state` / `mqtt_status` …），
  `_loop()` 每轮采完推一次，`stop()` 释放连接，配置热加载时 mqtt 段变了才重连
- `config_loader.py`：新增 `normalize_mqtt()`，补默认值 + 校验（**未知字段原样保留**，方便后期扩展）
- `app.py`：`/api/status` 多了 `mqtt` 字段；新增 `/api/mqtt`、`/api/mqtt/preview`、`/api/mqtt/publish`、`/api/mqtt/mock`；命令行加 `--mqtt-mock` / `--mqtt-off`
- `config.py`：版本升到 `v1.7.0`
- `requirements.txt`：加 `paho-mqtt>=1.6`（本机已装 2.1.0，代码兼容 1.x/2.x）

---

## 2. config.yaml 里的 mqtt 段

```yaml
mqtt:
  enabled: true              # 总开关；false 时整个功能不启动，不影响采集和页面
  mode: device               # device = 直连单设备 / gateway = 网关代多设备上报
  host: 192.168.1.100
  port: 1883
  access_token: YOUR_THINGSBOARD_ACCESS_TOKEN   # 设备详情里「复制访问令牌」
  auth_mode: username        # ★ 本平台 1883 口要放 username；标准 ThingsBoard 填 client_id
  client_id: greenhouse-gateway
  username: ''               # 留空则自动用 access_token（auth_mode=username 时）
  password: ''
  keepalive: 60
  qos: 0
  retain: false
  publish_interval: 5        # 上报节流（秒），0 = 每个采集周期都发
  key_style: prefixed        # prefixed: soil_th_humidity / flat: humidity
  telemetry_topic: v1/devices/me/telemetry
  gateway_telemetry_topic: v1/gateway/telemetry
  rpc_request_topic: v1/devices/me/rpc/request/+
  rpc_response_topic: v1/devices/me/rpc/response/
  gateway_rpc_topic: v1/gateway/rpc
  rpc_ack_timeout: 0.6       # 收到 RPC 最多等多久再回执，超时先回 {"queued":true}
  mock: false                # true = 用模拟数据跑通链路（等价于 --mqtt-mock）
```

### mode 怎么选

| | `device`（当前） | `gateway` |
|---|---|---|
| 话题 | `v1/devices/me/telemetry` | `v1/gateway/telemetry` |
| 载荷 | 扁平对象 `{"soil_th_humidity":61.2, ...}` | `{"soil_th":[{ts,values}]}` |
| ThingsBoard 里 | 全在 `gateway` 一台设备下 | 按子设备分开，像一个温室 |
| 适合 | 作业演示、快速验收 | 想展示"网关管多台设备"的语义 |

`mode: gateway` 需要先在 ThingsBoard 里存在对应子设备（或先发 `v1/gateway/connect` 让平台自动建）。

---

## 3. 怎么跑

```powershell
cd D:\Docker\greenhouse
python app.py                          # 正常模式：采真实数据 + 上报
python app.py --mqtt-mock              # 模拟数据模式：仿真平台没开也能验证链路
python app.py --mqtt-off               # 临时不连 MQTT（不改配置文件）
```

启动时会多打印一行：

```
 MQTT : 192.168.1.100:1883  模式=device  认证=username  上报周期=5.0s  模拟数据=否
```

改 `config.yaml` 的 mqtt 段不用重启（热加载，5 秒内生效，只有 mqtt 段变了才重连）。

---

## 4. 新增接口

```powershell
curl http://127.0.0.1:8000/api/mqtt           # 连接状态 + 收发统计 + 支持的 RPC 方法
curl http://127.0.0.1:8000/api/mqtt/preview   # 看这一轮"打算发什么"（不真发）
curl http://127.0.0.1:8000/api/mqtt/preview?mock=1   # 用模拟数据预览
curl -X POST http://127.0.0.1:8000/api/mqtt/publish  # 立刻推一次
curl -X POST http://127.0.0.1:8000/api/mqtt/mock -H "Content-Type: application/json" -d "{\"enabled\":true}"
```

`/api/mqtt` 返回里有用的字段：

| 字段 | 含义 |
|---|---|
| `connected` | 是否在线（被抢占时会变 false 并重连） |
| `pub_ok` / `pub_fail` | 累计发布成功/失败条数 |
| `last_topic` / `last_payload` | 最近一次发的内容（排查格式问题最直接） |
| `rpc_count` / `last_rpc` | 收到过几次 RPC、最近一次是什么方法 |
| `last_error` | 出问题时看这里（会直接写明"令牌被占用"这类原因） |
| `rpc_methods` | 支持的方法清单 |

---

## 5. RPC 方法表（第 3 题）

| 方法名（不区分大小写） | 参数 | 作用 |
|---|---|---|
| `setLight` / `setColor` / `setLamp` | `{"channel":0-4,"value":0-255}` | 控灯带某个通道 |
| `setLight` | `{"values":[255,0,128,0,255]}` | 一次写多个通道 |
| `setAll` | `{"value":0-255}` | 灯带全部通道同一值 |
| `setDO` / `setCoil` / `setRelay` | `{"channel":0-6,"on":true}` | 控 7 路继电器 |
| `setState` | `{"state":true}` | 兼容 ThingsBoard 仪表板按钮的默认方法名 |
| `getState` | `{}` | 回读当前 DO 与灯带通道值 |
| `ping` | `{}` | 连通性测试 |

### "按钮超时"到底怎么解决的

ThingsBoard 的 RPC 按钮流程是：`点按钮 → 平台发请求 → 设备执行 → 设备必须回一条 response → 按钮才熄灭`。
不回、或者**回错话题**，按钮就一直转圈直到超时。这里做了三件事：

1. **一定会回**——包括方法名不支持的情况，也会回 `{"ok":false,"error":"不支持的方法..."}`；
2. **回对话题**——设备在 ThingsBoard 里勾了「是网关」时走 `v1/gateway/rpc`（载荷带 `device`/`id`/`data`），
   普通设备走 `v1/devices/me/rpc/response/{id}`。代码**两套都订阅**，按来路自动选；
3. **不让串口拖慢回执**——RPC 交给单线程执行器跑，超过 `rpc_ack_timeout`（默认 0.6 秒）
   先回 `{"ok":true,"queued":true}`，保证按钮立刻收工。

### 仪表板按钮怎么配

在 ThingsBoard 仪表板里加一个「RPC 控件 / 控制部件」，指向 `gateway` 这台设备，方法名填：

- 控灯带亮度：`setLight`，参数用 JSON `{"channel":0,"value":180}`
- 开某路继电器：`setDO`，参数 `{"channel":5,"on":true}`
- 想最简单：用默认的 `setState`，参数 `{"state":true}` → 灯带全亮 / 全灭

---

## 6. 明天联调的步骤

```
1. 关掉 MQTTBox（重要，否则会互相顶）
2. 开仿真平台「模拟实验」，确认串口数据正常
3. python app.py
4. 浏览器 http://127.0.0.1:8000/mqtt → 看 connected=true
5. ThingsBoard → gateway → 「最新遥测」→ 应能看到 soil_th_humidity / NPK_N / CO2_co2 ... 在实时跳动
6. Python 里先不带串口也行：python app.py --mqtt-mock，遥测里会带 "_mock": 1
7. 第 3 题：在仪表板点按钮 → 灯带变化 + 操作记录里出现「写寄存器」→ 按钮不超时
```

如果第 5 步刷不出来，先看 `http://127.0.0.1:8000/api/mqtt` 的 `last_error` 和 `last_payload`，一眼能定位是"没连上"还是"格式不对"。

---

## 7. 已知问题 / 边界

| # | 问题 | 说明 |
|---|---|---|
| 1 | 一个令牌只能一个客户端 | 见 §0。MQTTBox 和网关不能同时连。要并行测试就给网关新建一台 ThingsBoard 设备拿另一个令牌 |
| 2 | `mode: gateway` 的子设备要先存在 | 否则遥测无处落地；先建设备或先发 `v1/gateway/connect` |
| 3 | 模拟数据不是物理模型 | `MockSensors` 只是按通道名猜合理区间的随机游走，用来验证链路，别当真实数据看 |
| 4 | 灯带控制需要仿真平台在跑 | `--mqtt-mock` 只影响上报，**不**模拟执行器动作（RPC 会返回 `mock:true` 且不下发） |
| 5 | 历史遥测不会自动清理 | ThingsBoard 那边的保留策略按平台默认，本程序不做处理 |

---

## 8. 后期好加功能的地方

- **加 RPC 方法**：`mqtt_rpc.py` 里 `@router.register('方法名')`，不用碰传输层
- **改上报字段风格**：`telemetry.build_messages()`，或直接用 `key_style: flat`
- **按设备分主题上报**：`mode: gateway` 已实现，也可再按设备拆成多条消息
- **属性下发（云端配置阈值）**：订阅 `v1/devices/me/attributes` 之类，`MqttLink._on_message` 里加一个分支即可
- **多条上报目标**（阿里云/腾讯云）：`MqttLink` 与 `RPC` 解耦，多开一个实例即可

---

## 9. 本次自测结果

自测脚本保留在项目里了：**`mqtt_selftest.py`**，以后改 MQTT 相关代码可以直接回归：

```powershell
python mqtt_selftest.py      # 31 项，全部通过时退出码为 0
```

| 测试 | 结果 |
|---|---|
| MQTT 模块自测（31 项：载荷整形 / RPC 路由 / 回执话题 / 超时先回执 / 真连 broker） | **31 通过 0 失败** |
| Flask 回归（28 项：页面、原有接口、MQTT 新接口、配置保存往返） | **28 通过 0 失败** |
| 真连 broker：认证 + 订阅 + 发布遥测 | 通过（被外部客户端抢占时会自动重连并给出提示） |

> 回归是在项目**副本**里跑的（串口改成不存在的 COM199、mqtt 关闭），
> 所以没有碰你正在 8000 端口跑的那个实例，也没动 COM200。
> 实测你那个实例在配置热加载后仍返回 HTTP 200、5 张设备卡、3 条规则，未受影响。
