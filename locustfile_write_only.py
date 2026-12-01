"""
专门压测创建接口（写路径）的 Locust 脚本：只发 POST /links，不掺杂跳转请求。

每次请求都用一个不同的长链接，避免任何形式的去重或缓存让结果偏乐观。
注意：创建接口默认有按 IP 的限流（容量 5、每秒补 1），而 Locust 只有一个 IP，
压测前要先用环境变量把限流调大，否则测出来的是限流器的速度：
    $env:RATE_LIMIT_CAPACITY = "100000"; $env:RATE_LIMIT_REFILL_RATE = "100000"; docker compose up -d
"""

import uuid

from locust import HttpUser, between, task


class WriteOnlyUser(HttpUser):
    wait_time = between(0.01, 0.1)  # 和只读压测保持一致，方便对比

    @task
    def create_short_link(self):
        with self.client.post(
            "/links",
            json={"long_url": f"https://example.com/load/{uuid.uuid4().hex}"},
            name="/links [POST]",
            catch_response=True,
        ) as response:
            # 只有真正创建成功才算成功；429 说明限流没放开，要算作失败，避免数据被污染
            if response.status_code == 201:
                response.success()
            else:
                response.failure(f"status {response.status_code}")
