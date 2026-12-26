"""Read-only, bounded source indexing for immutable project snapshots.

Never imports the inspected project. Python uses ast; JS/TS uses the platform's
already installed TypeScript compiler solely as a syntax parser (no project
configuration, plugins, type checker, dependency resolution or evaluation).
"""
from __future__ import annotations

import ast
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import subprocess
from threading import Lock
from typing import Any

MAX_SOURCE_FILES = 160
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 384 * 1024
MAX_SYMBOLS = 1200
MAX_CALLS = 6000
PARSER_VERSION = "source-index-v3-runtime-20261226"
_SOURCE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".html", ".htm", ".vue"}
_JS_EXTS = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}
_CACHE: OrderedDict[tuple, "SourceIndex"] = OrderedDict()
_CACHE_LOCK = Lock()


def digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def stable_id(prefix: str, *fields: Any) -> str:
    return prefix + "_" + digest(json.dumps(fields, ensure_ascii=False, sort_keys=True, default=str))[:32]


def safe_source_path(root: Path, name: str) -> Path:
    """Accept only listed canonical relative paths, without links or traversal."""
    if not isinstance(name, str) or not name or len(name) > 520 or "\\" in name or ":" in name:
        raise ValueError("not a canonical relative path")
    relative = PurePosixPath(name)
    if relative.is_absolute() or relative.as_posix() != name or any(p in {".", ".."} for p in relative.parts):
        raise ValueError("not a canonical relative path")
    root = root.resolve(strict=True)
    path = root
    for part in relative.parts:
        path = path / part
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("links cannot be indexed")
    if not path.resolve(strict=True).is_relative_to(root) or not path.is_file():
        raise ValueError("source path outside snapshot or not a file")
    return path


@dataclass
class Symbol:
    ref_id: str
    path: str
    symbol: str
    start_line: int
    end_line: int
    snippet_hash: str
    language: str
    local_name: str
    calls: list[dict] = field(default_factory=list)
    targets: set[str] = field(default_factory=set)
    exported: list[str] = field(default_factory=list)
    dynamic: bool = False
    parent: str | None = None
    parse_quality: str = "static"
    # Runtime cross-reference metadata remains separate from the original
    # call graph and never represents execution coverage.
    request_literals: list[dict] = field(default_factory=list)
    request_dynamic: bool = False
    dom_targets_raw: set[str] = field(default_factory=set)


@dataclass
class SourceIndex:
    project_id: str
    revision: str
    source_binding: str
    texts: dict[str, str]
    symbols: dict[str, Symbol]
    edges: list[dict]
    limitations: list[str]
    aliases: dict[str, set[str]]
    coverage_complete: bool

    def snippet(self, ref: Symbol) -> str:
        return "\n".join(self.texts[ref.path].splitlines()[ref.start_line - 1:ref.end_line])


class _Markup(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.aliases: dict[str, set[str]] = defaultdict(set)
        self.scripts: list[tuple[str, bool]] = []
        self.handlers: list[tuple[str, str, int]] = []
        self.page_targets: set[str] = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        test_id, element_id = attrs.get("data-testid"), attrs.get("id")
        targets = {value for value in (test_id, element_id) if isinstance(value, str) and len(value) <= 180}
        for target in targets:
            self.aliases[target].update(targets)
        self.page_targets.update(targets)
        if tag == "script" and isinstance(attrs.get("src"), str):
            self.scripts.append((attrs["src"], attrs.get("type") == "module"))
        for key, val in attrs.items():
            if key.startswith("on") and isinstance(val, str):
                match = re.fullmatch(r"\s*(?:return\s+)?([\w$]+)\s*\([^;]*\)\s*;?\s*", val)
                if match:
                    self.handlers.extend((target, match[1], self.getpos()[0]) for target in targets)

    handle_startendtag = handle_starttag


def _target_from_selector(value: str) -> str | None:
    if re.fullmatch(r"#[A-Za-z0-9_.:\-\u0080-\uffff]+", value):
        return value[1:]
    m = re.fullmatch(r'\[\s*data-testid\s*=\s*["\']?([^"\'\]\s]+)["\']?\s*\]', value)
    return m[1] if m else None


def _dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return base + "." + node.attr if base else None
    return None


def _scan_python(path: str, text: str) -> dict:
    try:
        tree = ast.parse(text, filename=path)
    except (SyntaxError, ValueError, RecursionError):
        return {"symbols": [], "imports": [], "warnings": ["Python 语法无法解析：" + path]}
    rows = [{"name": "<module>", "local_name": "<module>", "start": 1,
             "end": max(1, len(text.splitlines())), "calls": [], "targets": [], "exported": [], "parent": None}]
    imports: list[dict] = []
    warnings: list[str] = []
    visit_count = 0
    call_count = 0

    def visit(node, current: dict, prefix: str = ""):
        nonlocal visit_count, call_count
        visit_count += 1
        if visit_count > 120000 or len(rows) >= MAX_SYMBOLS:
            if "Python 语法索引达到节点或符号预算。" not in warnings:
                warnings.append("Python 语法索引达到节点或符号预算。")
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = prefix + node.name
            decorators = [getattr(dec, "lineno", node.lineno) for dec in node.decorator_list]
            row = {"name": name, "local_name": node.name,
                   "start": min([node.lineno, *decorators]), "end": node.end_lineno or node.lineno,
                   "calls": [], "targets": [], "exported": [node.name] if not prefix else [], "parent": current["name"]}
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr.lower() in {
                    "get", "post", "put", "patch", "delete", "head", "options", "websocket"
                } and dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    row["targets"].append("route:" + dec.func.attr.upper() + ":" + dec.args[0].value)
            rows.append(row)
            for child in node.body:
                visit(child, row, name + ".")
            return
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                visit(child, current, prefix + node.name + ".")
            return
        if isinstance(node, ast.ImportFrom):
            spec = "." * node.level + (node.module or "")
            imports.extend({"local": a.asname or a.name, "imported": a.name,
                            "spec": spec, "python": True} for a in node.names if a.name != "*")
            if any(a.name == "*" for a in node.names):
                warnings.append("通配符导入解析不完整：" + path)
        elif isinstance(node, ast.Import):
            imports.extend({"local": a.asname or a.name.split(".")[0], "imported": "*",
                            "spec": a.name, "python": True} for a in node.names)
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name:
                call_count += 1
                if call_count <= MAX_CALLS:
                    current["calls"].append({"name": name, "line": node.lineno})
                elif "Python 调用索引达到调用预算。" not in warnings:
                    warnings.append("Python 调用索引达到调用预算。")
            else:
                current["dynamic"] = True
        for child in ast.iter_child_nodes(node):
            visit(child, current, prefix)

    try:
        visit(tree, rows[0])
    except RecursionError:
        warnings.append("Python 语法索引深度超限。")
    return {"symbols": rows, "imports": imports, "warnings": warnings}


# Fixed script; only ts.createSourceFile parses JSON-supplied source text.
# The compiler path is selected from ShipReady's own installed dependencies.
_TS_SCAN = r"""
const fs = require('fs');
const ts = require(process.argv[1]);
const inputs = JSON.parse(fs.readFileSync(0, 'utf8'));
const result = [];
let remainingSymbols = 1200, remainingCalls = 6000, remainingNodes = 360000, remainingRequests = 1200;
for (const input of inputs) {
  const kind = input.ext === '.tsx' ? ts.ScriptKind.TSX : input.ext === '.jsx' ? ts.ScriptKind.JSX :
    input.ext === '.ts' ? ts.ScriptKind.TS : ts.ScriptKind.JS;
  const sf = ts.createSourceFile(input.path, input.text, ts.ScriptTarget.Latest, true, kind);
  const line = pos => sf.getLineAndCharacterOfPosition(Math.min(Math.max(pos,0), sf.end)).line + 1 + input.offset;
  const rows = [{name:'<module>', local_name:'<module>', start:1+input.offset,
    end:line(Math.max(0,sf.end-1)),calls:[],targets:[],exported:[],parent:null}];
  const imports = [], explicitExports = [], warnings = [];
  const warn = msg => { if(!warnings.includes(msg)) warnings.push(msg); };
  const pushTarget = (row,t) => {
    if(t && !row.targets.includes(t)) {
      if(row.targets.length < 300) row.targets.push(t);
      else warn('DOM 目标索引预算超限');
    }
  };
  if(--remainingSymbols < 0 || remainingNodes<=0) {
    result.push({key:input.key,symbols:[],imports:[],warnings:['全局语法索引预算超限']});
    continue;
  }
  const aliases = new Map(), ambiguous = new Set();
  const modifiers = n => n.modifiers || [];
  const has = (n,k) => modifiers(n).some(m=>m.kind===k);
  const nameOf = n => {
    if (!n) return null;
    if (ts.isIdentifier(n) || n.kind===ts.SyntaxKind.ThisKeyword || n.kind===ts.SyntaxKind.SuperKeyword) return n.getText(sf);
    if (ts.isPropertyAccessExpression(n)) { const x=nameOf(n.expression); return x ? x+'.'+n.name.text : null; }
    return null;
  };
  const literal = n => n && (ts.isStringLiteralLike(n)) ? n.text : null;
  const methods = new Set(['GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS']);
  // Only a literal absolute path, or a literal prefix ending before a dynamic
  // query, is a static path. Dynamic path segments are never guessed.
  const urlPath = n => {
    let v=literal(n), queryDynamic=false;
    if(v===null && n && ts.isTemplateExpression(n) && n.head.text.includes('?')) {v=n.head.text;queryDynamic=true;}
    if(v===null && n && ts.isBinaryExpression(n) && n.operatorToken.kind===ts.SyntaxKind.PlusToken) {
      let first=n;
      while(ts.isBinaryExpression(first)&&first.operatorToken.kind===ts.SyntaxKind.PlusToken)first=first.left;
      let head=literal(first);
      if(head!==null&&head.includes('?')){v=head;queryDynamic=true;}
    }
    if(v===null||v.length>1000||!v.startsWith('/')||v.startsWith('//')||v.includes('\\'))return null;
    const path=v.split(/[?#]/,1)[0];
    return path&&path.length<=520?{path,query_dynamic:queryDynamic}:null;
  };
  const options = n => {
    if(!n)return {method:'GET'};
    if(!ts.isObjectLiteralExpression(n))return null;
    let method='GET', seen=false;
    for(const p of n.properties){
      if(!ts.isPropertyAssignment(p)||(!ts.isIdentifier(p.name)&&!ts.isStringLiteralLike(p.name)))return null;
      const name=p.name.text;
      if(name==='method'){
        if(seen)return null;seen=true;
        const v=literal(p.initializer);
        if(v===null||!methods.has(v.toUpperCase()))return null;
        method=v.toUpperCase();
      }
    }
    return {method};
  };
  const httpLiteral = n => {
    if(!ts.isCallExpression(n))return null;
    const fn=nameOf(n.expression)||'';
    if(['fetch','window.fetch','globalThis.fetch'].includes(fn)){
      const path=urlPath(n.arguments[0]), opt=options(n.arguments[1]);
      return {recognized:true,record:path&&opt?{...path,...opt,client:'fetch',line:line(n.getStart(sf))}:null};
    }
    const m=fn.match(/^axios\.(get|head|post|put|patch|delete|options)$/);
    if(m){const path=urlPath(n.arguments[0]);return {recognized:true,record:path?{...path,method:m[1].toUpperCase(),client:'axios',line:line(n.getStart(sf))}:null};}
    return null;
  };
  const target = n => {
    if (!n || !ts.isCallExpression(n)) return null;
    const fn=nameOf(n.expression)||'', v=literal(n.arguments[0]);
    if (v===null || v.length>180) return null;
    if (fn.endsWith('.getElementById') || fn.endsWith('.getByTestId')) return v;
    if (fn.endsWith('.querySelector') || fn.endsWith('.querySelectorAll')) {
      const m=v.match(/^#([\w.:\-\u0080-\uffff]+)$/) || v.match(/^\[\s*data-testid\s*=\s*["']?([^"'\]\s]+)["']?\s*\]$/);
      return m ? m[1] : null;
    }
    return null;
  };
  const addAlias = (k,v) => {
    if (!k || !v) return;
    if(aliases.size >= 600 && !aliases.has(k)) { warn('DOM 别名索引预算超限'); return; }
    if (aliases.has(k) && aliases.get(k)!==v) { ambiguous.add(k); aliases.delete(k); }
    else if (!ambiguous.has(k)) aliases.set(k,v);
  };
  function pre(n) {
    if(--remainingNodes < 0) { warn('语法节点预算超限'); return; }
    if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name)) {
      addAlias(n.name.text,target(n.initializer));
      if(n.initializer && ts.isObjectLiteralExpression(n.initializer)) {
        for(const p of n.initializer.properties) if(ts.isPropertyAssignment(p)) addAlias(n.name.text+'.'+p.name.getText(sf),target(p.initializer));
      }
    }
    ts.forEachChild(n,pre);
  }
  pre(sf);
  function visit(n,current,prefix) {
    if(--remainingNodes < 0) { warn('语法节点预算超限'); return; }
    if (ts.isImportDeclaration(n) && ts.isStringLiteralLike(n.moduleSpecifier)) {
      const spec=n.moduleSpecifier.text, c=n.importClause;
      if(c) {
        if(c.name) imports.push({local:c.name.text,imported:'default',spec});
        if(c.namedBindings && ts.isNamespaceImport(c.namedBindings)) imports.push({local:c.namedBindings.name.text,imported:'*',spec});
        if(c.namedBindings && ts.isNamedImports(c.namedBindings)) for(const e of c.namedBindings.elements)
          imports.push({local:e.name.text,imported:(e.propertyName||e.name).text,spec});
      }
    }
    if(ts.isExportDeclaration(n) && n.exportClause && ts.isNamedExports(n.exportClause)) {
      for(const e of n.exportClause.elements) {
        if(!n.moduleSpecifier) explicitExports.push({local:(e.propertyName||e.name).text,as:e.name.text});
        else warnings.push('无法解析重复导出链');
      }
    }
    if(ts.isExportAssignment(n) && ts.isIdentifier(n.expression)) explicitExports.push({local:n.expression.text,as:'default'});
    if (ts.isClassDeclaration(n) || ts.isClassExpression(n)) {
      const c=n.name ? n.name.text : 'class@'+line(n.getStart(sf));
      ts.forEachChild(n,x=>visit(x,current,prefix+c+'.')); return;
    }
    const isFn=ts.isFunctionDeclaration(n)||ts.isFunctionExpression(n)||ts.isArrowFunction(n)||ts.isMethodDeclaration(n)||
      ts.isGetAccessorDeclaration(n)||ts.isSetAccessorDeclaration(n)||ts.isConstructorDeclaration(n);
    if(isFn && n.body) {
      if(--remainingSymbols < 0) { warn('符号预算超限'); return; }
      let local=n.name&&n.name.getText(sf);
      if((ts.isArrowFunction(n)||ts.isFunctionExpression(n)) && n.parent && (ts.isVariableDeclaration(n.parent)||ts.isPropertyAssignment(n.parent))) local=n.parent.name.getText(sf);
      if(ts.isConstructorDeclaration(n)) local='constructor';
      if(!local) local='callback@'+line(n.getStart(sf));
      let startNode=n, exportNode=n;
      if(n.parent && ts.isVariableDeclaration(n.parent)) {
        startNode=n.parent; exportNode=n.parent.parent && n.parent.parent.parent || n;
      }
      const row={name:prefix+local,local_name:local,start:line(startNode.getStart(sf)),end:line(Math.max(startNode.getStart(sf),n.end-1)),
        calls:[],targets:[],exported:[],parent:current.name};
      if(has(exportNode,ts.SyntaxKind.ExportKeyword)) row.exported.push(has(exportNode,ts.SyntaxKind.DefaultKeyword)?'default':local);
      rows.push(row); visit(n.body,row,prefix+local+'.'); return;
    }
    if(ts.isCallExpression(n) || ts.isNewExpression(n)) {
      const fn=nameOf(n.expression);
      if(fn) {
        if(--remainingCalls >= 0) current.calls.push({name:fn,line:line(n.getStart(sf))});
        else warn('调用边预算超限');
      } else current.dynamic=true;
      pushTarget(current,target(n));
      const http=httpLiteral(n);
      if(http){
        if(http.record && remainingRequests>0){remainingRequests--; (current.request_literals??=[]).push(http.record);}
        else {current.request_dynamic=true;if(http.record)warn('静态请求字面量预算超限');}
      }
    }
    if(ts.isIdentifier(n)||ts.isPropertyAccessExpression(n)) {
      const key=nameOf(n); if(key && aliases.has(key)) pushTarget(current,aliases.get(key));
    }
    if(ts.isElementAccessExpression(n)&&!literal(n.argumentExpression)) current.dynamic=true;
    ts.forEachChild(n,x=>visit(x,current,prefix));
  }
  visit(sf,rows[0],'');
  for(const e of explicitExports) for(const row of rows) if(row.name===e.local) row.exported.push(e.as);
  if(sf.parseDiagnostics.length) warnings.push('TypeScript parser reported syntax errors（语法错误）');
  if(ambiguous.size) warnings.push('DOM 别名存在歧义，已省略');
  if(imports.length>1200) warn('导入绑定预算超限');
  result.push({key:input.key,symbols:rows,imports:imports.slice(0,1200),warnings});
}
process.stdout.write(JSON.stringify(result));
"""


def _scan_js(items: list[dict]) -> tuple[dict[str, dict], list[str]]:
    if not items:
        return {}, []
    node = shutil.which("node")
    compiler = Path(__file__).resolve().parent.parent / "frontend" / "node_modules" / "typescript" / "lib" / "typescript.js"
    if not node or not compiler.is_file():
        return {}, ["本机未找到平台已安装的 TypeScript 解析器，JS/TS 符号和调用图未验证。"]
    # Drop Node preload/plugin environment variables; no cwd or project config supplied.
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "LANG"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    try:
        result = subprocess.run([node, "-e", _TS_SCAN, str(compiler)], input=json.dumps(items, ensure_ascii=False).encode("utf-8"),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, env=env, cwd=compiler.parent,
                                check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if len(result.stdout) > 12 * 1024 * 1024:
            raise ValueError("parser output exceeded budget")
        data = json.loads(result.stdout)
        return {row["key"]: row for row in data}, []
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return {}, ["TypeScript 语法解析器不可用或达到预算，已省略 JS/TS 调用图。"]



def _module_candidates(path: str, spec: str, is_python: bool, names: set[str]) -> list[str]:
    if not spec or len(spec) > 320 or "\\" in spec or ":" in spec or "\x00" in spec:
        return []
    dirname = posixpath.dirname(path)
    if is_python:
        leading = len(spec) - len(spec.lstrip("."))
        module = spec[leading:].replace(".", "/")
        directory = dirname
        for _ in range(max(0, leading - 1)):
            directory = posixpath.dirname(directory)
        base = posixpath.join(directory if leading else "", module)
        candidates = [base + ".py", posixpath.join(base, "__init__.py")]
        # \`import pkg.mod\` and src-layout packages are only resolved if unique.
        if not leading:
            candidates += [name for name in names if name.endswith("/" + base + ".py")]
    else:
        if not spec.startswith((".", "/")) or spec.startswith("//") or "?" in spec or "#" in spec:
            return []
        base = posixpath.normpath(spec.lstrip("/") if spec.startswith("/") else posixpath.join(dirname, spec))
        candidates = [base] + [base + ext for ext in sorted(_JS_EXTS)] + [posixpath.join(base, "index" + ext) for ext in sorted(_JS_EXTS)]
        # TS projects often use .js import specifiers for .ts source.
        suffix = PurePosixPath(base).suffix
        if suffix in {".js", ".mjs", ".cjs"}:
            candidates += [base[:-len(suffix)] + ext for ext in (".ts", ".tsx")]
    found = sorted(set(candidates) & names)
    return found


def _files_from_manifest(root: Path, manifest: dict) -> tuple[dict[str, str], list[str], tuple]:
    texts: dict[str, str] = {}
    warnings: list[str] = []
    fingerprint = []
    total = 0
    seen: set[str] = set()
    file_rows = manifest.get("files", [])
    if not isinstance(file_rows, list):
        return {}, ["缺少源码清单。"], ()
    for row in sorted((r for r in file_rows if isinstance(r, dict)), key=lambda r: str(r.get("path", ""))):
        name = row.get("path")
        if not isinstance(name, str):
            warnings.append("源码清单路径无效，已省略。")
            continue
        if PurePosixPath(name).suffix.lower() not in _SOURCE_EXTS:
            continue
        expected = row.get("sha256")
        size = row.get("size")
        if name in seen:
            warnings.append("源码清单路径重复：" + name)
            continue
        seen.add(name)
        if len(texts) >= MAX_SOURCE_FILES or total >= MAX_SOURCE_BYTES:
            warnings.append("源码索引超过文件数或字节预算，覆盖不完整。")
            break
        if not isinstance(size, int) or size < 0 or size > MAX_FILE_BYTES or size + total > MAX_SOURCE_BYTES:
            warnings.append("源码文件超过索引字节预算：" + name)
            continue
        if not isinstance(expected, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
            warnings.append("源码清单缺少 SHA-256：" + name)
            continue
        try:
            path = safe_source_path(root, name)
            with path.open("rb") as fh:
                content = fh.read(size + 1)
            if len(content) != size or sha256(content).hexdigest() != expected.lower():
                warnings.append("快照摘要不匹配：" + name)
                continue
            text = content.decode("utf-8-sig", errors="strict")
        except (OSError, ValueError, UnicodeError):
            warnings.append("无法安全读取 UTF-8 源码：" + name)
            continue
        total += len(content)
        texts[name] = text
        fingerprint.append((name, expected.lower(), len(content)))
    return texts, list(dict.fromkeys(warnings)), tuple(fingerprint)


def _make_symbol(project_id: str, revision: str, path: str, text: str, row: dict, language: str) -> Symbol | None:
    lines = text.splitlines()
    start, end = row.get("start"), row.get("end")
    if not isinstance(start, int) or not isinstance(end, int) or not 1 <= start <= end <= len(lines):
        return None
    snippet = "\n".join(lines[start - 1:end])
    name = row.get("name")
    if not isinstance(name, str) or not name or len(name) > 240:
        return None
    h = digest(snippet)
    return Symbol(stable_id("src", project_id, revision, path, name, start, end, h), path, name, start, end, h, language,
                  str(row.get("local_name") or name), list(row.get("calls") or [])[:MAX_CALLS], set(row.get("targets") or []),
                  list(dict.fromkeys(row.get("exported") or [])), bool(row.get("dynamic")), row.get("parent"),
                  str(row.get("parse_quality") or "static"), list(row.get("request_literals") or [])[:120],
                  bool(row.get("request_dynamic")), set(row.get("targets") or []))


def build_source_index(root: Path, manifest: dict) -> SourceIndex:
    """Verify immutable bytes then build/cache parser output scoped to snapshot."""
    project_id, revision = str(manifest["project_id"]), str(manifest["revision"])
    binding = str(manifest.get("source_binding", "unverified"))
    root = Path(root)
    texts, warnings, fingerprint = _files_from_manifest(root, manifest)
    try:
        parser_stamp = (Path(__file__).resolve().parent.parent / "frontend/node_modules/typescript/lib/typescript.js").stat().st_mtime_ns
    except OSError:
        parser_stamp = None
    key = (str(root.resolve()), project_id, revision, binding, PARSER_VERSION, parser_stamp, fingerprint, tuple(warnings))
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            return cached

    records: list[tuple[str, str, dict]] = []
    js: list[dict] = []
    markup: dict[str, _Markup] = {}
    aliases: dict[str, set[str]] = defaultdict(set)
    for name, txt in texts.items():
        ext = PurePosixPath(name).suffix.lower()
        if not txt.strip():
            continue
        if ext == ".py":
            records.append((name, "python", _scan_python(name, txt)))
        elif ext in _JS_EXTS:
            if ext in {".jsx", ".tsx"}:
                warnings.append("JSX/TSX 符号已尽可能索引，但组件模板及运行绑定覆盖不完整：" + name)
            if any(part in {"dist", "build"} for part in PurePosixPath(name).parts[:-1]):
                warnings.append("构建产物仅引用当前快照中的文件行号；未核实原始 source map：" + name)
            if max(map(len, txt.splitlines() or [""])) > 16000:
                warnings.append("压缩或生成文件未进行精确索引（缺少已核实的 source map）：" + name)
                continue
            js.append({"key": name, "path": name, "ext": ext, "text": txt, "offset": 0})
        elif ext in {".html", ".htm", ".vue"}:
            html = _Markup()
            try:
                html.feed(txt)
            except (ValueError, RecursionError):
                warnings.append("HTML 绑定无法解析：" + name)
            markup[name] = html
            for target, equivalent in html.aliases.items():
                aliases[target].update(equivalent)
            if ext == ".vue":
                warnings.append("已尽可能索引 Vue script 块，但 SFC 模板与编译 source map 覆盖不完整：" + name)
            for number, match in enumerate(re.finditer(r"(?is)<script\b([^>]*)>(.*?)</script\s*>", txt)):
                attrs, script = match.groups()
                if re.search(r"\bsrc\s*=", attrs, flags=re.I) or not script.strip():
                    continue
                type_match = re.search(r'\btype\s*=\s*["\']([^"\']+)["\']', attrs, flags=re.I)
                if type_match and type_match[1].lower() not in {"module", "text/javascript", "application/javascript"}:
                    continue
                lang = ".ts" if re.search(r'\blang\s*=\s*["\']ts["\']', attrs, flags=re.I) else ".js"
                js.append({"key": name + "::" + str(number), "path": name, "ext": lang, "text": script,
                           "offset": txt[:match.start(2)].count("\n")})

    parse_js, js_warnings = _scan_js(js)
    warnings.extend(js_warnings)
    for item in js:
        if item["key"] in parse_js:
            record = parse_js[item["key"]]
            records.append((item["path"], "typescript" if item["ext"] in {".ts", ".tsx"} else "javascript", record))

    symbols: dict[str, Symbol] = {}
    imports_by_file: dict[str, list[dict]] = defaultdict(list)
    call_budget = MAX_CALLS
    for path, language, record in records:
        parse_bad = any("syntax" in str(w).lower() for w in record.get("warnings", []))
        for warning in record.get("warnings", []):
            warnings.append(path + ": " + str(warning))
        imports_by_file[path].extend(record.get("imports", []))
        for row in record.get("symbols", []):
            if len(symbols) >= MAX_SYMBOLS:
                warnings.append("源码索引符号预算超限。")
                break
            if parse_bad:
                row["parse_quality"] = "heuristic"
            symbol = _make_symbol(project_id, revision, path, texts[path], row, language)
            if symbol is None:
                continue
            if len(symbol.calls) > call_budget:
                symbol.calls = symbol.calls[:max(call_budget, 0)]
                warnings.append("源码调用边索引预算超限。")
            call_budget -= len(symbol.calls)
            symbols[symbol.ref_id] = symbol

    # Classic scripts in the same HTML document can share the global namespace.
    # ES modules cannot; imported names are resolved only via explicit imports.
    script_peers: dict[str, set[str]] = defaultdict(set)
    for page, html in markup.items():
        global_scripts = {page}
        for spec, module in html.scripts:
            if not module:
                matches = _module_candidates(page, spec if spec.startswith((".", "/")) else "./" + spec, False, set(texts))
                if len(matches) == 1:
                    global_scripts.add(matches[0])
        for path in global_scripts:
            script_peers[path].update(global_scripts - {path})
        # A simple explicit inline handler names the target binding; do not parse/evaluate arbitrary expressions.
        for target, fn, _line in html.handlers:
            matches = [s for s in symbols.values() if s.path in global_scripts and s.symbol == fn]
            if len(matches) == 1:
                matches[0].targets.add(target)
                matches[0].dom_targets_raw.add(target)
            elif matches:
                warnings.append("HTML 事件处理符号绑定存在歧义：" + page)

    by_path: dict[str, list[Symbol]] = defaultdict(list)
    for symbol in symbols.values():
        by_path[symbol.path].append(symbol)
        all_targets = set(symbol.targets)
        for target in tuple(all_targets):
            all_targets.update(aliases.get(target, set()))
        symbol.targets = all_targets

    def resolve(caller: Symbol, name: str) -> tuple[Symbol | None, str]:
        if not isinstance(name, str):
            return None, "direct_call"
        parts = name.split(".")
        candidates: list[Symbol] = []
        same = by_path[caller.path]
        if len(parts) == 2 and parts[0] in {"this", "self", "cls"}:
            prefix = caller.symbol.rsplit(".", 1)[0] if "." in caller.symbol else ""
            candidates = [s for s in same if s.symbol == prefix + "." + parts[1]]
        elif len(parts) == 1:
            candidates = [s for s in same if s.symbol == name or (s.local_name == name and s.parent in {caller.symbol, caller.parent})]
        if len(candidates) == 1:
            return candidates[0], "direct_call"
        if len(candidates) > 1:
            return None, "ambiguous"
        imp = [i for i in imports_by_file[caller.path] if i.get("local") == parts[0]]
        if imp:
            found: list[Symbol] = []
            for binding in imp:
                modules = _module_candidates(caller.path, binding["spec"], bool(binding.get("python")), set(by_path))
                if len(modules) != 1:
                    continue
                imported = binding["imported"]
                if imported == "*" and len(parts) > 1:
                    imported = ".".join(parts[1:])
                elif len(parts) > 1:
                    continue
                found.extend(s for s in by_path[modules[0]]
                             if imported in s.exported or (binding.get("python") and s.symbol == imported))
            distinct = list({s.ref_id: s for s in found}.values())
            return (distinct[0], "import_call") if len(distinct) == 1 else (None, "ambiguous" if distinct else "unresolved_import")
        if len(parts) == 1:
            candidates = [s for peer in script_peers[caller.path] for s in by_path[peer] if s.symbol == name]
            if len(candidates) == 1:
                return candidates[0], "global_script_call"
            if len(candidates) > 1:
                return None, "ambiguous"
        return None, "unresolved"

    edges = []
    seen_edges: set[tuple] = set()
    for caller in symbols.values():
        if caller.parse_quality != "static":
            continue
        for call in caller.calls:
            callee, relation = resolve(caller, call.get("name", ""))
            if callee is None:
                if relation in {"ambiguous", "unresolved_import"}:
                    caller.dynamic = True
                continue
            if callee.parse_quality != "static":
                continue
            key_edge = (caller.ref_id, callee.ref_id, call.get("line"), relation)
            if key_edge in seen_edges:
                continue
            seen_edges.add(key_edge)
            edges.append({"edge_id": stable_id("edge", project_id, revision, *key_edge),
                          "from_ref_id": caller.ref_id, "to_ref_id": callee.ref_id,
                          "from_symbol": caller.symbol, "to_symbol": callee.symbol,
                          "relation": relation, "basis": "static", "path": caller.path, "line": call.get("line")})
    result = SourceIndex(project_id, revision, binding, texts, symbols, edges, list(dict.fromkeys(warnings)), dict(aliases), not warnings)
    with _CACHE_LOCK:
        _CACHE[key] = result
        _CACHE.move_to_end(key)
        while len(_CACHE) > 6:
            _CACHE.popitem(last=False)
    return result


def source_ref(index: SourceIndex, symbol: Symbol, *, reason: str, evidence_ids: list[str] | None = None,
               case_ids: list[str] | None = None, basis: str = "static", kind: str = "candidate") -> dict:
    return {"ref_id": symbol.ref_id, "project_id": index.project_id, "revision": index.revision,
            "path": symbol.path, "symbol": symbol.symbol, "start_line": symbol.start_line, "end_line": symbol.end_line,
            "snippet_hash": symbol.snippet_hash, "reason": reason, "evidence_ids": list(dict.fromkeys(evidence_ids or [])),
            "case_ids": list(dict.fromkeys(case_ids or [])), "kind": kind,
            "basis": basis if symbol.parse_quality == "static" else "heuristic", "candidate_only": True}
