# UDP ECN 出口试跑台（Flask）

给网管使用的本地 UDP 出口 ECN 验证页：在本机**真实发送 UDP 报文**，让一个带“标记线 + 满队尾丢”策略的出口队列对支持 ECN 的包打 `CE` 标记，验证：

1. 出口打的 ECN 拥塞标记能否随真实报文到达接收端（接收端用 `IP_RECVTOS` 读 IP 首部 ECN 位）；
2. 接收端读到标记后逐包回告，拥塞持续时回告持续；
3. 发端**只按本轮收到的回告**降速；
4. 网页可一键屏蔽回告，用**同一负载**重跑做对照（回告中断 → 发端不降速 → 持续丢包）。

页面实时显示 **标记数、丢包数、回告次数、实际发包速率**，另有队列长度、接收 CE 数、目标速率、降速次数、时间曲线、拓扑图、结论横幅与历史记录。

同一页面下方的 **② 出口映射空闲保活演练** 另有一块独立面板：网管可设出口映射的**空闲时限**、选择**是否保活**（固定周期 / 临近到期才发），并**暂停/恢复样例终端的业务发包**；样例终端在本机实发 UDP，采集端可从网页向最近用过的映射端口发**下行探测**，页面显示映射端口、探测是否在终端实收，以及**实发保活包数**。（详见下文“空闲保活演练”。）

## 空闲保活演练（页面 ②）

拓扑（同样是真实 UDP，全部 127.0.0.1，端口动态分配）：

```
样例终端 Terminal              出口映射 Egress                      采集端 Collector
业务包/保活包  --UDP:终端源端口--> 入口收包，按“实收时刻”续期
（重建时换源端口）               每代映射绑定一个映射端口 M
     ^                          探测到 M：映射仍有效才转发给终端
     |                          映射失效则不转发（计数“拒绝”）
     +--- 终端读探测包（probe_id 原样读回，确认真实收到）<--------- 网页 POST /api/drills/probe
```

规则（实现与单测/实测逐条对应）：

| 规则 | 实现 |
| --- | --- |
| 出口收到**首个业务包**才建立映射 | `MappingStore.on_business` 首次见该终端地址即建映射；`on_keepalive` 找不到有效映射返回 None（不建立、计“孤立保活”） |
| 只有**实收到**业务包/保活包才续期 | 续期只发生在出口 `recvmsg` 收到报文时，`now` 取实收时刻；终端自记“已发送”不参与出口续期 |
| 映射空闲时限可设 | 页面/API 参数 `idle_timeout_s`；`now - last_activity >= idle_timeout` 即失效 |
| 开保活时静默期间保住映射 | 终端在静默期实发保活包；出口实收即续期。两种方式：**固定周期**（`keepalive_interval_s`）或**按最近一次上行推迟到临近到期**（`deferred`，距最近上行 `idle - lead` 秒才发） |
| 到期后由**下一笔业务包**换端口重建 | 终端静默满一个空闲时限后换源端口；新业务包在新地址建新一代映射、分配新映射端口 |
| 探测只在目标端口映射**仍有效**时转发 | 每个映射端口有独立出口 socket；收到探测当下查 `mapping.is_active(now)`，有效才 `sendto` 终端，否则计“拒绝” |
| 重建后可选新旧端口 | 探测目标 `latest`（最近映射端口）/ `previous`（上一代）/ 具体端口号；页面各有一个按钮 |
| 页面显示端口、探测是否终端实收、实发保活数 | 指标卡：最近/上一代映射端口、实发保活包数（及出口实收）、探测终端实收数；映射表逐代列出端口、状态、建/到期时刻、业务/保活计数、探测转发/拒绝；动作流水逐条显示“建映射/续期/保活/到期/换端口/探测转发/拒绝/终端实收” |
| 暂停/恢复样例终端业务发包 | 运行中按钮 `POST /api/drills/pause`；暂停只停业务包，保活照常（正是演练场景） |

### 页面操作（保活演练）

1. 选 **开保活 · 固定周期** → **开始演练**：终端 5pps 发业务包，出口建立映射（页面出现映射端口与终端源端口）。
2. 点 **暂停业务发包**：终端静默，页面“距最近上行/静默”增长；保活包按周期实发，映射状态保持“有效”，`到期` 计数不增长。对 **→ 探测最近映射端口**，结果为“终端已实收”。
3. 点 **关闭保活** 后继续静默超过空闲时限：映射变为“已到期”，`到期` 计数 +1；再探测最近端口 → “出口拒绝（映射失效）”。
4. 点 **恢复业务发包**：终端换源端口，下一笔业务包建立第 2 代映射（新映射端口），上一代旧端口保留在“上一代映射端口”卡与映射表中。
5. 分别点 **探测最近映射端口**（新端口）与 **探测上一代端口**：前者转发并在终端实收，后者被出口拒绝。
6. 结束时结论横幅按本轮实际观测给出（保住映射 / 到期重建）。

参数：空闲时限 `idle_timeout_s`、演练时长 `drill_duration_s`、业务速率/包大小、保活开关、保活方式（fixed/deferred）、固定周期、推迟提前量、探测包大小。样例见 `samples/keepalive-drills.json`（固定周期 / 推迟保活 / 不开保活到期重建）。

### 保活演练 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/drills/profiles` | 保活演练样例与默认参数 |
| POST | `/api/drills` | 启动演练，body `{"params": {...}}` |
| POST | `/api/drills/stop` | 停止 |
| POST | `/api/drills/keepalive` | 运行中开关保活 `{"enabled": bool}` |
| POST | `/api/drills/pause` | 暂停/恢复业务发包 `{"paused": bool}` |
| POST | `/api/drills/probe` | 下行探测 `{"target": "latest"\|"previous"\|<端口>}`，返回出口是否转发、终端是否实收 |
| GET | `/api/drills/current` | 当前演练：映射表、计数、探测结果、动作流水 |
| GET | `/api/drills/history` | 历史（进程内最近 30 条） |
| GET | `/api/drills/<drill_id>` | 单次演练详情 |

## 拓扑（全部是真实 UDP 套接字，走 127.0.0.1 内核协议栈）

```
发端 Sender(Flask 进程内线程)
  速率控制环：每 0.5s 按本轮新增 CE 回告 ×0.6 降速（无回告则不动）
  置 IP_TOS=ECT(0)=0x02 真实 ECN 位
        │  UDP :9101（数据报文，二进制头+填充载荷）
        ▼
出口队列 EgressQueue（app/queue.py）
  队列长度 ≥ 容量(默认100)      → 丢弃新到包（tail drop），计 drops
  队列长度 ≥ 标记线(默认20) 且 ECT → sendmsg(IP_TOS=CE=0x03) 改写标记，计 marks
  非 ECT 包即使越线也不标
  按“出口带宽 Mbps”对转发做节拍，制造真实积压
        │  UDP :9102（TOS 可能是原样 ECT 或改写后的 CE）
        ▼
接收端 Receiver
  recvmsg + IP_TOS 辅助消息读实收 TOS/ECN，统计 CE 与 ECN 分布
  每收到一个数据报就编码一条回告（含读到的 tos/seq）
        │  UDP :9103（回告，每包一条；拥塞持续则持续回告）
        ▼
发端回告口 FeedbackListener → Counters → 速率控制环
  回告闸门（页面/API 可实时屏蔽/恢复）：屏蔽时回告在接收端被计数丢弃，不进入 UDP
```

> ECN 位是 IPv4 TOS 字节低 2 位：`00 Not-ECT / 01 ECT(1) / 10 ECT(0) / 11 CE`。
> 本项目不模拟这些位——已在 Linux 6.8 loopback 上实测四种编码与 CE 改写均可原样到达（见 `tests/test_protocol_ecn.py`）。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/
```

- 只发布 TCP 8000（网页/API）。UDP 9101/9102/9103 仅在容器内 loopback 使用，无需发布 UDP 端口。
- `./data` 与 `./reports` 挂载进容器：每轮结果 JSON 落 `data/runs/`，自测报告落 `reports/`。
- 运行容器内自测（单元测试 + 四组真实 UDP 场景 + HTTP 冒烟）：

```bash
docker compose run --rm selftest
# 报告：reports/selftest-result.json
```

> 本交付环境没有 Docker CLI/daemon，Docker 构建未在本机执行；已用同版本 Python（3.11）直接运行全部代码与自测。Dockerfile 基于 `python:3.12-slim`，依赖仅 `Flask==3.1.3`。

## 本地直接运行（无 Docker）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app.server            # 默认 0.0.0.0:8000，可用 WEB_HOST/WEB_PORT 覆盖
```

无头自测（不需要 Flask；四组真实 UDP 试跑 + 33 条断言）：

```bash
python3 -m unittest discover -s tests -v   # 11 个单元/套接字测试
python3 scripts/selftest.py                # 报告写 reports/selftest-result.json
bash scripts/run_selftest.sh              # 上面两者 + 若装了 Flask 再跑 HTTP 冒烟
python3 scripts/http_live_check.py         # 对已运行的服务器做真实 HTTP 两轮+闸门切换验证
```

### 页面操作（ECN 试跑对照流程）

1. 打开页面，左侧“样例负载”默认选中 **拥塞样例 · 回告畅通**（300 pps × 1000B ≈ 2.47 Mbps，出口 1 Mbps ≈ 121 pps 服务能力，队列 100、标记线 20，时长 12s）。
2. 点 **开始试跑**：观察指标卡、曲线、拓扑节点与秒级变化；结束后出现绿色结论横幅。
   预期：标记数 ≈ 数百、接收端 CE ≈ 标记数、回告次数 ≈ 实收包数、发端速率从 300 pps 阶梯下降到 ~15–25 pps。
3. 勾选 **本轮屏蔽回告**（或选样例 **同负载 · 屏蔽回告**），点 **同负载重跑**。
   预期：回告次数 = 0、“被屏蔽回告”≈ 实收包数、降速 0 次、实际速率维持 ~300 pps、队列持续满载、丢包上千；但接收端仍读到数百个 CE（证明标记到达与回告闭环是两回事）。
4. 运行中也可用 **屏蔽回告 / 恢复回告** 按钮实时切断/恢复回告路径，观察回告计数冻结与恢复。
5. 其它样例：**拥塞 · 关闭 ECN**（只丢不标，CE=0）、**轻载**（不触标记线，无标记无丢包）。
6. 历史表可 **载入参数** 后微调重跑；每轮完整时间线与结论保存在 `data/runs/<run_id>.json`。

参数均可调：发端速率 pps、包大小（UDP 载荷字节）、时长、出口带宽 Mbps、队列容量、标记线、降速乘子、控制周期、恢复乘子、ECN 开关、回告屏蔽。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 试跑页 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/profiles` | 样例负载与默认参数 |
| GET | `/api/params/defaults` | 默认参数 |
| POST | `/api/runs` | 启动一轮，body `{"params": {...}}`；参数非法 400，已有运行 409 |
| POST | `/api/runs/stop` | 提前停止（排空队列后收尾） |
| POST | `/api/runs/gate` | 运行中切换回告闸门 `{"blocked": true/false}` |
| GET | `/api/runs/current` | 当前轮状态：计数、队列、最新采样、时间线、最终结果、结论 |
| GET | `/api/runs/history` | 历史摘要（进程内保留最近 30 条） |
| GET | `/api/runs/<run_id>` | 单轮详情 |

轮询建议 0.5–1s；页面本身每 0.6s 轮询。

## 代码结构

```
app/
  ecn.py        # IP_TOS/IP_RECVTOS、ECN 常量、recvmsg/sendmsg TOS 助手
  protocol.py   # 数据报文 b'ECN1' 与回告 b'FBK1' 二进制编解码
  queue.py      # EgressQueue：标记线打标 + 满队尾丢 + 计数（纯逻辑，可单测）
  config.py     # 参数约束/默认值、samples/profiles.json 加载
  runner.py     # TestRunner + 6 个工作线程（发端/回告监听/出口入口/出口转发/接收/采样）
  server.py     # Flask 路由与启动入口
  templates/index.html, static/app.js, static/styles.css
samples/profiles.json   # 4 个样例负载（拥塞/屏蔽对照/关ECN/轻载）
tests/                  # 队列策略单测、协议与真实 ECN 套接字往返测试
scripts/selftest.py     # ECN 四场景无头自测（33 断言，输出 JSON 报告）
scripts/keepalive_selftest.py # 保活三场景无头自测（固定/推迟/到期重建，33 断言）
scripts/http_smoke.py   # Flask test_client 冒烟（ECN + 保活演练 API）
scripts/http_live_check.py # 对运行中服务的真实 HTTP ECN 对照+闸门验证
scripts/keepalive_live_check.py # 对运行中服务的真实 HTTP 保活/到期/重建/新旧端口验证
scripts/run_selftest.sh # 一键：单测 + ECN 自测 + 保活自测 + HTTP 冒烟
app/keepalive.py        # 映射空闲超时/续期/重建与保活排程（纯逻辑，可假时钟单测）
app/ka_protocol.py      # 保活演练上行/探测报文编解码
app/drill.py            # DrillRunner：终端/出口映射/探测的真实 UDP 线程编排
samples/keepalive-drills.json # 3 个保活演练样例
reports/                # 本次交付的实测报告与控制台记录
```

## 说明与边界

- 出口队列是**用户态可控队列模型**（语义与 Linux `tc red ... ecn` 的标记线 + 尾丢一致，但计数与策略在本进程内，便于网页核对与对照实验）；报文与 ECN 位本身是内核真实 UDP/IP 行为。
- 所有组件在同一容器/主机的 loopback 上；不经过物理网卡与真实中间设备。
- 无用户认证，面向可信内网/实验环境；Flask 内置服务器用于演示与自测。
