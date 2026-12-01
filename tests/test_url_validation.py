"""
测试长链接校验（N2）：只接受带域名的 http / https 地址，最长 2048 个字符
"""

import pytest

from app.main import MAX_LONG_URL_LENGTH

BASE = "https://example.com/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "long_url",
    [
        "javascript:alert(1)",          # 危险协议：前端渲染成链接会导致 XSS
        "data:text/html,<h1>hi</h1>",   # 危险协议
        "file:///etc/passwd",           # 危险协议
        "ftp://example.com/file",       # 不在白名单里
        "",                             # 空字符串：会形成重定向循环
        "abc",                          # 相对地址：会跳回我们自己的域名
        "/some/path",                   # 相对地址
        "https://",                     # 没有域名
        "http:///path-only",            # 没有域名
        "https://[::1",                 # 格式错误，解析时报错
        BASE + "a" * (MAX_LONG_URL_LENGTH - len(BASE) + 1),  # 超长 1 个字符
    ],
)
async def test_invalid_long_url_is_rejected_with_422(client, long_url):
    response = await client.post("/links", json={"long_url": long_url})
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "long_url",
    [
        "https://www.anthropic.com",
        "http://example.com/a?b=1#c",
        "HTTPS://EXAMPLE.COM/Upper",
        BASE + "a" * (MAX_LONG_URL_LENGTH - len(BASE)),  # 刚好 2048 个字符
    ],
)
async def test_valid_long_url_is_accepted_and_stored_unchanged(client, long_url):
    response = await client.post("/links", json={"long_url": long_url})
    assert response.status_code == 200
    # 按原样存储：不加结尾斜杠，不改大小写
    assert response.json()["long_url"] == long_url

    short_code = response.json()["short_code"]
    redirect = await client.get(f"/{short_code}", follow_redirects=False)
    assert redirect.headers["location"] == long_url
