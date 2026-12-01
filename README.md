# Distributed URL Shortener

[![CI](https://github.com/Oneletterobsidian/distributed-url-shortener/actions/workflows/ci.yml/badge.svg)](https://github.com/Oneletterobsidian/distributed-url-shortener/actions/workflows/ci.yml)

分布式短链接服务 —— 系统设计面试经典题的实物实现：多实例部署、Redis 缓存与限流、HyperLogLog 去重统计，以及 Redis 故障时的降级。文中的性能和故障数据都来自本地 Docker 环境的实测，并注明了测试条件。

---

## 架构

```mermaid
flowchart TD
    Client[客户端] -->|请求| Nginx[Nginx 负载均衡<br/>轮询分发]
    Nginx --> API1[FastAPI 实例 1]
    Nginx --> API2[FastAPI 实例 2]
    Nginx --> API3[FastAPI 实例 3]

    API1 --> Redis[(Redis<br/>缓存 / 限流 / HyperLogLog)]
    API2 --> Redis
    API3 --> Redis

    API1 --> PG[(Postgres<br/>持久化存储)]
    API2 --> PG
    API3 --> PG
```

三个独立的 FastAPI 容器模拟"多台机器"，通过 Nginx 做负载均衡，共享同一个 Redis 和 Postgres。

---

## 核心特性

| 模块 | 实现方式 | 解决的问题 |
|---|---|---|
| 短码生成 | 雪花算法 + Base62 编码 | 多实例并发生成短码，无需协调，保证全局唯一 |
| 缓存层 | Redis，Cache-Aside；TTL 24 小时 + 0–10% 随机抖动，且不超过链接剩余有效期 | 减少数据库读压力；抖动避免缓存集中过期 |
| 防缓存穿透 | 短码格式校验 + 不存在 / 已过期标记（60 秒） | 格式不对的短码不访问 Redis 和数据库；同一个不存在的短码 60 秒内不再查库 |
| 故障降级 | Redis 超时（50ms / 100ms），只捕获 Redis 异常 | Redis 不可用时跳转降级查数据库、创建照常可用，见下文实测 |
| 限流 | 令牌桶，Redis Lua 脚本保证原子性，时间取自 Redis 时钟 | 按 IP 限制创建频率（默认容量 5、每秒补 1）；Redis 不可用时放行（Fail-Open） |
| 点击统计 | Redis HyperLogLog，按天分 key | 近 30 天独立访客数；访客多时每个 key 固定约 14KB（实测） |
| 链接有效期 | 创建时可选 `expires_in_seconds`（1 秒到 10 年） | 过期后跳转返回 410 |
| 输入校验 | 长链接只接受带域名的 http / https，最长 2048 字符 | 挡住 `javascript:` 等危险协议、相对地址和超长输入（返回 422） |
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

## 压测结果（Locust）

环境：本地 Docker Desktop，3 个 api 实例各运行 1 个 uvicorn 进程；每档持续 1–2 分钟。

### 跳转（读路径）

先预创建一批短码，再反复访问，请求几乎全部命中缓存。

| 并发 | Locust 进程 | 热点短码 | RPS | P50 | P99 | 失败率 | 瓶颈 |
|---|---|---|---|---|---|---|---|
| 50 | 1 | 5 个 | 856 | 2ms | 6ms | 0% | — |
| 200 | 1 | 5 个 | 1,799 | 41ms | 88ms | 0% | **Locust 自身**（单进程 CPU 99%） |
| 200 | 4 | 约 100 个 | **3,015** | 7ms | **31ms** | 0% | **api 实例 CPU**（每个约 98–99%） |

单进程 Locust 在 200 并发时自己就跑满了一个核，测出的延迟大部分是压测工具内部的排队；换成 4 个进程后，同样 200 并发，RPS 更高、P99 反而更低。

### 创建（写路径）

压测时用环境变量临时调大限流（见下文），每次请求使用不同的长链接，只有返回 201 才算成功。Locust 4 个进程。

| 并发 | RPS | P50 | P99 | 失败率 |
|---|---|---|---|---|
| 25 | 416 | 4ms | 7ms | 0% |
| 50 | 795 | 6ms | 29ms | 0% |
| 100 | 966 | 29ms | 210ms | 0% |
| 200 | 1,311 | 85ms | 270ms | 0% |
| 400 | 约 1,148 成功/秒 | 65ms | 540ms | 43.5% |

- **拐点在 50 到 100 并发之间**：RPS 只多了 21%，P99 却涨了 7 倍。
- **瓶颈是 api 实例的 CPU**：100 并发起每个 api 实例接近 100%，PostgreSQL 最高约 56%，Redis 最高约 22%。
- **400 并发时的失败**：Nginx 日志记录了 1,148 次 `worker_connections are not enough`，默认的 512 个连接被耗尽。
- 压测期间 api 实例 CPU 跑满时，出现了 121 次 Redis 超时（Redis 自身 CPU 约 20%），其中 59 次限流器因此放行，说明 50ms 的超时在应用自身过载时会误判。

---

## 故障降级：Redis 宕机（实测）

`docker compose stop redis` 后，逐个请求测量：

| 请求 | 修复前 | 修复后 |
|---|---|---|
| 跳转（存在的短码） | 500，每次约 3.3 秒 | **307**，约 105–125ms |
| 不存在的短码 | 500，约 3.3 秒 | **404**，约 105ms |
| 创建 | 500，约 3.3 秒 | **201**（限流放行），约 105–120ms，无重复记录 |
| `/health` | 约 3.3 秒 | 约 0.1 秒，报告 `redis: error` |

- 修复前每个请求卡 3.3 秒，是因为容器停止后 `redis` 域名解析失败，而 Redis 客户端没有设置超时。
- Redis 恢复后服务自动恢复，不需要重启 api 实例。
- 降级后仍有约 100ms，是每个请求都要尝试一次 Redis 的代价；同一个请求在第一次失败后不再访问 Redis。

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
- **测试**：pytest、fakeredis、内存 SQLite、GitHub Actions CI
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
docker compose exec locust locust -f locustfile_read_only.py --headless -u 200 -r 20 -t 2m --processes 4 --host http://nginx

# 2b. 创建（写路径）
docker compose exec locust locust -f locustfile_write_only.py --headless -u 100 -r 50 -t 1m --processes 4 --host http://nginx

# 3. 恢复默认限流
Remove-Item Env:RATE_LIMIT_CAPACITY, Env:RATE_LIMIT_REFILL_RATE; docker compose up -d
```

> 读路径脚本会在压测前预创建短码，也会受限流影响：不调大限流时，单进程只能创建 5 个；多进程时每个进程都要预创建，拿不到令牌的进程一个请求都发不出去。上面表格中前两行是在默认限流下测的（5 个热点短码），第三行调大了限流。
