# 温室物联网系统 · 网页网关 + 鸿蒙 App

> **一个系统的两端**：PC 浏览器里的网页网关，和手机上的鸿蒙 App。它们共用一份设备台账、一套 REST 接口、一套人脸/门禁流程和一套 HLS 鉴权机制——改一处配置，两端同时生效。

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.x-000000?logo=flask&logoColor=white)
![Modbus](https://img.shields.io/badge/Modbus-RTU%20%2F%20TCP-1f6feb)
![MQTT](https://img.shields.io/badge/MQTT-ThingsBoard-660066?logo=mqtt&logoColor=white)
![HarmonyOS](https://img.shields.io/badge/HarmonyOS-App%20端-3B7BFF?logo=harmonyos&logoColor=white)

## 1. 这个系统解决什么问题

温室里有一块 ADAM-4150 采集控制器和一批 485 传感器（土壤温湿度、氮磷钾、光照、CO₂ 等），传统做法是「每接一台设备改一次代码」。

本系统把设备全部抽象成一份 **`config.yaml` 设备台账**：加设备 = 加一段 YAML，网页、接口、MQTT、采集周期、控制通道自动生成，改完热加载生效，不用重启、不用改代码。**网页端和 App 端都从这份台账长出来**，所以两端永远一致。

在此之上，把「看得到」（传感器曲线 + 视频）、「控得住」（继电器/风机/补光灯）、「认得出」（人脸开门、车牌入场、植物生长期识别）串成一条完整链路。

## 2. 两端怎么联动

这是**同一个系统的两个客户端**，不是两个独立项目：

| 能力 | 网页网关（PC 浏览器） | 鸿蒙 App（手机） | 共用/联动点 |
|---|---|---|---|
| 传感器 | 卡片 + 实时值 + 曲线 | 首页卡片、下拉刷新 | `/api/status`、同一份 `config.yaml` 台账 |
| 控制 | 单个执行器开关、全部一键 | 规则开关、继电器 | `/api/control`、功能码 05/0F |
| 登录 / 门禁 | 网页密码 + 人脸解锁开门 | `FaceVerify` 页调网关验证 | 同一 `auth.yaml` 阈值、同一 `face_db`、同一 30 s 验签窗口 |
| 人脸录入 | 网页端录入 | `FaceEnroll` 页拍照上传 | 照片落到网关同一个 `face_db/` 目录，**手机录的人脸，网页端立刻能用来开门** |
| 视频 | 网页 `<video>` 播 HLS | `AVPlayer` 播 HLS | 同一套 m3u8 动态注入 token 的鉴权机制 |
| 植物 | 识别结果 + 补光策略 | `PlantMonitor` 页 | `/api/plant`、同一个 YOLO 服务 |
| 车牌 | 识别 + 入场记录 | —（手机端不展示） | `plate_db.json` |
| 云端 | MQTT 网关模式上报 ThingsBoard | `TbApi` 登录、看遥测 | 同一套 13 台设备映射（`TbDeviceMap`） |

实测过的联动场景：**手机上录入人脸 → 网页端点「人脸解锁」→ 门锁继电器脉冲开合**；手机切执行器 → 网页端 1 s 内同步显示；网页端改台账 → 手机端下拉即见新设备。

## 3. 系统架构

```text
        ┌───────────────┐            ┌───────────────┐
        │  网页网关 :8000 │            │  鸿蒙 App      │   ← 两个客户端
        │  (PC 浏览器)    │            │  (PC 手机)     │
        └───────┬───────┘            └───────┬───────┘
                │     同一个 Flask 后端、同一套 REST 接口
                └──────────────┬─────────────┘
                               ▼
  ┌──────────────────────────────────────────────────────────────┐
  │  Flask 网关                                                  │
  │  ├─ controller.py   采集轮询 / 控制写入 / 操作审计            │
  │  ├─ config_loader   YAML 台账校验 + 自动备份 + 热加载          │
  │  ├─ auth / face     SHA-256 登录 + 人脸解锁门禁               │
  │  ├─ media_hub       HLS 直播 + 录像（m3u8 动态注入 token）    │
  │  └─ plant / plate   植物生长期识别 / 车牌识别                 │
  └───────┬───────────────────────────┬──────────────────────────┘
          │ MQTT（网关模式）           │ Modbus RTU / TCP
          ▼                           ▼
   ThingsBoard 遥测 / RPC      7 台 Modbus 设备（RS485 → COM200）
```

## 4. 六条独立链路

| 链路 | 做了什么 | 关键实现 |
|---|---|---|
| 采集 | 7 台设备、30 个数据点，1~5 s 轮询 | 功能码 01/02/03 统一读写层，CRC-16 自校验，异常不污染整轮 |
| 控制 | 8 路线圈开关、全部执行器一键 | 功能码 05/0F，操作写审计日志，失败回显原始帧 |
| 身份 | 网页密码 + 人脸解锁门禁 + App 录入 | SHA-256 不存明文；facenet-pytorch + vggface2，阈值可调 |
| 音视频 | HLS 直播 / 录像 | 分片鉴权问题的解法：**m3u8 动态注入 token**（网页和 App 同一套） |
| 云端 | 网关模式 MQTT 上报 ThingsBoard | `v1/gateway/telemetry` + RPC 下发，13 台设备映射 |
| 植物 | 火龙果 4 个生长期识别 → 补光策略 | YOLO11n 推理服务（`plant_vision/`），按阶段下发红蓝白配比 |

## 5. 验收数据（可复现）

| 指标 | 结果 | 怎么验的 |
|---|---|---|
| 采集稳定性 | **54 轮连续采集，0 次校验错误** | 逐轮记录 CRC 与应答码 |
| 云端可见性 | **13 台 ThingsBoard 设备遥测持续增长** | 平台侧看板对照 |
| 接口完整度 | **30 个 REST 接口** + 每个接口的错误分支 | `test_api.py` 自测 |
| 前端 | 11 个 JS/CSS 模块、4 个 HTML 模板全量拆分 | 无内联脚本，可维护 |
| App | **7 个页面编译通过**（29 个 ArkTS 文件 / 5,828 行） | [鸿蒙 App 仓库](https://github.com/jinmeng-c/greenhouse-harmony-app) |
| 交付物 | 657 行交接文档（行号索引 / 问题清单 / 验收清单 / 回滚路径） | `docs/` |

### 关键问题与处理

1. **HLS 分片无法携带鉴权头**：播放器只拉取 m3u8 清单，分片请求不会带上 Cookie。处理方式为服务端在 m3u8 中动态注入 `token` 参数，网页端与 App 端共用同一方案。
2. **ffmpeg dshow 枚举异常导致录像快放**：采集帧率与实际帧率不一致。处理方式为改用 OpenCV 采帧，并按实测帧率写入时间戳。
3. **Modbus 负温度被按无符号解析**（显示为 6550.9 ℃）：处理方式为补码修正，并补充单位换算单元测试。

## 6. 快速开始

```powershell
git clone https://github.com/jinmeng-c/greenhouse-iot-gateway.git
cd greenhouse-iot-gateway
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt          # 基础：网页 + 采集 + 控制
python -c "import hashlib;print(hashlib.sha256('你的新密码'.encode()).hexdigest())"   # 填进 auth.yaml
python app.py --mqtt-off                 # 先不连云端；浏览器打开 http://127.0.0.1:8000
```

> **完整部署（人脸 / 车牌 / 视频 / 植物识别 / 云端）请看 [docs/部署指南.md](docs/部署指南.md)**：里面按「装什么→得到什么→改哪几行→怎么验证」写全了，照着做就能落地。

注意事项：

- 登录密码必须先在 `auth.yaml` 填哈希（默认是占位值，不填登不进去）；
- 没有 Modbus 从站时传感器显示「无有效应答」，这是预期；
- 缺 `opencv/torch/hyperlpr3/ffmpeg/ultralytics` 只会关掉对应功能，**不会让网关起不来**（代码已做降级）。

**手机端**：用 DevEco Studio 打开 [鸿蒙 App 仓库](https://github.com/jinmeng-c/greenhouse-harmony-app)，把 `TbPrefs.ets` 里的地址改成这台电脑的局域网 IP，Run 到模拟器/真机即可与网页端联动。

## 7. 目录结构

```text
.
├─ app.py                # Flask 入口 + JSON 接口（网页端与 App 端共用）
├─ controller.py         # 采集 / 控制 / 审计（2243 行）
├─ config_loader.py      # 台账校验 / 备份 / 热加载
├─ config.yaml           # 设备台账（串口、设备、规则、MQTT、植物识别）
├─ auth.yaml             # 登录、摄像头编号、人脸阈值
├─ media.yaml            # 音视频通道参数
├─ modbus_core.py        # Modbus RTU 底层（CRC16、功能码、应答校验）
├─ modbus_tcp.py         # Modbus TCP 客户端
├─ mqtt_link.py / mqtt_rpc.py / mqtt_selftest.py   # 云端链路
├─ media_hub.py / media_api.py                     # HLS 直播与录像
├─ face_auth.py / auth_api.py / door_api.py        # 身份与门禁
├─ plate_rec.py / plate_api.py                     # 车牌识别
├─ plant_api.py / plant_vision_service.py          # 植物生长期
├─ rules.py / telemetry.py                         # 规则与遥测
├─ static/  templates/                             # 网页端（模块化，无内联脚本）
├─ plant_vision/                                   # YOLO11n 训练/推理代码 + 样例 + 权重
└─ docs/                                           # 操作手册、接入说明、问题清单、交接文档
```

## 8. 文档

- [`docs/部署指南.md`](docs/部署指南.md) — **从这里开始**：前置条件、依赖、配置、验证、常见问题
- [`docs/操作手册.md`](docs/操作手册.md) — 换电脑部署全流程（含常见报错）
- [`docs/MQTT接入说明.md`](docs/MQTT接入说明.md) — ThingsBoard 网关模式怎么接
- [`docs/ModbusTCP类设计.md`](docs/ModbusTCP类设计.md) — 协议层设计
- [`docs/优化清单.md`](docs/优化清单.md) — 已做/待做的工程化清单
- [`docs/交接文档.md`](docs/交接文档.md) · [`docs/交接文档_v1.7.0.md`](docs/交接文档_v1.7.0_20261109_1654.md) — 行号索引 / 问题清单 / 验收 / 回滚
- [`docs/温室网关速查.html`](docs/温室网关速查.html) — 单页速查表

## 9. 关于本仓库的脱敏

这是从真实交付包整理出的可公开版本，已做以下处理：

- **不入库**：人脸库 `face_db/`、人脸/车牌模型 `models/`（124 MB）、内置 `ffmpeg`（62 MB）、运行日志、录像、车牌运行库、配置备份。
- **已替换**：`auth.yaml` 的密码哈希与会话密钥、`config.yaml` 的 ThingsBoard `access_token`、本机绝对路径。
- 人脸与车牌模型需自行准备（`facenet-pytorch` + `hyperlpr3` 首次运行自动下载）。

> 代码由我主导需求拆解与验收，AI 编程 Agent 出码；每个模块都配了可复现的验收命令和回滚路径，详见 `docs/` 里的交接文档。
