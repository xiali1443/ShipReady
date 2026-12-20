"""Render a functional regression comparison snapshot as Markdown."""
from __future__ import annotations

import html
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from .comparison import _project_proof

_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REVISION = re.compile(r"[0-9a-f]{64}\Z")
_MD = re.compile(r"([\\`*_{}\[\]()#+~|!])")
_MAX_CASES = 128
_LABELS = {
    "REGRESSION": "回归",
    "FIXED": "已验证修复",
    "STILL_FAILING": "仍然失败",
    "UNCHANGED_PASS": "持续通过",
    "INCOMPARABLE": "不可比 / 未判定",
}
_CASE_STATES = {
    "REGRESSION": ("PASS", "FAIL"),
    "FIXED": ("FAIL", "PASS"),
    "STILL_FAILING": ("FAIL", "FAIL"),
    "UNCHANGED_PASS": ("PASS", "PASS"),
}
_COMPARABLE = {"COMPARED", "PARTIAL"}


def _visible(value: Any, max_chars: int = 640) -> str:
    if value is None:
        return ""
    raw = str(value)[:max_chars]
    raw = "".join(
        " " if char.isspace() else char
        for char in raw
        if char.isspace() or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )
    return " ".join(raw.split())


def _escape(value: Any, max_chars: int = 640) -> str:
    # A comparison reason/title is display data, never executable Markdown.
    return _MD.sub(r"\\\1", html.escape(_visible(value, max_chars), quote=False))


def _tag(value: Any) -> str:
    return _visible(value, 60).upper().replace("-", "_").replace(" ", "_")


def _segment(value: Any) -> bool:
    return isinstance(value, str) and _SEGMENT.fullmatch(value) is not None


def _files(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(name for name in value[:16] if _segment(name)))


def _evidence_links(run_id: Any, names: list[str]) -> str:
    if not _segment(run_id) or not names:
        return "无有效证据链接"
    base = f"/api/runs/{quote(run_id, safe='')}/artifacts"
    return ", ".join(
        f"[{_escape(name)}]({base}/{quote(name, safe='')})" for name in names
    )


def _category(
    case: Mapping[str, Any], baseline_files: list[str], current_files: list[str], status: str,
    *, cross_revision: bool = False,
) -> tuple[str, str]:
    category = _tag(case.get("category"))
    baseline_status, current_status = _tag(case.get("baseline_status")), _tag(case.get("current_status"))
    reason = _escape(case.get("reason")) or "比较结果未提供说明。"

    if category not in _LABELS:
        return "INCOMPARABLE", "比较结果的分类未知，不能判定修复或回归。"

    # Defense in depth at the display layer. The JSON comparator checks
    # evidence integrity; the renderer additionally refuses malformed claims.
    if category in _CASE_STATES:
        baseline_req, current_req = case.get("baseline_requirement_id"), case.get("current_requirement_id")
        reason_code = _tag(case.get("reason_code"))
        if status not in _COMPARABLE or reason_code != "SAME_CRITERION":
            return "INCOMPARABLE", "运行不可比或验收规则未确认一致。"
        if not _segment(baseline_req) or not _segment(current_req) or baseline_req != current_req:
            return "INCOMPARABLE", "基线或当前的需求编号缺失或不一致。"
        if not all(any(name.lower().endswith(".png") for name in side) for side in (baseline_files, current_files)):
            return "INCOMPARABLE", "基线或当前结果缺少可链接截图证据；不能判定修复或回归。"
        case_id = case.get("id")
        if cross_revision and (
            not _segment(case_id) or not all(_project_proof(case_id, side) for side in (baseline_files, current_files))
        ):
            return "INCOMPARABLE", "跨版本对比缺少完整的已登记验收证据。"
        if (baseline_status, current_status) != _CASE_STATES[category]:
            return "INCOMPARABLE", "判定与两次实测状态不一致；不能判定修复或回归。"
    return category, reason


def comparison_markdown(result: Mapping[str, Any]) -> str:
    """Generate run comparison notes without touching stored runs or artifacts."""
    baseline_id, current_id = result.get("baseline_id"), result.get("current_id")
    status = _tag(result.get("status")) or "UNKNOWN"
    raw_cases = result.get("cases")
    cases = [item for item in raw_cases[:_MAX_CASES] if isinstance(item, Mapping)] if isinstance(raw_cases, list) else []
    out = [
        "# ShipReady · 验收回归对比",
        "",
        f"- 基线运行：{_escape(baseline_id, 128) or '未知'}",
        f"- 当前运行：{_escape(current_id, 128) or '未知'}",
        f"- 比较状态：{_escape(status, 60)}",
        "",
        "按同一用例的运行证据比较基线和当前结果。缺失证据、缺失用例、验收规则变化"
        "均不计入修复。此报告不代表已确认根因。",
        "",
    ]
    meta = result.get("metadata")
    cross_revision = False
    if isinstance(meta, Mapping):
        if "baseline_project_revision" in meta or "current_project_revision" in meta:
            revisions = [meta.get(key) for key in ("baseline_project_revision", "current_project_revision")]
            old_rev, new_rev = (
                f"`{value}`" if isinstance(value, str) and _REVISION.fullmatch(value) else "未核实"
                for value in revisions
            )
            out.extend([f"项目版本：{old_rev} → {new_rev}。", ""])
            cross_revision = meta.get("cross_project_revisions") is True
        old = _escape(meta.get("baseline_model_mode"), 30) or "未知"
        new = _escape(meta.get("current_model_mode"), 30) or "未知"
        out.extend([f"模型模式：{old} → {new}。比较仅覆盖功能结论，不评价模型性能。", ""])
        if meta.get("mixed_model_modes") is True:
            out.extend(["两次运行的模型模式不同；未用此比较推断模型性能变化。", ""])
    rows = []
    counts: Counter[str] = Counter()
    for case in cases:
        baseline_files = _files(case.get("baseline_evidence")) if _segment(baseline_id) else []
        current_files = _files(case.get("current_evidence")) if _segment(current_id) else []
        category, reason = _category(case, baseline_files, current_files, status, cross_revision=cross_revision)
        counts[category] += 1
        rows.append((
            case, category, reason,
            _evidence_links(baseline_id, baseline_files),
            _evidence_links(current_id, current_files),
        ))
    if not rows:
        out.extend(["该比较快照没有逐项结果；不能推断通过或修复。", ""])
        return "\n".join(out)
    if isinstance(raw_cases, list) and len(raw_cases) > _MAX_CASES:
        out.extend([f"报告最多展示 {_MAX_CASES} 条用例；摘要仅统计以下展示项。", ""])
    out.extend(["## 摘要", "", "| 分类 | 数量 |", "| :--- | ---: |"])
    for category, label in _LABELS.items():
        out.append(f"| {label} ({category}) | {counts[category]} |")
    out.extend([
        "", "## 逐项对比", "",
        "| 用例 | 分类 | 基线 | 当前 | 需求编号（基线 → 当前） | 判断依据 | 基线证据 | 当前证据 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ])
    priority = {category: order for order, category in enumerate(_LABELS)}
    for case, category, reason, baseline_links, current_links in sorted(rows, key=lambda row: priority[row[1]]):
        title = _escape(case.get("title") or case.get("id"), 240) or "未命名用例"
        case_id = _escape(case.get("id"), 100)
        item = f"{title} ({case_id})" if case_id and title != case_id else title
        old = _escape(case.get("baseline_status"), 40) or "无记录"
        new = _escape(case.get("current_status"), 40) or "无记录"
        old_req = _escape(case.get("baseline_requirement_id"), 80) or "无记录"
        new_req = _escape(case.get("current_requirement_id"), 80) or "无记录"
        out.append(f"| {item} | {_LABELS[category]} | {old} | {new} | {old_req} → {new_req} | {reason} | {baseline_links} | {current_links} |")
    out.extend(["", "证据链接指向同一个本地 ShipReady 服务；离线阅读时应同时保留两次运行的证据文件。", ""])
    return "\n".join(out)
