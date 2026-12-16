"""把相邻快照的变化算成结构化数据，供 Web 页面使用。"""
from __future__ import annotations

import hashlib
from collections import Counter


def _take(lines, counter):
    """按原顺序取出 counter 里计过数的行，重复行按出现次数取。"""
    out = []
    seen = Counter()
    for line in lines:
        if seen[line] < counter.get(line, 0):
            out.append(line)
            seen[line] += 1
    return out


def diff_lines(old_text: str, new_text: str) -> dict:
    """按集合比，不管顺序。返回 {"added": [...], "removed": [...]}。"""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    old_c = Counter(old_lines)
    new_c = Counter(new_lines)
    return {
        "added": _take(new_lines, new_c - old_c),
        "removed": _take(old_lines, old_c - new_c),
    }


def content_hash(text: str) -> str:
    """与旧 ETL 一致的短哈希（sha256 前 16 位）。"""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def timeline(snapshots) -> list[dict]:
    """snapshots 按 captured_at 升序。返回每条快照相对上一条的变化。"""
    out = []
    prev = None
    for i, snap in enumerate(snapshots, 1):
        content = snap.content or ""
        item = {
            "index": i,
            "captured_at": snap.captured_at,
            "line_count": len(content.splitlines()),
            "char_count": len(content),
            "first": prev is None,
            "added": [],
            "removed": [],
        }
        if prev is not None:
            d = diff_lines(prev, content)
            item["added"] = d["added"]
            item["removed"] = d["removed"]
        out.append(item)
        prev = content
    return out


def summarize(snapshots) -> dict | None:
    """首页用：只要最近一次变化的数量。"""
    if not snapshots:
        return None
    last = snapshots[-1]
    if len(snapshots) == 1:
        return {
            "total": 1,
            "last_at": last.captured_at,
            "added": 0,
            "removed": 0,
            "first": True,
        }
    d = diff_lines(snapshots[-2].content or "", last.content or "")
    return {
        "total": len(snapshots),
        "last_at": last.captured_at,
        "added": len(d["added"]),
        "removed": len(d["removed"]),
        "first": False,
    }
