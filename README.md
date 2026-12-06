# Distributed URL Shortener

[![CI](https://github.com/Oneletterobsidian/distributed-url-shortener/actions/workflows/ci.yml/badge.svg)](https://github.com/Oneletterobsidian/distributed-url-shortener/actions/workflows/ci.yml)

分布式短链接服务 —— 系统设计面试经典题的实物实现：多实例部署、Redis 缓存与限流、HyperLogLog 去重统计、Prometheus + Grafana 监控，以及针对 Redis、PostgreSQL、后端实例的故障演练和修复。文中的性能和故障数据都来自本地 Docker 环境的实测，并注明了测试条件。

---

## 架构

```mermaid
flowchart TD
    Client[客户端] -->|请求| Nginx[Nginx 负载均衡<br/>轮询 + 被动健康检查]
    Nginx --> API1[FastAPI 实例 1]
    Nginx --> API2[FastAPI 实例 2]
    Nginx --> API3[FastAPI 实例 3]

    API1 --> Redis[(Redis<br/>缓存 / 限流 / HyperLogLog)]
    API2 --> Redis
    API3 --> Redis

    API1 --> PG[(Postgres<br/>持久化存储)]
    API2 --> PG
    API3 --> PG

    Prom[Prometheus] -.每 5 秒拉取 /metrics.-> API1
    Prom -.-> API2
    Prom -.-> API3
    Grafana[Grafana] -.查询.-> Prom
```

三个独立的 FastAPI 容器模拟"多台机器"，通过 Nginx 做负载均衡，共享同一个 Redis 和 Postgres。Prometheus 直接从每个实例拉取指标（不经过 Nginx，否则轮询会把三个实例的数据混在一起），Nginx 对外屏蔽 `/metrics`。

---

## 核心特性

| 模块 | 实现方式 | 解决的问题 |
|---|---|---|
| 短码生成 | 雪花算法 + Base62 编码 | 多实例并发生成短码，无需协调，保证全局唯一 |
| 缓存层 | Redis，Cache-Aside；TTL 24 小时 + 0–10% 随机抖动，且不超过链接剩余有效期 | 减少数据库读压力；抖动避免缓存集中过期 |
| 防缓存穿透 | 短码格式校验 + 不存在 / 已过期标记（60 秒） | 格式不对的短码不访问 Redis 和数据库；同一个不存在的短码 60 秒内不再查库 |
| 故障降级 | Redis 超时（命令 50ms / 建连 100ms），只捕获 Redis 异常 | Redis 不可用时跳转降级查数据库、创建照常可用 |
| **熔断器** | 每个实例独立：10 秒内连接错误或超时达到 50%（至少 20 次调用）就熔断 5 秒，再放 1 个请求试探 | Redis 挂掉后不再每个请求都去尝试，见下文故障演练 |
| 数据库超时 | 单条 SQL 2 秒、等连接池 3 秒、建连 3 秒；`pool_pre_ping` | 数据库变慢或不可达时快速失败，不长时间占着连接 |
| 限流 | 令牌桶，Redis Lua 脚本保证原子性，时间取自 Redis 时钟 | 按 IP 限制创建频率（默认容量 5、每秒补 1）；Redis 不可用时放行（Fail-Open） |
| 点击统计 | Redis HyperLogLog，按天分 key | 近 30 天独立访客数；每个 key 最多约 14KB（实测，约 1 万访客以上达到） |
| 链接有效期 | 创建时可选 `expires_in_seconds`（1 秒到 10 年） | 过期后跳转返回 410 |
| 输入校验 | 长链接只接受带域名的 http / https，最长 2048 字符 | 挡住 `javascript:` 等危险协议、相对地址和超长输入（返回 422） |
| 负载均衡 | Nginx：建连超时 1 秒、读超时 5 秒、最多重试 2 台、10 秒内失败 3 次才摘除实例 | 后端实例宕机或卡住时快速切换，不拖垮整站 |
| 监控与告警 | Prometheus + Grafana，7 条告警规则 | 见下文 |
| 一致性哈希 | 虚拟节点 + 环形哈希 | **独立模块与迁移比例模拟实验，未接入请求链路**（见下文） |

> 点击明细表 `click_events`（`ClickEvent` 模型）是**预留的，目前没有接入**：表会被建出来，但没有代码写入它。每次跳转都同步写明细会让数据库成为瓶颈，真要做明细分析，应改为跳转只发消息、后台批量写入分析库。

---

## 接口

```bash
# 创建短链接（可选 expires_in_seconds：从现在起多少秒后失效）
curl -i -X POST http://localhost:8000/links \
  -H "Content-Type: application/json" \
  -d '{"long_url": "https://www.anthropic.com", "expires_in_seconds": 3600}'
# → HTTP/1.1 201 Created
#   location: /links/8XNjJThPYA
#   {"short_code":"8XNjJThPYA","long_url":"https://www.anthropic.com","expires_at":"<创建时间 + 3600 秒>"}

# 访问短链接：307 跳转；不存在 404；已过期 410
curl -i http://localhost:8000/8XNjJThPYA

# 短链接详情（创建接口的 Location 指向这里；直接查数据库）
curl http://localhost:8000/links/8XNjJThPYA
# → {"short_code":"8XNjJThPYA","short_url":"http://localhost:8000/8XNjJThPYA",
#    "long_url":"https://www.anthropic.com","created_at":"...","expires_at":"...","is_expired":false}

# 近 30 天独立访客数（HyperLogLog 估算，误差约 0.81%）
curl http://localhost:8000/links/8XNjJThPYA/stats
# → {"short_code":"8XNjJThPYA","unique_visitors_30d":1,"window_days":30}
```

演示动图（录制于接口调整之前，返回格式以上面的示例为准）：

![Demo](docs/demo.gif)

---

## 监控与告警

- **指标**（`app/metrics.py`）：请求量和延迟直方图（`route` 标签用路由模板，如 `/{short_code}`，避免每个短码一条时间序列）、缓存查询结果（命中 / 未命中 / 空值标记 / 出错）、每条 Redis 命令的耗时和错误类型（超时 / 连接 / 命令错误 / 熔断拒绝）、限流决策（放行 / 拒绝 / 故障放行）、熔断器状态。
- **面板**：Grafana 14 个面板，自动加载（`monitoring/grafana/`），包括四个黄金信号、延迟分位数、缓存命中率、带 50ms 参考线的 Redis 命令 P99、熔断器状态。
- **告警**（`monitoring/prometheus/alerts.yml`）：
  - 症状（page）：实例宕机、全局 5xx 占比 > 5%、**创建接口** 5xx 占比 > 5%、跳转 P99 > 100ms
  - 原因（warning）：Redis 调用失败比例 > 1%、限流器故障放行比例 > 5%、熔断器打开
- **埋点开销**（实测，200 并发、4 个 Locust 进程、api CPU 跑满）：不带埋点 2,962 RPS，带埋点 2,617 RPS，约 **−12%**；50 并发的正常负载下没有可见差别。
- **超时为什么是 50ms**：正常负载下 Redis 命令 P99 0.49ms、P99.9 0.95ms，约 5.3 万次调用中没有一次超过 50ms；只有写入压满、api CPU 跑满时 P99.9 升到 20–38ms，约 0.04% 的调用超时（Redis 自身 CPU 约 15%，延迟来自过载的应用）。告警因此按比例而不是次数判断。

打开方式：Grafana http://localhost:3000/d/url-shortener （匿名只读），Prometheus http://localhost:9090 （两者都只绑定本机）。

---

## 故障演练（实测）

在持续背景流量下（Locust 50 用户只读，约 850 RPS，加每秒约 1 次创建）注入故障，每 5 秒记录用户视角的请求结果和 Prometheus 指标。演练发现的问题已修复，修复后用同样的场景复测。

| 场景 | 修复前 | 修复后 |
|---|---|---|
| **Redis 停止**（容器停止，域名不再可解析） | 5.28% 请求失败，约 10 秒全面 502，最慢 60.1 秒 | 0.05% 失败，Nginx 错误 0，最慢 3.1 秒；熔断后跳转约 8–10ms |
| Redis 冻结（`docker pause`） | 0 失败，降级后每个请求约 105ms | 0 失败；熔断后约 5–10ms，平均耗时 34ms → 8ms |
| Redis 时好时坏（每秒暂停 200ms） | 0 失败但 P95 6ms → 55ms，**没有任何告警** | Redis 失败比例告警（1%）触发；熔断器正确地保持关闭 |
| 数据库锁表 | 缓存命中的跳转不受影响；创建 2 秒后 500，**没有告警** | 创建接口告警触发 |
| 数据库停止 | 缓存命中的跳转不受影响；创建约 3.3 秒后 500，**没有告警** | 创建 3.0 秒后 500（建连超时）；创建接口告警触发 |
| 后端实例停止 | 0 失败，最慢 38.6 秒 | 最慢 1.1 秒 |
| **后端实例冻结** | 周期性全站卡死（RPS 接近 0），最慢 60 秒 | 不再卡死（最低 465 RPS），最慢 5.2 秒 |

**“Redis 停止”为什么会变成全面 502**：每个请求都去连接已经不存在的 Redis，失败的域名解析每次约 3.3 秒，100ms 的连接超时只让请求不再等待，后台解析线程仍被占用；应用跑在 uvloop 上（`uvicorn[standard]` 默认启用），解析走 libuv 线程池，默认只有 4 个线程，而且被放弃的解析不会取消、会一直排队，新建数据库连接的解析排在后面，请求挂起 60 秒（asyncpg 默认建连超时）；Nginx 默认失败 1 次就摘除实例 10 秒，3 个实例全部被摘除。对照实验：冻结 Redis（域名仍可解析）时 0 失败；Redis 停止时在 api 容器里用 uvloop 探测：每秒放弃 300 次 `redis` 解析，期间每一次新建数据库连接都卡满 60 秒超时（用标准 asyncio 跑同样的探测，最慢只有约 2.3 秒，因为它会取消排队中的解析）。修复：熔断器、数据库建连超时 3 秒、Nginx 失败 3 次才摘除。

**已知局限**：Redis 停止复测中剩下的 0.05% 是熔断后全部流量查数据库时，少数新建连接超过了 3 秒建连超时，原因尚未查清；Nginx 自己返回的错误不在应用指标里；向冻结实例发出的 POST 会在 5 秒后返回 504（POST 不幂等，按设计不重试）。

---

## 压测结果（Locust）

环境：本地 Docker Desktop，笔记本接交流电源（电池供电时 CPU 降频，吞吐约减半）；3 个 api 实例各运行 1 个 uvicorn 进程；每档持续 1–2 分钟。

### 跳转（读路径）

先预创建一批短码，再反复访问，请求几乎全部命中缓存。

| 并发 | Locust 进程 | 热点短码 | RPS | P50 | P99 | 失败率 | 瓶颈 |
|---|---|---|---|---|---|---|---|
| 50 | 1 | 5 个 | 856 | 2ms | 6ms | 0% | — |
| 200 | 1 | 5 个 | 1,799 | 41ms | 88ms | 0% | **Locust 自身**（单进程 CPU 99%） |
| 200 | 4 | 约 100 个 | **3,015** | 7ms | **31ms** | 0% | **api 实例 CPU**（每个约 98–99%） |
| 200 | 4 | 约 100 个 | 2,617 | 16ms | 48ms | 0% | 同上，**加入监控埋点之后** |

单进程 Locust 在 200 并发时自己就跑满了一个核，测出的延迟大部分是压测工具内部的排队；换成 4 个进程后，同样 200 并发，RPS 更高、P99 反而更低。

### 创建（写路径）

压测时用环境变量临时调大限流（见下文），每次请求使用不同的长链接，只有返回 201 才算成功。Locust 4 个进程。下表为加入监控之前测得；加入之后 200 并发为 1,263 RPS。

| 并发 | RPS | P50 | P99 | 失败率 |
|---|---|---|---|---|
| 25 | 416 | 4ms | 7ms | 0% |
| 50 | 795 | 6ms | 29ms | 0% |
| 100 | 966 | 29ms | 210ms | 0% |
| 200 | 1,311 | 85ms | 270ms | 0% |
| 400 | 约 1,147 成功/秒 | 65ms | 540ms | 43.5% |

- **拐点在 50 到 100 并发之间**：RPS 只多了 21%，P99 却涨了 7 倍。
- **瓶颈是 api 实例的 CPU**：100 并发起每个 api 实例接近 100%，PostgreSQL 最高约 56%，Redis 最高约 22%。
- **400 并发时的失败**：Nginx 日志出现大量 `worker_connections are not enough`，当时默认的 512 个连接被耗尽（现已调到 4096，尚未在 400 并发下复测）。
- 对账时数据库记录比客户端统计的成功多出几百条：Locust 到时间立即停止，丢下了仍在途中、但服务器已经处理完的请求。对照实验中，改用 `--stop-timeout 10` 后差值为 0。

---

## 一致性哈希：模拟实验

`app/consistent_hash.py` 是一个**独立模块，目前没有接入请求链路**（当前只有一个 Redis 和一个 Postgres，没有分片）。用 10,000 个模拟短码，对比节点从 3 台扩容到 4 台时需要迁移的数据比例（两种方案都用 md5 计算哈希，结果每次运行都相同）：

| 分片方案 | 需要迁移的数据比例 | 理论值 |
|---|---|---|
| 普通哈希取模 | 74.71% | 75% |
| 一致性哈希（每个节点 150 个虚拟节点） | 26.79% | 25% |

```bash
python -m scripts.test_consistent_hash
```

---

## 技术栈

- **应用框架**：FastAPI（异步）、Uvicorn
- **数据库**：PostgreSQL + SQLAlchemy（async）
- **缓存/中间件**：Redis（缓存、限流、HyperLogLog）
- **部署**：Docker、Docker Compose、Nginx
- **监控**：Prometheus、Grafana、prometheus_client
- **测试**：pytest、fakeredis、内存 SQLite、GitHub Actions CI（102 个测试）
- **压测**：Locust

---

## 本地运行

```bash
git clone https://github.com/Oneletterobsidian/distributed-url-shortener.git
cd distributed-url-shortener
docker compose up -d --build
curl http://localhost:8000/health
```

## 运行测试

```bash
docker compose run --rm --no-deps api1 python -m pytest -v
```

## 运行压测

创建接口按 IP 限流，而 Locust 只有一个 IP，所以压测前要先临时调大限流，否则测到的是限流器的速度。以下是 PowerShell 写法：

```powershell
# 1. 临时调大限流并重启 api 实例
$env:RATE_LIMIT_CAPACITY = "100000"; $env:RATE_LIMIT_REFILL_RATE = "100000"; docker compose up -d

# 2a. 跳转（读路径）
docker compose exec locust locust -f locustfile_read_only.py --headless -u 200 -r 20 -t 2m --processes 4 --stop-timeout 10 --host http://nginx

# 2b. 创建（写路径）
docker compose exec locust locust -f locustfile_write_only.py --headless -u 100 -r 50 -t 1m --processes 4 --stop-timeout 10 --host http://nginx

# 3. 恢复默认限流
Remove-Item Env:RATE_LIMIT_CAPACITY, Env:RATE_LIMIT_REFILL_RATE; docker compose up -d
```

> 读路径脚本会在压测前预创建短码，也会受限流影响：不调大限流时，单进程只能创建 5 个；多进程时每个进程都要预创建，拿不到令牌的进程一个请求都发不出去。跳转表格中前两行是在默认限流下测的（5 个热点短码），后两行调大了限流。`--stop-timeout` 让 Locust 结束时等待正在进行的请求完成，否则这些请求会被漏算。
