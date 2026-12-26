"""Rank source candidates and compute conservative reverse-call impact paths."""
from __future__ import annotations

from collections import defaultdict, deque
import difflib
import re
from typing import Any
from .source_index import SourceIndex, Symbol, source_ref, stable_id

MAX_CANDIDATES = 8
MAX_DEPTH = 12
MAX_VISITED = 500
MAX_FEATURES = 120


def _records(value) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _case_id(case: dict) -> str:
    return str(case.get("case_id") or case.get("id") or "")


def _target(target: Any) -> str | None:
    if isinstance(target, str):
        return target[:180] if target else None
    if isinstance(target, dict):
        for key in ("test_id", "testId", "target_id"):
            if isinstance(target.get(key), str) and target[key]:
                return target[key][:180]
        if isinstance(target.get("method"), str) and isinstance(target.get("path"), str):
            return "route:" + target["method"].upper() + ":" + target["path"]
    return None


def _targets_from_row(row: dict) -> set[str]:
    targets = set()
    for field in ("target", "test_id", "target_id", "selector"):
        target = _target(row.get(field))
        if target:
            targets.add(target)
    if isinstance(row.get("method"), str) and isinstance(row.get("path"), str):
        targets.add("route:" + row["method"].upper() + ":" + row["path"])
    op = row.get("operation")
    if isinstance(op, dict):
        t = _target(op)
        if t:
            targets.add(t)
    return targets


def case_targets(case: dict) -> set[str]:
    """Assertions identify the observed feature; action targets alone do not."""
    asserted = {target for row in _records(case.get("assertions")) for target in _targets_from_row(row)}
    if asserted:
        return asserted
    return {target for row in _records(case.get("steps")) for target in _targets_from_row(row)}


def observation_targets(obs: dict, case: dict | None = None) -> set[str]:
    explicit = _targets_from_row(obs)
    if explicit:
        return explicit
    if not case:
        return set()
    assertion_id = obs.get("assertion_id")
    for assertion in _records(case.get("assertions")):
        if assertion_id and assertion_id == (assertion.get("assertion_id") or assertion.get("id")):
            result = _targets_from_row(assertion)
            if result:
                return result
    step_id = obs.get("step_id")
    if step_id:
        for step in _records(case.get("steps")):
            if step_id == (step.get("step_id") or step.get("id")):
                result = _targets_from_row(step)
                if result:
                    return result
    return case_targets(case)


def _changed_lines(before: str, after: str) -> set[int] | None:
    a, b = before.splitlines(), after.splitlines()
    if max(len(a), len(b)) > 10000:
        return None
    changed = set()
    for action, _i1, _i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=True).get_opcodes():
        if action != "equal":
            changed.update(range(j1 + 1, j2 + 1) if j2 > j1 else [max(1, min(len(b), j1 + 1))])
    return changed


def actual_changes(index: SourceIndex, parent: SourceIndex | None, diff: dict | None) -> tuple[list[Symbol], list[str]]:
    """Find changed current-version symbols, not lines fabricated from a diff."""
    if parent is None or diff is None:
        return [], []
    unknown = []
    refs: dict[str, Symbol] = {}
    if diff.get("deleted"):
        unknown.append("有文件删除或重命名，当前版本不能引用已删除源码；建议扩大回归范围。")
    for path in sorted(set(diff.get("added", [])) | set(diff.get("changed", []))):
        current = [s for s in index.symbols.values() if s.path == path]
        old = [s for s in parent.symbols.values() if s.path == path]
        if not current:
            unknown.append("变更文件没有可索引符号（配置、资源或不支持的语法）：" + path)
            continue
        old_by_name: dict[str, list[Symbol]] = defaultdict(list)
        for ref in old:
            old_by_name[ref.symbol].append(ref)
        new_names = {ref.symbol for ref in current}
        removed = [ref for ref in old if ref.symbol not in new_names and ref.symbol != "<module>"]
        if removed:
            unknown.append("变更文件包含删除或重命名的符号：" + path)
        changed_lines = _changed_lines(parent.texts.get(path, ""), index.texts.get(path, ""))
        if changed_lines is None:
            unknown.append("逐行差异比较超出预算：" + path)
        changed = []
        for ref in current:
            if ref.symbol == "<module>" or ("callback@" in ref.symbol and any(owner.symbol == ref.parent for owner in current)):
                continue
            matching = old_by_name.get(ref.symbol, [])
            if len(matching) != 1 or matching[0].snippet_hash != ref.snippet_hash:
                changed.append(ref)
        for ref in changed:
            children = [x for x in changed if x.ref_id != ref.ref_id and
                        ref.start_line <= x.start_line <= x.end_line <= ref.end_line and
                        (ref.start_line, ref.end_line) != (x.start_line, x.end_line)]
            own = {(line) for line in (changed_lines or []) if ref.start_line <= line <= ref.end_line}
            if children and own and all(any(c.start_line <= line <= c.end_line for c in children) for line in own):
                continue  # A nested function actually changed; avoid treating entire parent as changed.
            refs[ref.ref_id] = ref
        if changed_lines is None or not changed or any(
            not any(s.start_line <= line <= s.end_line for s in changed) for line in (changed_lines or [])
        ):
            modules = [s for s in current if s.symbol == "<module>"]
            for ref in modules:
                old_modules = old_by_name.get(ref.symbol, [])
                if not any(prior.snippet_hash == ref.snippet_hash for prior in old_modules):
                    refs[ref.ref_id] = ref
            unknown.append("模块级变更可能影响索引调用关系之外的行为：" + path)
    return sorted(refs.values(), key=lambda r: (r.path, r.start_line, r.symbol)), list(dict.fromkeys(unknown))


def _graph(index: SourceIndex):
    outgoing, incoming = defaultdict(list), defaultdict(list)
    for edge in index.edges:
        outgoing[edge["from_ref_id"]].append(edge)
        incoming[edge["to_ref_id"]].append(edge)
    return outgoing, incoming


def _tokens(text: str) -> set[str]:
    return {t.casefold() for t in re.findall(r"[A-Za-z0-9]{3,}|[\u4e00-\u9fff]{2,}",
            re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)) if len(t) > 2}


def rank_candidates(index: SourceIndex, run: dict, cases: list[dict], changes: list[Symbol],
                    verified_evidence_ids: set[str]) -> list[dict]:
    """Static and trace-linked candidates for verified failed observations only.

    Loaded files provide context, not call coverage. No source line is declared
    a root cause even if a runtime trace is present.
    """
    case_map = {_case_id(case): case for case in cases}
    change_ids = {s.ref_id for s in changes}
    outgoing, _incoming = _graph(index)
    ranked: dict[str, dict] = {}

    def add(ref: Symbol, points: int, reason: str, evidences: list[str], cid: str, basis: str):
        if ref.symbol == "<module>" and basis != "runtime_trace":
            points -= 20
        current = ranked.setdefault(ref.ref_id, {"score": -1000, "reasons": [], "evidence": set(),
                                                "cases": set(), "basis": "heuristic"})
        current["score"] = max(current["score"], points)
        if reason not in current["reasons"] and len(current["reasons"]) < 3:
            current["reasons"].append(reason)
        current["evidence"].update(evidences)
        if cid:
            current["cases"].add(cid)
        if basis == "runtime_trace" or (basis == "static" and current["basis"] == "heuristic"):
            current["basis"] = basis

    failures = [obs for obs in _records(run.get("observations")) if obs.get("status") == "FAIL"]
    for obs in failures:
        cid = str(obs.get("case_id", ""))
        evidence = sorted({str(e) for e in obs.get("evidence_ids", []) if e in verified_evidence_ids})
        if not evidence:
            continue
        case = case_map.get(cid, {})
        targets = observation_targets(obs, case)
        traces = _records(obs.get("trace_refs"))
        loaded = {t.get("path") for t in traces if t.get("kind") == "loaded_asset" and isinstance(t.get("path"), str)}
        if index.source_binding == "verified":
            for trace in traces:
                if trace.get("kind") not in {"runtime_stack", "stack_frame", "runtime_trace"}:
                    continue
                if trace.get("revision") not in {None, index.revision}:
                    continue
                path, line = trace.get("path"), trace.get("line")
                if not isinstance(path, str) or not isinstance(line, int):
                    continue
                covering = [s for s in index.symbols.values() if s.path == path and s.start_line <= line <= s.end_line]
                if covering:
                    ref = min(covering, key=lambda s: (s.end_line - s.start_line, s.symbol == "<module>"))
                    add(ref, 210, "真实运行调用栈落在此符号内，但仍不能证明缺陷根因。", evidence, cid, "runtime_trace")
        roots = [s for s in index.symbols.values() if targets & s.targets and s.symbol != "<module>"]
        if not roots:
            roots = [s for s in index.symbols.values() if targets & s.targets]
        queue = deque((s.ref_id, 0) for s in roots)
        visited: set[str] = set()
        while queue and len(visited) < MAX_VISITED:
            ident, depth = queue.popleft()
            if ident in visited or depth > MAX_DEPTH:
                continue
            visited.add(ident)
            ref = index.symbols[ident]
            score = 105 - min(depth, 10) * 7 + (70 if ident in change_ids else 0) + (5 if ref.path in loaded else 0)
            reason = ("静态 DOM/路由绑定匹配失败断言的目标。" if depth == 0 else
                      "失败断言所绑定的功能存在到此符号的静态调用路径。")
            if ident in change_ids:
                reason += " 此符号相较父版本已发生变更。"
            add(ref, score, reason, evidence, cid, "static")
            queue.extend((edge["to_ref_id"], depth + 1) for edge in outgoing.get(ident, []))
        # Only promote heuristics if a matching symbol/field or loaded changed file exists.
        terms = _tokens(" ".join([str(case.get("title", "")), *sorted(targets)]))
        for ref in index.symbols.values():
            if ref.symbol == "<module>" or ref.ref_id in visited:
                continue
            overlap = terms & _tokens(ref.symbol)
            if overlap or (ref.ref_id in change_ids and ref.path in loaded):
                score = min(58, 23 + 9 * len(overlap) + (20 if ref.ref_id in change_ids else 0) + (8 if ref.path in loaded else 0))
                add(ref, score, "名称相似或已加载文件发生变更，仅提示排查候选；未确认调用覆盖。",
                    evidence, cid, "heuristic")
    selected = sorted(ranked, key=lambda k: (-ranked[k]["score"], index.symbols[k].path,
                                             index.symbols[k].start_line, k))[:MAX_CANDIDATES]
    return [source_ref(index, index.symbols[k], reason=" ".join(ranked[k]["reasons"]),
                       evidence_ids=sorted(ranked[k]["evidence"]), case_ids=sorted(ranked[k]["cases"]),
                       basis=ranked[k]["basis"]) for k in selected]


def build_impact(index: SourceIndex, run: dict, cases: list[dict], seeds: list[Symbol],
                 known_unknowns: list[str], *, kind: str, candidates: list[dict]) -> dict:
    """Follow caller edges in reverse; each feature retains its actual edge IDs."""
    _outgoing, incoming = _graph(index)
    unknowns = list(known_unknowns) + list(index.limitations)
    if index.source_binding != "verified":
        unknowns.append("尚未核实运行服务或产物对应此源码版本；所有关系均为候选。")
    case_by_target: dict[str, list[dict]] = defaultdict(list)
    approved = [c for c in cases if c.get("review_state") == "approved" and type(c.get("case_version")) is int
                and c["case_version"] > 0]
    for case in cases:
        if case not in approved:
            unknowns.append("运行固定用例版本尚未批准、已退役或无法核实；不自动推荐，需人工重新审批：" + _case_id(case))
    for case in approved:
        for target in case_targets(case):
            case_by_target[target].append(case)
    paths: dict[str, tuple[list[str], list[dict]]] = {}
    queue = deque(([ref.ref_id], []) for ref in seeds)
    while queue and len(paths) < MAX_VISITED:
        refs, edges = queue.popleft()
        current = refs[-1]
        if current in paths:
            continue
        paths[current] = (refs, edges)
        ref = index.symbols[current]
        if ref.dynamic:
            unknowns.append("存在动态或无法解析的调用关系：" + ref.path + ":" + ref.symbol)
        if len(edges) >= MAX_DEPTH:
            if incoming.get(current):
                unknowns.append("反向调用深度达到上限，建议扩大回归范围。")
            continue
        for edge in incoming.get(current, []):
            caller = edge["from_ref_id"]
            if caller not in refs:
                queue.append((refs + [caller], edges + [edge]))
    if queue:
        unknowns.append("反向调用图达到节点预算，回归范围可能不完整。")

    features: dict[tuple[str, tuple], dict] = {}
    edge_map: dict[str, dict] = {}
    related: dict[str, dict] = {}
    recommended: set[str] = set()
    known_candidate = {r["ref_id"]: r for r in candidates}
    changed_ids = {ref.ref_id for ref in seeds}
    changed_refs = []
    for ref in seeds:
        candidate = known_candidate.get(ref.ref_id, {})
        reason = ("保存的版本差异中存在此符号变更；影响为静态推断，并非已确认失败。"
                  if kind == "actual_revision_diff" else "候选符号：假设修改该符号的预测影响。")
        changed_refs.append(source_ref(index, ref, reason=reason, evidence_ids=candidate.get("evidence_ids", []),
                                       case_ids=candidate.get("case_ids", []), basis="static",
                                       kind="change" if kind == "actual_revision_diff" else "candidate"))
    for node, (refs, edges) in paths.items():
        if node not in changed_ids:
            related[node] = source_ref(index, index.symbols[node], reason="存在通向变更或候选符号的静态调用链。", kind="related")
        edge_map.update({edge["edge_id"]: edge for edge in edges})
        ref = index.symbols[node]
        targets = sorted(ref.targets) if ref.symbol != "<module>" else []  # Module-level event wiring is not a value-flow link.
        # Avoid showing duplicate id/test-ID aliases when a case uses one of them.
        bound = [target for target in targets if target in case_by_target]
        unmatched = [target for target in targets if target not in case_by_target and
                     not (index.aliases.get(target, set()) & set(bound))]
        for target in bound + unmatched:
            case_ids = sorted({_case_id(case) for case in case_by_target.get(target, []) if _case_id(case)})
            feature_key = (target, tuple(refs))
            if len(features) >= MAX_FEATURES and feature_key not in features:
                unknowns.append("功能数量达到上限，更多关系已省略。")
                break
            feature_id = stable_id("feature", index.project_id, index.revision, target, refs)
            features[feature_key] = {"feature_id": feature_id, "target_id": target, "name": target,
                "case_ids": case_ids, "path_ref_ids": refs, "path_ids": [edge["edge_id"] for edge in edges],
                "relationship": "direct" if len(edges) <= 1 else "indirect", "basis": "static",
                "reason": "静态绑定与调用路径；实际行为须通过回归测试验证。"}
            recommended.update(case_ids)
    if seeds and not features:
        unknowns.append("未找到可核验的目标到符号关系；不能据此认定功能不受影响。")
    if not seeds and kind == "predicted_candidate":
        unknowns.append("没有与证据关联的候选符号，暂不能预测影响。")
    if not index.symbols:
        unknowns.append("没有可安全索引的源码符号。")
    # Unknown coverage means test more, not claim that unrelated features are broken.
    expanded = bool(unknowns)
    if expanded:
        recommended.update(_case_id(case) for case in approved if _case_id(case))
    unique_unknowns = list(dict.fromkeys(unknowns))
    return {"run_id": run.get("run_id") or run.get("id"), "project_id": index.project_id,
            "revision": index.revision, "source_binding": index.source_binding, "kind": kind,
            "changed_refs": changed_refs, "related_refs": list(related.values()), "edges": list(edge_map.values()),
            "affected_features": list(features.values()), "recommended_case_ids": sorted(recommended),
            "recommended_case_versions": {_case_id(case): case["case_version"] for case in approved
                                          if _case_id(case) in recommended},
            "unknowns": unique_unknowns, "expand_regression": expanded,
            "limitations": ["静态声明、调用关系与实测证据不同。影响路径仅建议复测，不等于已失败。",
                            "动态派发、运行时生成的代码和缺失 source map 可能隐藏关联。"]}
