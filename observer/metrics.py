"""轻量 Prometheus 指标：无第三方依赖，按 Prometheus 文本格式 0.0.4 暴露。"""
from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Iterable

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

_LOCK = threading.Lock()
_http_counter: dict[tuple[str, str, int], int] = defaultdict(int)
_http_latency: dict[tuple[str, str], list[float]] = {}
_check_counter: dict[str, int] = defaultdict(int)
_check_latency: dict[str, list[float]] = {}
_notify_counter: dict[str, int] = defaultdict(int)

GAUGES = {
    "observer_notifications_pending": "待发送通知数",
    "observer_notifications_dead": "超过最大重试次数进入死信的通知数",
    "observer_sites_due": "当前到期（含从未检查）的站点数",
}


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(mapping: dict[str, str]) -> str:
    if not mapping:
        return ""
    inner = ",".join(f'{k}="{_escape(str(v))}"' for k, v in mapping.items())
    return "{" + inner + "}"


def _new_hist() -> list[float]:
    # 最后一个元素是 +Inf 计数，其余是各桶累计计数；sum 单独存在 total_sums
    return [0.0] * (len(BUCKETS) + 2)


def _observe_hist(hist: list[float], value: float) -> None:
    for i, bound in enumerate(BUCKETS):
        if value <= bound:
            hist[i] += 1
            break
    else:
        hist[len(BUCKETS)] += 1
    hist[-1] += value  # 总和


def _render_hist(name: str, hist: list[float], labels: dict[str, str], lines: list[str]) -> None:
    cumulative = 0.0
    for i, bound in enumerate(BUCKETS):
        cumulative += hist[i]
        lb = dict(labels)
        lb["le"] = str(bound)
        lines.append(f"{name}_bucket{_labels(lb)} {cumulative:g}")
    cumulative += hist[len(BUCKETS)]
    lb = dict(labels)
    lb["le"] = "+Inf"
    lines.append(f"{name}_bucket{_labels(lb)} {cumulative:g}")
    lines.append(f"{name}_sum{_labels(labels)} {hist[-1]:g}")
    lines.append(f"{name}_count{_labels(labels)} {cumulative:g}")


def observe_http(method: str, route: str, status: int, duration: float) -> None:
    key = (method, route, int(status))
    hist_key = (method, route)
    with _LOCK:
        _http_counter[key] += 1
        hist = _http_latency.get(hist_key)
        if hist is None:
            hist = _new_hist()
            _http_latency[hist_key] = hist
        _observe_hist(hist, duration)


def observe_check(result: str, duration: float) -> None:
    with _LOCK:
        _check_counter[result] += 1
        hist = _check_latency.get(result)
        if hist is None:
            hist = _new_hist()
            _check_latency[result] = hist
        _observe_hist(hist, duration)


def observe_notification(result: str, count: int = 1) -> None:
    if count <= 0:
        return
    with _LOCK:
        _notify_counter[result] += count


def render(extra_gauges: dict[str, int | float] | None = None) -> str:
    lines: list[str] = []

    lines.append("# HELP observer_http_requests_total HTTP 请求总数")
    lines.append("# TYPE observer_http_requests_total counter")
    with _LOCK:
        http_items = sorted(_http_counter.items())
        latency_items = sorted(_http_latency.items())
        check_items = sorted(_check_counter.items())
        check_lat_items = sorted(_check_latency.items())
        notify_items = sorted(_notify_counter.items())
    for (method, route, status), count in http_items:
        labels = _labels({"method": method, "route": route, "status": str(status)})
        lines.append(f"observer_http_requests_total{labels} {count}")

    lines.append("# HELP observer_http_request_duration_seconds HTTP 请求耗时")
    lines.append("# TYPE observer_http_request_duration_seconds histogram")
    for (method, route), hist in latency_items:
        _render_hist(
            "observer_http_request_duration_seconds",
            hist,
            {"method": method, "route": route},
            lines,
        )

    lines.append("# HELP observer_checks_total 站点检查次数")
    lines.append("# TYPE observer_checks_total counter")
    for result, count in check_items:
        lines.append(f"observer_checks_total{_labels({'result': result})} {count}")

    lines.append("# HELP observer_check_duration_seconds 站点检查耗时")
    lines.append("# TYPE observer_check_duration_seconds histogram")
    for result, hist in check_lat_items:
        _render_hist(
            "observer_check_duration_seconds", hist, {"result": result}, lines
        )

    lines.append("# HELP observer_notifications_total 通知处理条数（按结果）")
    lines.append("# TYPE observer_notifications_total counter")
    for result, count in notify_items:
        lines.append(f"observer_notifications_total{_labels({'result': result})} {count}")

    gauges = dict(extra_gauges or {})
    for name, help_text in GAUGES.items():
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        lines.append(f"{name} {gauges.get(name, 0)}")

    return "\n".join(lines) + "\n"


def reset() -> None:
    """测试用：清空内存指标。"""
    with _LOCK:
        _http_counter.clear()
        _http_latency.clear()
        _check_counter.clear()
        _check_latency.clear()
        _notify_counter.clear()


def _iter_items(mapping: dict) -> Iterable:  # pragma: no cover - 兼容辅助
    return mapping.items()
