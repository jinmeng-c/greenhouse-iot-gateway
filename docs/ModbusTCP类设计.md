# Modbus TCP 传感数据读写 · 类设计说明

> 对应作业：**「使用 ModbusTCP 协议，先设计类，再实现读写传感数据」**
> 代码实现：`modbus_tcp.py`（类） + `tcp_monitor.py`（给网页用的门面） + `app.py`（`/api/tcp/read`、`/api/tcp/write`）

---

## 一、需求分析

| 需求 | 说明 |
|---|---|
| 协议 | Modbus TCP（MBAP 报文头 + PDU），端口默认 502 |
| 读 | 功能码 01 读线圈、02 读离散输入、03 读保持寄存器、04 读输入寄存器 |
| 写 | 功能码 05 写单线圈、06 写单寄存器、15 写多线圈、16 写多寄存器 |
| 多设备 | 一个网口下可能有多个从站（unit id），要能批量读写 |
| 数据类型 | 线圈 → 0/1；寄存器 → 16 位无符号整数（可带换算系数） |
| 容错 | 超时、连接被拒、从站异常码、事务号/功能码不匹配都要能识别并给出可读原因 |

## 二、类图

### 2.1 ASCII 版（可直接贴进文档）

```
                          ┌─────────────────────┐
                          │   ModbusError       │  «exception»
                          │  (协议/通信异常)     │
                          └─────────────────────┘
                                    △ 抛出

   ┌────────────────────────────────────────────────────────────┐
   │  ModbusTcpClient                        «通信层»           │
   ├────────────────────────────────────────────────────────────┤
   │ - host : str        - port : int       - unit : int        │
   │ - timeout : float   - sock : socket    - _tid : int        │
   │ - tx/rx/last_tx/last_rx : 统计与留痕                        │
   ├────────────────────────────────────────────────────────────┤
   │ + connect() / close() / __enter__ / __exit__               │
   │ + read_coils(addr,count)                                   │
   │ + read_discrete_inputs(addr,count)                         │
   │ + read_holding_registers(addr,count)                       │
   │ + read_input_registers(addr,count)                         │
   │ + read(func,addr,count)          ← 按功能码统一分派         │
   │ + write_coil(addr,on)  + write_register(addr,value)        │
   │ + write_coils(addr,bits) + write_registers(addr,values)    │
   │ + _transact(func,payload)        ← 封装 MBAP 收发           │
   └────────────────────────────────────────────────────────────┘
                    △ 被使用（依赖）
   ┌────────────────────────────────────────────────────────────┐
   │  Point                               «抽象基类 / 点位层»   │
   ├────────────────────────────────────────────────────────────┤
   │ # name : str   # addr : int   # count : int   # unit : str │
   │ # value : list # updated_at : float                        │
   ├────────────────────────────────────────────────────────────┤
   │ + read_from(client)*        + write_to(client,value)*      │
   │ + is_writable() : bool      + to_dict() : dict             │
   └────────────────────────────────────────────────────────────┘
             △                    △
    ┌────────┴────────┐   ┌───────┴──────────────┐
    │  CoilPoint      │   │  RegisterPoint       │
    │ func=1 读/05写  │   │ func=3 读/06写,scale │
    └────────┬────────┘   └───────┬──────────────┘
             △                    △
    ┌────────┴────────┐   ┌───────┴──────────────┐
    │DiscreteInputPt  │   │ InputRegisterPoint   │
    │ func=2 只读     │   │ func=4 只读          │
    └─────────────────┘   └──────────────────────┘

   ┌────────────────────────────────────────────────────────────┐
   │  SensorDevice                        «设备层（一台从站）»  │
   ├────────────────────────────────────────────────────────────┤
   │ - unit_id : int      - name : str    - points : List[Point]│
   │ - online : bool      - last_error : str   - last_ms : int  │
   ├────────────────────────────────────────────────────────────┤
   │ + add(point) / point(name)                                 │
   │ + read_all(client) : List[dict]    ← 逐点位多态读          │
   │ + write(client,name,value) : dict  ← 逐点位多态写          │
   └────────────────────────────────────────────────────────────┘
             ◆ 组合 (1..n) Point

   ┌────────────────────────────────────────────────────────────┐
   │  SensorHub                           «聚合层（多设备）»    │
   ├────────────────────────────────────────────────────────────┤
   │ - client : ModbusTcpClient  - devices : List[SensorDevice] │
   ├────────────────────────────────────────────────────────────┤
   │ + add(device) / device(unit_id)                            │
   │ + poll() : dict      ← 一条连接里把所有设备读一遍           │
   │ + write(unit,name,value) : dict                            │
   └────────────────────────────────────────────────────────────┘
             ◆ 组合 SensorDevice      ◆ 组合 ModbusTcpClient
```

### 2.2 Mermaid 版（贴到 mermaid.live 或 Typora 直接出图）

```mermaid
classDiagram
    class ModbusError
    class ModbusTcpClient {
        +str host
        +int port
        +int unit
        +float timeout
        +connect()
        +close()
        +read_coils(addr, count) list
        +read_discrete_inputs(addr, count) list
        +read_holding_registers(addr, count) list
        +read_input_registers(addr, count) list
        +read(func, addr, count) list
        +write_coil(addr, on)
        +write_register(addr, value)
        +write_coils(addr, bits)
        +write_registers(addr, values)
        +_transact(func, payload) bytes
    }
    class Point {
        <<abstract>>
        +str name
        +int addr
        +int count
        +str unit
        +list value
        +read_from(client)*
        +write_to(client, value)*
        +is_writable() bool
        +to_dict() dict
    }
    class CoilPoint {
        +func = 1
        +read_from(client)
        +write_to(client, value)
    }
    class DiscreteInputPoint {
        +func = 2
        +is_writable() bool
    }
    class RegisterPoint {
        +func = 3
        +float scale
        +list raw
        +read_from(client)
        +write_to(client, value)
    }
    class InputRegisterPoint {
        +func = 4
        +is_writable() bool
    }
    class SensorDevice {
        +int unit_id
        +str name
        +list points
        +bool online
        +add(point)
        +point(name)
        +read_all(client) list
        +write(client, name, value) dict
    }
    class SensorHub {
        +ModbusTcpClient client
        +list devices
        +add(device)
        +device(unit_id)
        +poll() dict
        +write(unit, name, value) dict
    }
    Exception <|-- ModbusError
    Point <|-- CoilPoint
    Point <|-- RegisterPoint
    CoilPoint <|-- DiscreteInputPoint
    RegisterPoint <|-- InputRegisterPoint
    SensorDevice o-- "1..n" Point
    SensorHub o-- "1..n" SensorDevice
    SensorHub o-- ModbusTcpClient
    Point ..> ModbusTcpClient : read_from / write_to
    SensorDevice ..> ModbusError : 捕获
```

## 三、类清单

| # | 类 | 类型 | 职责 | 关键方法 | 代码位置 |
|---|---|---|---|---|---|
| 1 | `ModbusError` | 异常类 | 统一的协议/通信异常，带可读原因 | — | [modbus_tcp.py:43](greenhouse/modbus_tcp.py#L43) |
| 2 | `ModbusTcpClient` | 通信层 | 管一条 TCP 连接：MBAP 封装/解析、事务号、异常码、统计 | `_transact`、4 个 `read_*`、4 个 `write_*`、`read()` 分派 | [modbus_tcp.py:50](greenhouse/modbus_tcp.py#L50) |
| 3 | `Point` | 抽象基类 | 一个数据点位的公共部分（名称/地址/数量/单位/最近值） | `read_from()`、`write_to()`、`is_writable()`、`to_dict()` | [modbus_tcp.py:236](greenhouse/modbus_tcp.py#L236) |
| 4 | `CoilPoint` | 子类 | 线圈点位（01 读 / 05 写），值是 0/1 | 重写 `read_from` / `write_to` | [modbus_tcp.py:273](greenhouse/modbus_tcp.py#L273) |
| 5 | `DiscreteInputPoint` | 子类 | 离散输入（02），只读 | 只改读法 + `is_writable=False` | [modbus_tcp.py:295](greenhouse/modbus_tcp.py#L295) |
| 6 | `RegisterPoint` | 子类 | 保持寄存器（03 读 / 06 写），支持 scale 换算 | 重写 `read_from` / `write_to` | [modbus_tcp.py:305](greenhouse/modbus_tcp.py#L305) |
| 7 | `InputRegisterPoint` | 子类 | 输入寄存器（04），只读 | 只改读法 + `is_writable=False` | [modbus_tcp.py:337](greenhouse/modbus_tcp.py#L337) |
| 8 | `SensorDevice` | 设备层 | 一台从站（unit id）：组合若干点位，负责批量读 / 单点写、在线状态 | `add`、`read_all`、`write` | [modbus_tcp.py:349](greenhouse/modbus_tcp.py#L349) |
| 9 | `SensorHub` | 聚合层 | 多台设备 + 一条连接：一次连接里把所有设备读完 | `poll`、`write` | [modbus_tcp.py:425](greenhouse/modbus_tcp.py#L425) |

## 四、设计要点

### 4.1 分四层，每层只管一件事（单一职责）
| 层 | 类 | 只负责 |
|---|---|---|
| 通信层 | `ModbusTcpClient` | 帧怎么发、怎么收、怎么校验 |
| 点位层 | `Point` 家族 | 一个点位"怎么读""怎么写""值长什么样" |
| 设备层 | `SensorDevice` | 一台从站的边界：unit id、点位集合、在线状态 |
| 聚合层 | `SensorHub` | 多台设备怎么组织、连接怎么复用 |

好处：串口版 RTU 只要再写一个 `ModbusRtuClient`，点位层和设备层一行都不用改。

### 4.2 继承 + 多态（这是"设计类"的核心得分点）
`Point` 是抽象基类，`read_from()` / `write_to()` 只声明不实现；
4 个子类各自实现**同一个方法名、不同功能码**：

```python
for p in device.points:
    p.read_from(client)      # 线圈走 01、离散输入走 02、保持寄存器走 03、输入寄存器走 04
```

调用方不需要通过 if-else 判断功能码，这体现了多态。加一种新点位（比如 32 位寄存器）只需新增一个子类，已有代码不动（**开闭原则**）。

### 4.3 组合（不是继承滥用）
- `SensorDevice` **拥有** 若干 `Point`（◇ 组合）
- `SensorHub` **拥有** 一个 `ModbusTcpClient` + 若干 `SensorDevice`

"设备是不是一种点位？" → 不是，所以不用继承，用组合。这是很好的设计取舍点。

### 4.4 只读点位用继承"收口"
`DiscreteInputPoint` 继承 `CoilPoint`、`InputRegisterPoint` 继承 `RegisterPoint`，只覆写两点：
读的方法名 + `is_writable()` 返回 `False`。
→ 写只读点位时，`SensorDevice.write()` 里 `is_writable()` 一拦，直接报错，不会发非法帧。

### 4.5 报文校验比"只看 CRC"更严
`_transact()` 逐项校验：**协议号=0**、**长度字段合理**、**事务号回显一致**、**从站号一致**、**功能码一致**、**异常码翻译成中文**（1 非法功能码 / 2 非法数据地址 / 3 非法数据值 …）。

### 4.6 连接用上下文管理器
```python
with ModbusTcpClient('10.201.73.77', 502, unit=1) as c:
    vals = c.read_holding_registers(2, 2)
```
退出 `with` 自动关连接，不会漏 socket。

## 五、典型流程

### 5.1 读一次（多设备批量）
```
SensorHub.poll()
  └─ client.connect()
      └─ for device in devices:
             device.read_all(client)
                └─ for point in device.points:
                       point.read_from(client)          ← 多态
                          └─ client.read_holding_registers(addr, count)
                                └─ client._transact(03, 地址+数量)   ← MBAP 收发
```

### 5.2 写一次
```
SensorHub.write(unit, "寄存器2", 100)
  └─ device = device(unit)
      └─ device.write(client, "寄存器2", 100)
            └─ point = point("寄存器2");  检查 is_writable()
                └─ point.write_to(client, 100)              ← 多态
                      └─ client.write_register(addr, 100)
                            └─ client._transact(06, 地址+值)
```

## 六、实测（对着 MThings 的 Modbus TCP 服务端，10.201.73.77:502）

```
读保持寄存器 地址2 数量2   → [30, 60]    TX 00 01 00 00 00 06 01 03 00 02 00 02
                                        RX 00 01 00 00 00 07 01 03 04 00 1E 00 3C
读线圈      地址0 数量2   → [0, 0]
写寄存器    地址2 = 30     → RX 00 03 00 00 00 06 01 06 00 02 00 1E   （原值回写，未改数据）
写线圈      地址0 = 0      → RX 00 04 00 00 00 06 01 05 00 00 00 00

SensorHub.poll()          → 4 个点位全对，77 ms
写只读点位                → 被 is_writable() 拦住，不发帧
越界值 / 非法功能码        → 接口返回 400
```

## 七、和网页的关系

| 网页操作 | 后端调用链 |
|---|---|
| 「📥 立即读取」 | `POST /api/tcp/read` → `tcp_monitor.read_points()` → `SensorDevice.read_all()` → `Point.read_from()` → `ModbusTcpClient` |
| 每行「写」按钮 | `POST /api/tcp/write` → `tcp_monitor.write_point()` → `SensorDevice.write()` → `Point.write_to()` → `ModbusTcpClient` |

`tcp_monitor.py` 只是**函数式门面**（保留旧接口给 Flask 用），真正的类都在 `modbus_tcp.py`。
