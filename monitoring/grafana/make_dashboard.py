"""Generate the provisioned Grafana dashboard JSON (written into the repo)."""
import json
import sys

DS = {"type": "prometheus", "uid": "prometheus"}
panels = []
pid = 0


def panel(title, targets, x, y, w=12, h=8, unit="short", kind="timeseries",
          description="", thresholds=None, stack=False, maxv=None):
    global pid
    pid += 1
    defaults = {"unit": unit}
    if maxv is not None:
        defaults["max"] = maxv
    custom = {}
    if kind == "timeseries":
        custom = {"lineWidth": 2, "fillOpacity": 10, "showPoints": "never"}
        if stack:
            custom["stacking"] = {"mode": "normal", "group": "A"}
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": thresholds}
        if kind == "timeseries":
            custom["thresholdsStyle"] = {"mode": "line+area"}
            custom["axisSoftMax"] = max(s["value"] or 0 for s in thresholds) * 1.2
    if custom:
        defaults["custom"] = custom
    panels.append({
        "id": pid,
        "type": kind,
        "title": title,
        "description": description,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}} if kind == "timeseries"
        else {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value"},
        "targets": [
            {"refId": chr(65 + i), "datasource": DS, "expr": expr, "legendFormat": legend}
            for i, (expr, legend) in enumerate(targets)
        ],
    })


def q(quantile, selector):
    return (f"histogram_quantile({quantile}, sum by (le) "
            f"(rate(http_request_duration_seconds_bucket{{{selector}}}[1m])))")


# ---- row 1: four golden signals at a glance ----
panel("每秒请求量（RPS）", [('sum(rate(http_requests_total[1m]))', "全部")], 0, 0, w=6, h=4,
      unit="reqps", kind="stat", description="流量：三个实例合计",
      thresholds=[{"color": "blue", "value": None}])
panel("5xx 占比", [('(sum(rate(http_requests_total{status=~"5.."}[1m])) or vector(0)) / clamp_min(sum(rate(http_requests_total[1m])), 1e-9)', "5xx")],
      6, 0, w=6, h=4, unit="percentunit", kind="stat", description="错误",
      thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 0.05}])
panel("跳转 P99", [(q(0.99, 'route="/{short_code}"'), "P99")], 12, 0, w=6, h=4, unit="s", kind="stat",
      description="延迟", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 0.1}])
panel("缓存命中率（含空值标记）",
      [('sum(rate(cache_lookups_total{result=~"hit|not_found_marker|gone_marker"}[1m])) / clamp_min(sum(rate(cache_lookups_total[1m])), 1e-9)', "命中率")],
      18, 0, w=6, h=4, unit="percentunit", kind="stat", maxv=1,
      description="由缓存直接回答的跳转请求占比：命中长链接，或命中“不存在/已过期”标记")

# ---- row 2: traffic & errors ----
panel("请求量（按接口）", [('sum by (route) (rate(http_requests_total[1m]))', "{{route}}")], 0, 4, unit="reqps")
panel("请求量（按状态码）", [('sum by (status) (rate(http_requests_total[1m]))', "{{status}}")], 12, 4, unit="reqps")

# ---- row 3: latency ----
panel("跳转延迟分位数", [
    (q(0.5, 'route="/{short_code}"'), "P50"),
    (q(0.95, 'route="/{short_code}"'), "P95"),
    (q(0.99, 'route="/{short_code}"'), "P99"),
], 0, 12, unit="s", description="直方图的桶先跨实例合并（sum by le），再算分位数")
panel("创建延迟分位数", [
    (q(0.5, 'route="/links",method="POST"'), "P50"),
    (q(0.95, 'route="/links",method="POST"'), "P95"),
    (q(0.99, 'route="/links",method="POST"'), "P99"),
], 12, 12, unit="s")

# ---- row 4: cache & redis ----
panel("缓存查询结果", [('sum by (result) (rate(cache_lookups_total[1m]))', "{{result}}")], 0, 20, unit="ops",
      description="hit / miss / not_found_marker / gone_marker / error（Redis 出错时降级查库）")
panel("Redis 命令 P99（红线 = 50ms 命令超时）",
      [('histogram_quantile(0.99, sum by (le, command) (rate(redis_command_duration_seconds_bucket[1m])))', "{{command}}")],
      12, 20, unit="s", description="用来校准 50ms 超时：P99 应远低于红线；超时失败的调用也计入",
      thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 0.05}])

# ---- row 5: degradation ----
panel("Redis 错误（按类型）", [('sum by (kind) (rate(redis_errors_total[1m]))', "{{kind}}")], 0, 28, unit="ops",
      description="timeout = 等不到；connection = 连不上；response = 命令本身出错")
panel("限流决策", [('sum by (result) (rate(rate_limit_decisions_total[1m]))', "{{result}}")], 12, 28, unit="ops",
      description="allowed / rejected / fail_open（Redis 不可用时放行）")

# ---- row 6: scrape health ----
panel("Redis 熔断器状态（0 关闭 / 1 打开 / 2 半开）", [('redis_circuit_state', "{{instance}}")], 12, 36, w=12, h=5,
      kind="stat", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
      description="打开时所有请求绕过缓存直接查数据库；5 秒后进入半开，放 1 个请求试探 Redis")
panel("实例存活（up）", [('up{job="api"}', "{{instance}}")], 0, 36, w=12, h=5, kind="stat",
      thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 1}],
      description="Prometheus 能否抓到每个实例的 /metrics")

dashboard = {
    "uid": "url-shortener",
    "title": "短链接服务",
    "tags": ["url-shortener"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 1,
    "refresh": "5s",
    "time": {"from": "now-15m", "to": "now"},
    "panels": panels,
}

with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as f:
    json.dump(dashboard, f, ensure_ascii=False, indent=2)
    f.write("\n")
print(f"{len(panels)} panels")
