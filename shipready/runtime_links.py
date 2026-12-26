"""Read-only cross-references between verified runtime events and source candidates.

Runtime events are client-side observations, not target instrumentation. Even a
successful HTTP response cannot establish which server-side function executed.
No source is imported, evaluated, or sent anywhere; only AST and immutable
snapshot symbols are examined.
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from dataclasses import dataclass
import re
from pathlib import PurePosixPath
from urllib.parse import unquote
from typing import Any

from .source_index import SourceIndex, stable_id, digest
from .impact import case_targets

_METHODS = frozenset({"GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z", re.ASCII)
_HASH = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)
_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::(str|int|float|uuid|path))?\}\Z")
_FLASK_PARAM = re.compile(r"<(?:(string|int|float|uuid|path):)?([A-Za-z_][A-Za-z0-9_]*)>\Z")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
_HTTP = frozenset({"request_start","upstream_start","upstream_response","request_response","request_finished",
                   "request_failed","request_blocked","redirect_blocked","upstream_error",
                   "api_request","api_response","api_finished","api_failed"})
_START = {"request_start","api_request"}
_RESPONSE = {"request_response","upstream_response","api_response"}
_DOM = {"dom_read","assertion"}
_MAX_LINKS = 450
_MAX_RELATIONS = 250
_MAX_BACKEND_RELATIONS = 300
_BACKEND_EVENTS = frozenset({"backend_trace_received","backend_trace_missing","backend_trace_invalid","backend_span"})
_MAX_ROUTES = 1000
_MAX_EVENT_CANDIDATES = 12


def _id(v):
    return isinstance(v,str) and _ID.fullmatch(v) is not None


def _path(value, *, declaration=False):
    """Normalize one unambiguous path; never turn redacted/redirect data into a path."""
    if not isinstance(value,str) or not value.startswith("/") or value.startswith("//") or len(value)>520:
        return None
    if any(c in value for c in "\\?#\x00") or "//" in value:
        return None
    # Ambiguous URL normalization, encoded separators, double encoding, or
    # malformed UTF-8 can be interpreted differently by servers/proxies.
    if re.search(r"%(?![a-fA-F0-9]{2})|%2[fF]|%5[cC]|%25|%3[fF]|%23|%00|%2[eE]|%7[bBdD]|%3[cCeE]",value):
        return None
    try:
        decoded=unquote(value,errors="strict")
    except (UnicodeError,ValueError):
        return None
    if decoded.startswith("//") or "//" in decoded or any(c in decoded for c in "\\?#\x00%") or \
            any(ord(c)<32 or ord(c)==127 or c.isspace() for c in decoded):
        return None
    if any(s in {".",".."} for s in decoded.split("/")):
        return None
    if not declaration and any(c in decoded for c in "{}<>"):return None
    return decoded


def _pattern(value):
    p=_path(value,declaration=True)
    if p is None:return None
    bits=p[1:].split("/")
    result=[]
    for i,seg in enumerate(bits):
        param=_PARAM.fullmatch(seg)
        flask=_FLASK_PARAM.fullmatch(seg)
        if param:
            name,typ=param.groups();typ=typ or "str"
        elif flask:
            typ,name=flask.groups();typ={"string":"str"}.get(typ,typ) or "str"
        else:
            if any(c in seg for c in "{}<>"):return None
            result.append(("literal",seg));continue
        if typ=="path" and i!=len(bits)-1:return None
        if any(t!="literal" and n==name for t,n in result):return None
        result.append((typ,name))
    return tuple(result)


def _matches(pattern,path):
    parts=path[1:].split("/")
    for i,(typ,lit) in enumerate(pattern):
        if typ=="path":return i<len(parts) and all(parts[i:])
        if i>=len(parts):return False
        val=parts[i]
        if typ=="literal" and val!=lit:return False
        if typ=="str" and not val:return False
        if typ=="int" and not re.fullmatch(r"[0-9]+",val):return False
        if typ=="float" and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",val):return False
        if typ=="uuid" and not _UUID.fullmatch(val):return False
    return len(parts)==len(pattern)


def _lit(node):
    return node.value if isinstance(node,ast.Constant) and isinstance(node.value,str) else None


def _kw(node,key):
    rows=[kw.value for kw in node.keywords if kw.arg==key]
    return rows[0] if len(rows)==1 else None


def _dotted(node):
    if isinstance(node,ast.Name):return node.id
    if isinstance(node,ast.Attribute):
        base=_dotted(node.value)
        return base+"."+node.attr if base else None
    return None


def _join(prefix,path):
    if not prefix:return path
    if path=="/":return prefix+"/"
    return prefix+path


def _prefix(node):
    if node is None:return ""
    p=_lit(node)
    if p=="":return ""
    valid=_path(p)
    return valid if valid and valid!="/" and not valid.endswith("/") else None


@dataclass(frozen=True)
class _Container:
    kind:str
    prefix:str | None


@dataclass(frozen=True)
class _Route:
    ref_id:str
    method:str
    path:str
    line:int
    pattern:tuple
    mounting_known:bool


def _module_name(path):
    raw=path[:-3].replace("/",".")
    return raw[:-9] if raw.endswith(".__init__") else raw


def _module_lookup(path,spec,level,modules):
    if level:
        here=_module_name(path)
        package=here if path.endswith("/__init__.py") else here.rpartition(".")[0]
        parts=package.split(".") if package else []
        if level-1>len(parts):return None
        parts=parts[:len(parts)-(level-1)]
        if spec:parts.append(spec)
        module=".".join(x for x in parts if x)
    else:module=spec or ""
    candidates=set(modules.get(module,[]))
    if not level and not candidates:
        candidates={p for n,ps in modules.items() if n.endswith("."+module) for p in ps}
    return next(iter(candidates)) if len(candidates)==1 else None


def _python_routes(index:SourceIndex):
    """Resolve literal route decorators and simple local router mounts.

    Framework imports + constructor assignment establish static declaration
    intent, not registration or actual execution. Unknown/dynamic mounts are
    not guessed. The old broad symbol targets remain unchanged for old users.
    """
    modules=defaultdict(list);trees={}
    unknowns=[]
    for path,text in index.texts.items():
        if not path.endswith(".py"):continue
        try:tree=ast.parse(text,filename=path)
        except (SyntaxError,ValueError,RecursionError):
            unknowns.append("存在无法解析的 Python 路由源码。");continue
        trees[path]=tree;modules[_module_name(path)].append(path)
    containers={};imports={};frameworks={}
    for path,tree in trees.items():
        imp={};fw={}
        for st in tree.body:
            if isinstance(st,ast.ImportFrom):
                name=st.module or "";source=_module_lookup(path,name,st.level,modules)
                for a in st.names:
                    alias=a.asname or a.name
                    if st.level==0 and name in {"fastapi","fastapi.routing","flask","flask.blueprints"} and a.name in {"FastAPI","APIRouter","Flask","Blueprint"}:
                        fw[alias]=a.name
                    elif source:imp[alias]=(source,a.name)
            elif isinstance(st,ast.Import):
                for a in st.names:
                    alias=a.asname or a.name
                    if a.name in {"fastapi","flask"}:fw[alias]=a.name
                    else:
                        target=_module_lookup(path,a.name,0,modules)
                        if target:imp[alias]=(target,None)
        frameworks[path]=fw;imports[path]=imp
        for st in tree.body:
            if isinstance(st,ast.Assign) and len(st.targets)==1 and isinstance(st.targets[0],ast.Name):
                name=st.targets[0].id;call=st.value
            elif isinstance(st,ast.AnnAssign) and isinstance(st.target,ast.Name):
                name=st.target.id;call=st.value
            else:continue
            if not isinstance(call,ast.Call):continue
            func=_dotted(call.func)
            if not func:continue
            cls=fw.get(func)
            if not cls and "." in func:
                base,attr=func.split(".",1)
                if fw.get(base) in {"fastapi","flask"}:cls=attr
            if cls not in {"FastAPI","APIRouter","Flask","Blueprint"}:continue
            if cls=="APIRouter":prefix=_prefix(_kw(call,"prefix"))
            elif cls=="Blueprint":prefix=_prefix(_kw(call,"url_prefix"))
            elif cls=="FastAPI":
                # root_path affects proxy deployment; static declaration is
                # not enough to know a mounted root outside the application.
                prefix="" if _kw(call,"root_path") is None else None
            else:prefix=""
            if any(k.arg is None for k in call.keywords):prefix=None
            containers[(path,name)]=_Container(cls,prefix)
    def resolve(path,node):
        name=_dotted(node)
        if not name:return None
        if (path,name) in containers:return path,name
        if name in imports[path]:
            source,attr=imports[path][name]
            if (source,attr) in containers:return source,attr
        base,*tail=name.split(".")
        if len(tail)==1 and base in imports[path]:
            source,attr=imports[path][base]
            if attr is None and (source,tail[0]) in containers:return source,tail[0]
        return None
    mounts=defaultdict(list);unknown_mounts=set()
    for path,tree in trees.items():
        # Only direct module-level calls: conditional application factories,
        # loops and arbitrary dynamic registration are intentionally unknown.
        for st in tree.body:
            if not isinstance(st,ast.Expr) or not isinstance(st.value,ast.Call):continue
            call=st.value
            if not isinstance(call.func,ast.Attribute) or call.func.attr!="include_router":continue
            owner=resolve(path,call.func.value)
            child=resolve(path,call.args[0]) if call.args else None
            if not owner or not child:
                if child:unknown_mounts.add(child)
                unknowns.append("存在未能静态解析的路由挂载。");continue
            prefix=_prefix(_kw(call,"prefix"))
            if prefix is None or any(k.arg is None for k in call.keywords):
                unknown_mounts.add(child);unknowns.append("存在动态路由挂载前缀。");continue
            mounts[child].append((owner,prefix))
    def paths(key,trail=()):
        if key in trail or len(trail)>=8:return []
        c=containers.get(key)
        if c is None or c.prefix is None or key in unknown_mounts:return []
        if c.kind in {"FastAPI","Flask"}:return [(c.prefix,True)]
        if mounts[key]:
            results=[]
            for owner,extra in mounts[key]:
                for parent,known in paths(owner,trail+(key,)):
                    results.append((parent+extra+c.prefix,known))
                    if len(results)>12:return []
            return results
        # Declaration-only router, no proven registration path. It may be
        # mounted dynamically; disclose that it is only a static candidate.
        return [(c.prefix,False)]
    refs=defaultdict(list)
    for symbol in index.symbols.values():
        if symbol.language=="python" and symbol.parse_quality=="static" and symbol.symbol!="<module>":
            refs[(symbol.path,symbol.local_name)].append(symbol)
    routes=[]
    for path,tree in trees.items():
        try:nodes=list(ast.walk(tree))
        except (ValueError,RecursionError):continue
        for fn in nodes:
            if not isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
            symbol_rows=[s for s in refs[(path,fn.name)] if s.start_line<=fn.lineno<=s.end_line and s.end_line==fn.end_lineno]
            if len(symbol_rows)!=1:continue
            symbol=symbol_rows[0]
            for dec in fn.decorator_list:
                if not isinstance(dec,ast.Call) or not isinstance(dec.func,ast.Attribute):continue
                verb=dec.func.attr
                if verb.upper() not in _METHODS and verb not in {"route","api_route"}:continue
                container=resolve(path,dec.func.value)
                if container is None:
                    unknowns.append("存在无法确认框架接收者的 HTTP 装饰器；未作为精确路由。");continue
                raw=_lit(dec.args[0]) if dec.args else _lit(_kw(dec,"path") or _kw(dec,"rule"))
                if raw is None:
                    unknowns.append("存在动态 HTTP 路由声明，未猜测路径。");continue
                if verb.upper() in _METHODS:methods=[verb.upper()]
                else:
                    method_node=_kw(dec,"methods")
                    if method_node is None and verb=="route" and containers[container].kind in {"Flask","Blueprint"}:methods=["GET"]
                    elif isinstance(method_node,(ast.List,ast.Tuple)):
                        methods=[_lit(e) for e in method_node.elts]
                        if not methods or any(not isinstance(x,str) or x.upper() not in _METHODS for x in methods):continue
                        methods=[x.upper() for x in methods]
                    else:
                        unknowns.append("存在未声明精确 HTTP 方法的路由。");continue
                prefixes=paths(container)
                if not prefixes:
                    unknowns.append("路由挂载前缀未能核实，未作精确路径关联。");continue
                for prefix,mount_known in prefixes:
                    full=_join(prefix,raw)
                    pattern=_pattern(full)
                    if pattern is None:
                        unknowns.append("存在不支持或不明确的路由参数表达式。");continue
                    for method in methods:
                        routes.append(_Route(symbol.ref_id,method,full,dec.lineno,pattern,mount_known))
                        if len(routes)>=_MAX_ROUTES:
                            unknowns.append("静态路由索引已达预算。");return routes,unknowns
    return routes,list(dict.fromkeys(unknowns))



def _target_id(value):
    if isinstance(value,dict) and set(value)=={"test_id"} and isinstance(value["test_id"],str):
        return value["test_id"] if 0<len(value["test_id"])<=180 else None
    return None


def _bound_cases(run,cases):
    planned=defaultdict(list)
    for c in run.get("planned_cases",[]):
        if isinstance(c,dict) and _id(c.get("case_id")):planned[c["case_id"]].append(c)
    result={}
    for case in cases:
        cid=case.get("case_id")
        if not _id(cid) or len(planned[cid])!=1:continue
        pin=planned[cid][0]
        if case.get("project_id")!=run.get("project_id") or type(case.get("case_version")) is not int or \
                case["case_version"]!=pin.get("case_version") or case.get("rule_digest")!=pin.get("rule_digest"):
            continue
        result[cid]=case
    return result


def _obs_map(run):
    rows=defaultdict(list)
    for row in run.get("observations",[]):
        if isinstance(row,dict):rows[(row.get("case_id"),row.get("assertion_id"))].append(row)
    return rows


def _event_observation(event, observations, verified):
    aid=event.get("assertion_id")
    if not _id(aid) or event.get("observation_ids")!=[aid]:return None
    rows=observations.get((event.get("case_id"),aid),[])
    if len(rows)!=1:return None
    row=rows[0]
    if row.get("case_version")!=event.get("case_version") or row.get("step_id")!=event.get("step_id") or \
            row.get("status") not in {"PASS","FAIL","OBSERVED"}:
        return None
    ids=row.get("evidence_ids",[])
    event_ids=event.get("observation_evidence_ids",[])
    if not isinstance(ids,list) or not ids or not isinstance(event_ids,list) or set(event_ids)!=set(ids) or not set(ids)<=verified:
        return None
    if event.get("kind") in {"assertion","step_end"} and event.get("status")!=row.get("status"):return None
    return row


def _approved_target(case,row):
    aid=row.get("assertion_id")
    if isinstance(aid,str) and aid.startswith("step:"):
        defs=[x for x in case.get("steps",[]) if x.get("step_id")==aid[5:]]
    else:
        defs=[x for x in case.get("assertions",[]) if x.get("assertion_id")==aid]
    if len(defs)!=1:return None
    target=defs[0].get("target")
    return target if target==row.get("target") else None


def _valid_events(run,cases,trace,verified):
    case_map=_bound_cases(run,cases)
    obs_map=_obs_map(run)
    result=[];unknowns=[];seen_ids=set();seen_seq=set()
    raw=trace.get("events",[])
    if not isinstance(raw,list) or len(raw)>4000:
        return [],["运行轨迹超出核验预算。"],case_map,obs_map
    for e in raw:
        if not isinstance(e,dict) or not _id(e.get("event_id")) or type(e.get("seq")) is not int or not 1<=e["seq"]<=4000:
            unknowns.append("存在无效追踪事件；已省略。");continue
        if e["event_id"] in seen_ids or e["seq"] in seen_seq:
            return [],["运行轨迹事件 ID 或序号重复，无法核实顺序。"],case_map,obs_map
        seen_ids.add(e["event_id"]);seen_seq.add(e["seq"])
        case=case_map.get(e.get("case_id"))
        if not case or e.get("case_version")!=case["case_version"] or e.get("evidence_id") not in verified:
            unknowns.append("存在无法绑定固定用例版本或完整追踪证据的事件；已省略。");continue
        steps={s.get("step_id") for s in case.get("steps",[]) if isinstance(s,dict)}
        if any(e.get(k) is not None and e.get(k) not in steps for k in ("step_id","active_step_id")):
            unknowns.append("追踪步骤与固定用例不一致；已省略。");continue
        result.append(e)
    result.sort(key=lambda e:e["seq"])
    if any(type(e.get("elapsed_ms")) not in {int,float} for e in result) or any(
        a["elapsed_ms"]>b["elapsed_ms"] for a,b in zip(result,result[1:])):
        return [],["运行轨迹单调时间不一致，无法核实顺序。"],case_map,obs_map
    # DOM reads happen before screenshots/observation notes are persisted. A
    # later assertion/step_end seals the exact observed value's evidence IDs.
    corroborators=defaultdict(list)
    for e in result:
        if e.get("kind") in {"assertion","step_end"} and _event_observation(e,obs_map,verified) is not None:
            corroborators[(e["case_id"],e.get("assertion_id"))].append(e)
    accepted=[]
    for e in result:
        if e.get("kind")=="dom_read":
            later=[x for x in corroborators[(e["case_id"],e.get("assertion_id"))] if x["seq"]>e["seq"] and
                   x.get("step_id")==e.get("step_id") and x.get("case_version")==e.get("case_version")]
            if len(later)!=1:
                unknowns.append("DOM 读取没有唯一后续已封存的观察证据；未作源码关联。");continue
            e={**e,"observation_evidence_ids":later[0]["observation_evidence_ids"],"observation_event_id":later[0]["event_id"]}
        if e.get("kind") in _DOM:
            row=_event_observation(e,obs_map,verified)
            if row is None:
                unknowns.append("DOM/断言事件缺少与固定观察一致的完整证据；未作源码关联。");continue
            target=_approved_target(case_map[e["case_id"]],row)
            if target is not None:
                typ="test_id" if "test_id" in target else "role_name"
                if e.get("target_type")!=typ:
                    unknowns.append("实际 DOM 目标类型与固定用例不符。");continue
                e={**e,"_approved_target":target}
        accepted.append(e)
    return accepted,list(dict.fromkeys(unknowns)),case_map,obs_map


def _event_evidence(e, verified):
    return sorted({e["evidence_id"],*(v for v in e.get("observation_evidence_ids",[]) if v in verified)})


def _request_groups(events):
    groups=defaultdict(list)
    for e in events:
        if e.get("kind") in _HTTP and _id(e.get("request_id")):
            groups[(e["case_id"],e["request_id"])].append(e)
    return groups


def _responses(events, verified, obs_map):
    """Actual temporal relations from one exact case/request identity.

    A later response is not proof that a page accepted it. We never compare
    unapproved response bodies or infer application state from timing alone.
    """
    grouped=_request_groups(events)
    pairs=[];unknowns=[];valid_ids=set()
    for (case,rid),rows in grouped.items():
        starts=[e for e in rows if e.get("kind") in _START]
        if len(starts)!=1:
            unknowns.append("存在缺少唯一发起事件的请求，不能核实对应响应。");continue
        start=starts[0]
        if any(e.get("seq",0)<start["seq"] or e.get("method")!=start.get("method") or
               e.get("path")!=start.get("path") or e.get("step_id")!=start.get("step_id") or
               e.get("source")!=start.get("source") for e in rows):
            unknowns.append("请求 ID 对应的方法、路径或步骤不一致，未合并请求时序。");continue
        valid_ids.update(e["event_id"] for e in rows)
        responses=[e for e in rows if e.get("kind") in _RESPONSE and type(e.get("status")) is int
                   and 100<=e["status"]<=599 and e["seq"]>start["seq"]]
        # Browser-delivered response, direct API response, or (if the former
        # unavailable) actual upstream response. Keep layers explicit.
        response=next((e for e in responses if e["kind"]=="request_response"),None)
        if response is None:response=next((e for e in responses if e["kind"]=="api_response"),None)
        if response is None:response=next((e for e in responses if e["kind"]=="upstream_response"),None)
        blocked=any(e.get("kind") in {"request_blocked","redirect_blocked"} for e in rows)
        if blocked:
            unknowns.append("存在被阻止的请求/重定向；不能据此认定目标端点执行。")
        if response is None:continue
        if len([e for e in responses if e["kind"]==response["kind"]])!=1:
            unknowns.append("同一请求存在多个同层响应，未猜测最终响应。");continue
        origin_step=start.get("step_id");active=response.get("active_step_id")
        cross_step=origin_step is not None and active is not None and origin_step!=active
        follow=[];follow_evidence=set()
        for e in events:
            if e.get("case_id")!=case or e["seq"]<=response["seq"] or e.get("kind")!="assertion":continue
            if active is not None and e.get("step_id")!=active:continue
            row=_event_observation(e,obs_map,verified)
            if row and row["status"]=="FAIL":
                follow.append(e["event_id"]);follow_evidence.update(_event_evidence(e,verified))
            if len(follow)>=3:break
        pair={"relation_id":stable_id("trace_rel",case,rid,start["event_id"],response["event_id"]),
              "kind":"response_after_step_change" if cross_step else "request_response_sequence",
              "basis":"verified_trace_request_identity_and_order",
              "case_id":case,"case_version":start["case_version"],"request_id":rid,
              "request_event_id":start["event_id"],"response_event_id":response["event_id"],
              "request_seq":start["seq"],"response_seq":response["seq"],
              "origin_step_id":origin_step,"response_active_step_id":active,"cross_step_response":cross_step,
              "response_kind":response["kind"],"status":response["status"],"method":start.get("method"),
              "following_failed_assertion_event_ids":follow,"blocked_or_redirected":blocked,
              "evidence_ids":sorted(set(_event_evidence(start,verified)+_event_evidence(response,verified))|follow_evidence),
              "candidate_only":True,"coverage_confirmed":False,"backend_execution":"unknown",
              "limitations":["仅核实请求与响应身份和时间顺序；未证明页面接受该响应、后台函数执行或缺陷因果。"]}
        if cross_step:pair["limitations"].append("响应到达时执行器已在不同的批准步骤；可能需要检查陈旧响应保护。")
        if follow:
            pair["limitations"].append("响应后同一步骤有实测失败断言，仅时间相邻而非因果证明。" if active is not None else
                                       "响应后同一用例出现实测失败断言，但响应时活动步骤未知；不证明因果。")
        pairs.append((start,response,pair))
        if len(pairs)>=_MAX_RELATIONS:
            unknowns.append("请求时序关系达到预算。");break
    relations=[p for _,_,p in pairs]
    # A same-case, exact same route/method pair can show out-of-order response
    # arrival. Do not equate this to stale data actually rendering.
    buckets=defaultdict(list)
    for start,end,pair in pairs:
        path=_path(start.get("path"))
        if path and not pair["blocked_or_redirected"] and start.get("source")=="browser":
            buckets[(start["case_id"],start.get("method"),path,end["kind"])].append((start,end,pair))
    for values in buckets.values():
        values.sort(key=lambda t:t[0]["seq"])
        for i,(older,old_end,old_pair) in enumerate(values):
            for newer,new_end,new_pair in values[i+1:]:
                if not older["seq"]<newer["seq"]<new_end["seq"]<old_end["seq"]:continue
                relations.append({"relation_id":stable_id("trace_rel",older["case_id"],older["event_id"],newer["event_id"],"out_of_order"),
                    "kind":"out_of_order_response","basis":"verified_same_route_request_response_sequence",
                    "case_id":older["case_id"],"case_version":older["case_version"],
                    "request_id":older["request_id"],"later_request_id":newer["request_id"],
                    "request_event_id":older["event_id"],"response_event_id":old_end["event_id"],
                    "later_request_event_id":newer["event_id"],"later_response_event_id":new_end["event_id"],
                    "request_seq":older["seq"],"response_seq":old_end["seq"],
                    "later_request_seq":newer["seq"],"later_response_seq":new_end["seq"],
                    "origin_step_id":older.get("step_id"),"response_active_step_id":old_end.get("active_step_id"),
                    "response_kind":old_end["kind"],"status":old_end["status"],"method":older.get("method"),
                    "following_failed_assertion_event_ids":old_pair["following_failed_assertion_event_ids"],
                    "evidence_ids":sorted(set(old_pair["evidence_ids"]+new_pair["evidence_ids"])),
                    "candidate_only":True,"coverage_confirmed":False,"backend_execution":"unknown",
                    "limitations":["同一用例、同一方法/路径、同层响应：后发请求的响应先于先发请求到达。",
                                   "这是真实顺序，不代表旧响应已覆盖页面状态；仍需独立 DOM 断言及回归。"]})
                if len(relations)>=_MAX_RELATIONS:
                    unknowns.append("乱序关系达到预算，其他可能时序未列出。")
                    return relations[:_MAX_RELATIONS],unknowns,valid_ids
    return relations,unknowns,valid_ids




def _backend_relations(events,run,case_map,trace,verified,request_valid,backend_authorized):
    """Link a service-reported envelope to its actual completed upstream HTTP response.

    Offset and duration remain service-clock values, never merged into the
    executor's monotonic timeline. No textual span label is a source symbol,
    proof of SQL/backend execution, or proof of independent code coverage.
    """
    eligible_service=bool(backend_authorized and run.get("mode") in {"service","combined"} and run.get("backend_trace_service_authorized") is True)
    summary={"authorized":eligible_service,"enabled_case_ids":[],"received_request_count":0,
             "reported_span_count":0,"linked_span_count":0,"missing_request_count":0,
             "invalid_request_count":0,"truncated":False,"basis":"service_reported_only","receipt_basis":"client_observed",
             "coverage_confirmed":False,"backend_execution":"unknown"}
    unknowns=[];relations=[]
    backend_events=[e for e in events if e.get("kind") in _BACKEND_EVENTS]
    if not eligible_service:
        if backend_events:unknowns.append("运行未核实后端追踪的双重授权，未关联服务自报span。")
        return relations,unknowns,summary
    plans={p.get("case_id"):p for p in run.get("planned_cases",[]) if isinstance(p,dict)}
    trace_enabled=trace.get("backend_trace_enabled_case_ids",[])
    if not isinstance(trace_enabled,list):trace_enabled=[]
    approved={}
    for cid,case in case_map.items():
        policy=case.get("trace_policy")
        plan=plans.get(cid,{})
        if (cid in trace_enabled and isinstance(policy,dict) and policy.get("synthetic") is True
            and policy.get("backend_trace") is True and plan.get("backend_trace_requested") is True
            and plan.get("backend_trace_names",[])==policy.get("backend_trace_names",[])):
            approved[cid]=policy.get("backend_trace_names",[])
    summary["enabled_case_ids"]=sorted(approved)
    if not backend_events:
        if approved:unknowns.append("已批准后端追踪，但没有可核验的服务自报span事件。")
        return relations,unknowns,summary
    try:
        from .backend_trace_ingest import validate_spans, EnvelopeError, INVALID_REASONS, MISSING_REASONS
        from .backend_trace_sdk import REQUEST_ID_RE, SPAN_ID_RE, MAX_SPANS
    except ImportError:
        unknowns.append("后端追踪协议校验器不可用，未关联服务自报span。")
        return relations,unknowns,summary
    groups=defaultdict(list)
    for e in backend_events:
        rid=e.get("request_id")
        if e["case_id"] not in approved or not isinstance(rid,str) or not REQUEST_ID_RE.fullmatch(rid):
            unknowns.append("存在无法绑定已批准固定用例及合法请求ID的后端追踪事件，未关联。")
            continue
        groups[(e["case_id"],rid)].append(e)
    requests=_request_groups(events)
    duplicates=Counter(e.get("span_id") for e in backend_events if e.get("kind")=="backend_span" and isinstance(e.get("span_id"),str))
    for key,rows in groups.items():
        cid,rid=key
        request_rows=requests.get(key,[])
        starts=[x for x in request_rows if x["kind"] in _START and x["event_id"] in request_valid]
        if len(starts)!=1 or starts[0].get("path")=="[outside-scope]":
            unknowns.append("服务自报追踪没有唯一可核验的实发请求，未关联span。");continue
        start=starts[0]
        if any(any(e.get(k)!=start.get(k) for k in ("case_id","case_version","request_id","method","path","step_id","source","evidence_id"))
               or e["seq"]<=start["seq"] for e in rows):
            unknowns.append("服务自报追踪与实际请求身份、步骤或证据不一致，未关联span。");continue
        received=[e for e in rows if e["kind"]=="backend_trace_received"]
        invalid=[e for e in rows if e["kind"]=="backend_trace_invalid"]
        missing=[e for e in rows if e["kind"]=="backend_trace_missing"]
        spans=[e for e in rows if e["kind"]=="backend_span"]
        if invalid or missing:
            if received or spans or len(invalid)+len(missing)!=1:
                unknowns.append("服务自报追踪状态互相矛盾，未采用任何span。");continue
            marker=invalid[0] if invalid else missing[0]
            if marker.get("basis")!="client_observed" or marker.get("status")!=("INVALID" if invalid else "MISSING") or \
                    marker.get("reason") not in (INVALID_REASONS if invalid else MISSING_REASONS):
                unknowns.append("后端追踪缺失/无效标记的客户端证据格式不一致。");continue
            if invalid:summary["invalid_request_count"]+=1
            if missing:summary["missing_request_count"]+=1
            continue
        upstream=[e for e in request_rows if e.get("kind")=="upstream_response" and e["event_id"] in request_valid
                  and type(e.get("status")) is int and 100<=e["status"]<=599 and not 300<=e["status"]<400
                  and e["seq"]>start["seq"]]
        if len(received)!=1 or len(upstream)!=1 or any(e.get("kind") in {"request_blocked","redirect_blocked","upstream_error"} for e in request_rows):
            unknowns.append("服务自报span缺少唯一完整的授权上游响应或存在拦截/重定向，未关联。");continue
        marker=received[0];response=upstream[0]
        if (marker["seq"]<=response["seq"] or marker.get("basis")!="service_reported" or marker.get("status")!="RECEIVED"
            or marker.get("protocol_version")!=1 or type(marker.get("service_truncated")) is not bool
            or type(marker.get("span_count")) is not int or not 0<=marker["span_count"]<=MAX_SPANS
            or marker["span_count"]!=len(spans)):
            unknowns.append("服务自报span头元数据或响应顺序不一致，未采用任何span。");continue
        spans.sort(key=lambda e:e["seq"])
        if any(e.get("basis")!="service_reported" or e["seq"]!=marker["seq"]+i+1
               or e.get("active_step_id")!=marker.get("active_step_id") or not isinstance(e.get("span_id"),str)
               or not SPAN_ID_RE.fullmatch(e["span_id"]) or duplicates[e["span_id"]]!=1
               for i,e in enumerate(spans)):
            unknowns.append("服务自报span批次顺序或身份不一致，未采用该批次。");continue
        forest=[{"span_id":e.get("span_id"),"parent_id":e.get("parent_id"),"name":e.get("name"),
                 "kind":e.get("span_kind"),"start_offset_ms":e.get("start_offset_ms"),
                 "end_offset_ms":e.get("end_offset_ms"),"status":e.get("status")} for e in spans]
        try:
            validated=validate_spans(forest,approved[cid])
            if any(type(e.get("duration_ms")) not in {int,float} or
                   abs(e["duration_ms"]-(s["end_offset_ms"]-s["start_offset_ms"]))>.0011
                   for e,s in zip(spans,validated)):
                raise ValueError
        except (EnvelopeError,TypeError,ValueError,KeyError,OverflowError):
            unknowns.append("服务自报span标签、父子层级或服务时钟偏移不符合冻结协议，未采用该批次。");continue
        summary["received_request_count"]+=1
        summary["reported_span_count"]+=len(validated)
        summary["truncated"]|=marker["service_truncated"]
        if not validated:unknowns.append("服务返回合法空span集合，不代表后端无活动。")
        for e,s in zip(spans,validated):
            if len(relations)>=_MAX_BACKEND_RELATIONS:
                summary["truncated"]=True
                continue
            relations.append({"relation_id":stable_id("trace_rel",run["run_id"],cid,rid,e["event_id"],"service_reported_span"),
                              "kind":"service_reported_span","basis":"service_reported",
                              "event_id":e["event_id"],"envelope_event_id":marker["event_id"],
                              "case_id":cid,"case_version":e["case_version"],"request_id":rid,
                              "request_event_id":start["event_id"],"response_event_id":response["event_id"],
                              "request_seq":start["seq"],"response_seq":response["seq"],"span_event_seq":e["seq"],
                              "origin_step_id":start.get("step_id"),"step_id":e.get("step_id"),
                              "response_active_step_id":response.get("active_step_id"),
                              "response_kind":"upstream_response","response_status":response["status"],
                              "span_id":s["span_id"],"parent_id":s["parent_id"],"name":s["name"],"span_kind":s["kind"],
                              "start_offset_ms":s["start_offset_ms"],"end_offset_ms":s["end_offset_ms"],
                              "duration_ms":s["end_offset_ms"]-s["start_offset_ms"],"status":s["status"],
                              "service_truncated":marker["service_truncated"],"evidence_ids":sorted(
                                  set(_event_evidence(start,verified)+_event_evidence(response,verified)+_event_evidence(marker,verified)+_event_evidence(e,verified))),
                              "candidate_only":True,"coverage_confirmed":False,"backend_execution":"service_reported_not_independently_verified",
                              "source_ref_id":None,
                              "limitations":["实际授权 HTTP 响应携带该服务自报span；标签、父子关系和偏移均来自服务自报，不是独立执行证明。",
                                             "服务时钟偏移不是客户端单调时间，不能直接据此推断前后端因果、数据库操作或源码覆盖。",
                                             "没有已核实的公共span到源码映射；未猜测文件、函数或行号。"]})
    summary["linked_span_count"]=len(relations)
    if summary["invalid_request_count"]:unknowns.append("存在无效服务自报追踪头；其中的span均未被采用。")
    if summary["missing_request_count"]:unknowns.append("存在缺少合法服务自报追踪头的授权请求；后台活动未知。")
    if summary["truncated"]:unknowns.append("服务自报span或展示关系被截断；不能据此认定未列出的后台活动不存在。")
    return relations,list(dict.fromkeys(unknowns)),summary


def build_trace_links(index:SourceIndex, run:dict, cases:list[dict], trace:dict, *, verified_evidence_ids:set[str],
                      backend_trace_authorized:bool=False)->dict:
    """Create source candidates from a server-validated trace view.

    Caller verifies the actual evidence bytes and immutable source manifest.
    Defense in depth checks scope, identities, pinned versions and observation
    evidence; unknown data is not promoted to source-level attribution.
    """
    unknowns=[]
    result={"run_id":run.get("run_id"),"project_id":index.project_id,"revision":index.revision,
            "source_binding":index.source_binding,"links":[],"runtime_relations":[],
            "unknowns":unknowns,"candidate_only":True,"coverage_confirmed":False,
            "backend_execution":"unknown","trace_truncated":False,"missing_case_ids":[]}
    if any(trace.get(k)!=run.get(k) for k in ("run_id","project_id","revision")) or \
            run.get("project_id")!=index.project_id or run.get("revision")!=index.revision:
        unknowns.append("追踪、运行与源码快照的项目或版本不一致，未生成关联。")
        return result
    result["trace_truncated"]=trace.get("truncated") is True
    result["missing_case_ids"]=[c for c in trace.get("missing_case_ids",[]) if _id(c)]
    result["trace_evidence_ids"]=[e for e in trace.get("evidence_ids",[]) if e in verified_evidence_ids]
    if result["trace_truncated"]:unknowns.append("追踪达到采集上限，不能断言未出现事件不存在。")
    if result["missing_case_ids"]:unknowns.append("部分固定用例没有可核验追踪。")
    if index.source_binding!="verified":
        unknowns.append("运行服务与当前源码版本未核实一致；任何路径或行号仅为静态候选。")
    unknowns.append("客户端请求、转发及批准的 DOM/断言可实测；可选服务自报span独立标注，没有独立后台函数、数据库或真实代码覆盖探针。")
    events,issues,case_map,obs_map=_valid_events(run,cases,trace,verified_evidence_ids)
    unknowns.extend(issues)
    if not events:
        unknowns.append("本次运行没有可核验追踪事件；不推测实际运行路径。")
        return result
    relations,issues,request_valid=_responses(events,verified_evidence_ids,obs_map)
    result["runtime_relations"]=relations
    unknowns.extend(issues)
    backend,issues,backend_summary=_backend_relations(events,run,case_map,trace,verified_evidence_ids,request_valid,
                                                       backend_trace_authorized)
    result["runtime_relations"].extend(backend)
    result["backend_observation"]=backend_summary
    unknowns.extend(issues)
    if index.source_binding not in {"verified","unverified"} or run.get("source_binding") not in {None,index.source_binding}:
        unknowns.append("运行记录与快照的源码绑定状态不一致或明确不匹配；保留真实时序，不生成源码链接。")
        return result
    routes,issues=_python_routes(index)
    unknowns.extend(issues)
    if not index.coverage_complete:unknowns.extend(index.limitations[:20])
    if any(s.request_dynamic for s in index.symbols.values()):
        unknowns.append("源码存在动态请求路径/方法，未猜测静态匹配。")
    route_lookup=defaultdict(list)
    for route in routes:route_lookup[route.method].append(route)
    http_symbols=defaultdict(list);dom_symbols=defaultdict(list)
    for ref in index.symbols.values():
        if ref.parse_quality!="static":continue
        for literal in ref.request_literals:
            p=_path(literal.get("path"))
            if p and literal.get("method") in _METHODS:http_symbols[(literal["method"],p)].append((ref,literal))
        for target in ref.dom_targets_raw:
            if not isinstance(target,str) or target.startswith("route:"):continue
            dom_symbols[target].append(ref)
            for alias in index.aliases.get(target,set()):
                if alias!=target:dom_symbols[alias].append(ref)
    request_groups=_request_groups(events)
    req_starts={key:next((e for e in rows if e.get("kind") in _START and e["event_id"] in request_valid),None)
                for key,rows in request_groups.items()}
    links=[];seen=set()
    def add(event,ref,kind,basis,line,*,parametric=False,mount_known=True,ambiguous=False,target=None):
        if len(links)>=_MAX_LINKS:return
        if ref.parse_quality!="static" or (line is not None and not ref.start_line<=line<=ref.end_line):return
        if digest(index.snippet(ref))!=ref.snippet_hash:return
        key=(event["event_id"],ref.ref_id,kind,line)
        if key in seen:return
        seen.add(key)
        limits=["实际运行事件存在并已核验；源码匹配只是静态候选，不证明执行覆盖、后台函数调用或缺陷根因。"]
        if kind=="http_route_candidate":
            limits.append("HTTP 方法/路径与源码路由声明匹配，不证明实际服务注册或执行该函数。")
            if not mount_known:limits.append("该路由的完整运行挂载路径尚未核实。")
            if parametric:limits.append("按明确路径参数语法匹配；动态注册顺序未知。")
        elif kind=="http_request_literal_candidate":
            limits.append("JS/TS 请求路径字面量匹配，尚未获取实际发起调用栈。")
        else:limits.append("DOM 目标的静态绑定匹配；仅引用符号范围，不虚构具体绑定行，也不证明该符号/其他元素实际执行。")
        if ambiguous:limits.append("存在多个匹配位置，保留为歧义候选，不自动选择。")
        blocked=any(e.get("kind") in {"request_blocked","redirect_blocked"} for e in
                    request_groups.get((event["case_id"],event.get("request_id")),[]))
        if blocked:limits.append("该请求流程有拦截或重定向；不会把跳转目标认定为已经请求。")
        if index.source_binding!="verified":limits.append("服务源码版本未核实对应当前运行。")
        confidence=("unverified_source_candidate" if index.source_binding!="verified" else
                    "ambiguous_candidates" if ambiguous else "static_parameterized_candidate" if parametric else "static_exact_candidate")
        related=[]
        if target is not None:
            related=[cid for cid,c in case_map.items() if target in case_targets(c)]
        link={"link_id":stable_id("trace_link",index.project_id,index.revision,*key),"event_id":event["event_id"],
              "event_kind":event["kind"],"source_ref_id":ref.ref_id,"path":ref.path,"symbol":ref.symbol,
              "start_line":ref.start_line,"end_line":ref.end_line,"line":line,
              "line_kind":"static_declaration" if kind=="http_route_candidate" else "static_literal" if kind=="http_request_literal_candidate" else "symbol_range",
              "snippet_hash":ref.snippet_hash,
              "kind":kind,"basis":basis,"confidence":confidence,"limitations":limits,
              "case_id":event["case_id"],"case_version":event["case_version"],"step_id":event.get("step_id"),
              "assertion_id":event.get("assertion_id"),"seq":event["seq"],"request_id":event.get("request_id"),
              "source_binding":index.source_binding,"related_case_ids":sorted(set([event["case_id"],*related])),
              "evidence_ids":_event_evidence(event,verified_evidence_ids),"candidate_only":True,
              "runtime_observation_verified":True,"coverage_confirmed":False,"backend_execution":"unknown",
              "blocked_or_redirected":blocked,
              "feature_id":stable_id("runtime_feature",index.project_id,index.revision,target) if target is not None else None}
        links.append(link)
    unsupported_http=False;withheld=False;ambiguous=False
    for event in events:
        kind=event.get("kind")
        if kind in _HTTP:
            if event["event_id"] not in request_valid:continue
            path=_path(event.get("path"));method=event.get("method")
            if path is None or method not in _METHODS:
                withheld=True;continue
            start=req_starts.get((event["case_id"],event.get("request_id")))
            if start is None:continue
            # Explicit direct API steps never receive a JS-origin attribution.
            # Browser fetch/XHR starts or actual responses may match static
            # request literals, not arbitrary loaded script/document assets.
            if start.get("source")=="browser" and start.get("resource_type") in {"xhr","fetch"} and \
                    kind in {"request_start","upstream_response","request_response","request_finished","request_failed"}:
                candidates=http_symbols.get((method,path),[])
                multi=len({r.ref_id for r,_ in candidates})>1 or len(candidates)>1
                if multi:ambiguous=True
                for ref,literal in candidates[:_MAX_EVENT_CANDIDATES]:
                    add(event,ref,"http_request_literal_candidate","static_request_literal",literal["line"],ambiguous=multi,
                        target="route:"+method+":"+path)
                if not candidates:unsupported_http=True
                if len(candidates)>_MAX_EVENT_CANDIDATES:unknowns.append("单事件的静态请求候选已达预算。")
            if kind in {"upstream_start","upstream_response","api_request","api_response","request_response"}:
                # A browser response for a static asset is not evidence of a
                # target backend endpoint. Require service mode or an actual
                # upstream/direct API observation before linking routes.
                if kind=="request_response" and run.get("mode") not in {"service","combined"}:continue
                matches=[r for r in route_lookup.get(method,[]) if _matches(r.pattern,path)]
                multi=len({(r.ref_id,r.line,r.path) for r in matches})>1
                if multi:ambiguous=True
                for route in matches[:_MAX_EVENT_CANDIDATES]:
                    if route.ref_id not in index.symbols:continue
                    add(event,index.symbols[route.ref_id],"http_route_candidate","static_route_declaration",route.line,
                        parametric=any(t!="literal" for t,_ in route.pattern),mount_known=route.mounting_known,
                        ambiguous=multi,target="route:"+method+":"+path)
                if not matches:unsupported_http=True
                if len(matches)>_MAX_EVENT_CANDIDATES:unknowns.append("单事件的静态路由候选已达预算。")
        elif kind in _DOM:
            row=_event_observation(event,obs_map,verified_evidence_ids)
            if row is None:continue
            target=_target_id(event.get("_approved_target"))
            if target is None:
                if row.get("target") is not None:
                    unknowns.append("部分 DOM/断言使用非精确 test ID 定位或目标未核实，未猜测对应源码。")
                continue
            matches=list({r.ref_id:r for r in dom_symbols.get(target,[])}.values())
            # Avoid module-only proximity if there is a more specific actual
            # binding; never spread the event to other targets of a symbol.
            specific=[r for r in matches if r.symbol!="<module>"]
            matches=specific or matches
            if len(matches)>1:ambiguous=True
            for ref in matches[:_MAX_EVENT_CANDIDATES]:
                add(event,ref,"dom_binding_candidate","static_dom_binding",None,ambiguous=len(matches)>1,target=target)
            if not matches:unknowns.append("部分已批准 DOM 目标没有可核实的静态绑定。")
            if len(matches)>_MAX_EVENT_CANDIDATES:unknowns.append("单个 DOM 事件的候选已达预算。")
    if withheld:unknowns.append("部分运行路径被隐去、超出授权或编码不明确，未尝试静态关联。")
    if unsupported_http:unknowns.append("部分真实 HTTP 事件没有受支持的精确静态路由/请求字面量候选。")
    if ambiguous:unknowns.append("存在静态同路径/同目标的多符号候选，不能确定实际调用。")
    if len(links)>=_MAX_LINKS:unknowns.append("运行时源码链接达到预算；候选列表不完整。")
    result["links"]=links
    result["unknowns"]=list(dict.fromkeys(unknowns))[:80]
    return result
