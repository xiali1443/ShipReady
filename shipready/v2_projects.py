"""Local v2 project registration, immutable multi-file snapshots, and target policy.

Only operator-provided bytes are imported. Nothing in a snapshot is executed
during import, and no API accepts a host filesystem path.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import mimetypes
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
import zipfile
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .v2_common import connect, data_dir, error, new_id, utc_now

router = APIRouter()

MAX_FILES = 2_000
MAX_ENTRIES = 10_000
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ZIP_BYTES = 24 * 1024 * 1024
MAX_BODY_BYTES = 96 * 1024 * 1024
MAX_PROJECTS = 200
MAX_REVISIONS = 100
MAX_SOURCE_BYTES = 1024 * 1024
_CHUNK = 64 * 1024
_DEVICES = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)
_ID = re.compile(r"(?:project|rev)_[0-9a-f]{32}$")
_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    ".cache", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".idea", ".vscode", ".ssh", ".aws", ".pytest", ".next", ".nuxt", ".credentials",
}
_SKIP_NAMES = {
    ".npmrc", ".netrc", ".pypirc", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials.json", "secrets.json", "secrets.yaml", "secrets.yml",
    "service-account.json", "service_account.json", "desktop.ini", "thumbs.db",
}
_SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".kdbx"}
_ALLOWED_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml", ".wasm": "application/wasm",
}

Mode = Literal["source", "static", "service", "combined"]


class FileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=600)
    content: str | None = None
    content_base64: str | None = None

    @model_validator(mode="after")
    def exactly_one_content(self) -> FileInput:
        if (self.content is None) == (self.content_base64 is None):
            raise ValueError("Supply exactly one file content field")
        return self


class ServiceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    base_url: str = Field(min_length=1, max_length=300)
    path_prefix: str = Field(default="/", min_length=1, max_length=300)
    allowed_methods: list[str] = Field(default_factory=lambda: ["GET", "HEAD"], min_length=1, max_length=7)
    authorized: bool
    backend_trace_authorized: bool = False


class ImportInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str | None = Field(default=None, max_length=100)
    mode: Mode = "static"
    entry: str | None = Field(default=None, max_length=600)
    files: list[FileInput] | None = Field(default=None, max_length=MAX_ENTRIES)
    zip_base64: str | None = None
    service: ServiceInput | None = None
    parent_revision: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def mutually_exclusive(self) -> ImportInput:
        if self.files is not None and self.zip_base64 is not None:
            raise ValueError("Supply folder files or ZIP, not both")
        if self.mode in {"service", "combined"} and self.service is None:
            raise ValueError("Service registration is required for this mode")
        if self.service is not None and self.mode not in {"service", "combined"}:
            raise ValueError("Service registration requires service or combined mode")
        if self.mode == "service" and (self.files or self.zip_base64 is not None):
            raise ValueError("Use combined mode to register both source and service")
        if self.mode != "service" and self.files is None and self.zip_base64 is None:
            raise ValueError("Supply folder files or ZIP")
        return self


def _normalize_path(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 600:
        error(422, "INVALID_PATH", "File path must be a nonempty relative path", "path")
    if value.startswith("/") or "\\" in value or any(unicodedata.category(c) in {"Cc", "Cs", "Cf"} for c in value):
        error(422, "INVALID_PATH", "Absolute paths, backslashes, or control characters are forbidden", "path")
    value = unicodedata.normalize("NFC", value)
    parts = value.split("/")
    if len(parts) > 40 or any(
        not part or part in {".", ".."} or part[0] == " " or part[-1] in {".", " "}
        or len(part.encode("utf-8")) > 255 or any(c in '<>:"|?*' for c in part)
        or _DEVICES.fullmatch(part.split(".", 1)[0].rstrip(" ."))
        for part in parts
    ):
        error(422, "INVALID_PATH", "Unsafe or nonportable relative path", "path")
    return "/".join(parts)


def _ignore_reason(path: str) -> str | None:
    parts = [part.casefold() for part in path.split("/")]
    filename = parts[-1]
    if any(part in _SKIP_DIRS for part in parts):
        return "DEPENDENCY_CACHE_OR_PRIVATE_DIRECTORY"
    if (
        any(part in _SKIP_NAMES or part.startswith(".env") or part.startswith(".secrets") for part in parts)
        or any(Path(part).suffix in _SECRET_SUFFIXES for part in parts)
    ):
        return "SENSITIVE_FILE"
    if filename.endswith((".pyc", ".pyo")) or filename == ".ds_store":
        return "GENERATED_CACHE"
    return None


class _Paths:
    """Reject file/dir ambiguity, casefold collisions and duplicate declarations."""
    def __init__(self) -> None:
        self.nodes: dict[str, tuple[str, str]] = {}
        self.explicit: set[str] = set()

    def add(self, raw: str, directory: bool = False) -> str:
        path = _normalize_path(raw)
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            candidate = "/".join(parts[:i])
            key = candidate.casefold()
            kind = "dir" if i != len(parts) or directory else "file"
            previous = self.nodes.get(key)
            if previous is not None and previous != (candidate, kind):
                error(422, "PATH_CONFLICT", "Paths conflict by spelling, case, or file/directory type", "files")
            if i == len(parts):
                if key in self.explicit:
                    error(422, "DUPLICATE_PATH", "A path has been included more than once", "files")
                self.explicit.add(key)
            self.nodes[key] = (candidate, kind)
        return path


def _base64_bytes(value: str, max_size: int, field: str) -> bytes:
    if len(value) > ((max_size + 2) // 3) * 4:
        error(413, "IMPORT_LIMIT", "Encoded upload exceeds the size limit", field)
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        error(422, "INVALID_BASE64", "Upload content is not valid base64", field)
    if len(raw) > max_size:
        error(413, "IMPORT_LIMIT", "Decoded upload exceeds the size limit", field)
    return raw


class _Stage:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.paths = _Paths()
        self.files: list[dict[str, Any]] = []
        self.ignored: list[dict[str, str]] = []
        self.total_bytes = 0

    def add(self, path: str, stream: Any) -> None:
        if len(self.files) >= MAX_FILES:
            error(413, "IMPORT_LIMIT", "Too many snapshot files", "files")
        target = self.directory.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        checksum = hashlib.sha256()
        size = 0
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(target, flags, 0o600)
        with os.fdopen(fd, "wb") as out:
            while chunk := stream.read(_CHUNK):
                size += len(chunk)
                self.total_bytes += len(chunk)
                if size > MAX_FILE_BYTES or self.total_bytes > MAX_TOTAL_BYTES:
                    error(413, "IMPORT_LIMIT", "Actual extracted file or total size exceeds the limit", "files")
                checksum.update(chunk)
                out.write(chunk)
        self.files.append({"path": path, "size": size, "sha256": checksum.hexdigest()})

    def folder(self, files: list[FileInput]) -> None:
        if len(files) > MAX_ENTRIES:
            error(413, "IMPORT_LIMIT", "Too many uploaded entries", "files")
        for item in files:
            path = self.paths.add(item.path)
            reason = _ignore_reason(path)
            if reason:
                self.ignored.append({"path": path, "reason": reason})
                continue
            if item.content is not None:
                try:
                    raw = item.content.encode("utf-8")
                except UnicodeEncodeError:
                    error(422, "INVALID_TEXT", "File text is not valid Unicode", "files")
                if len(raw) > MAX_FILE_BYTES:
                    error(413, "IMPORT_LIMIT", "File exceeds the size limit", "files")
            else:
                raw = _base64_bytes(item.content_base64 or "", MAX_FILE_BYTES, "files")
            self.add(path, io.BytesIO(raw))

    def archive(self, encoded: str) -> None:
        raw = _base64_bytes(encoded, MAX_ZIP_BYTES, "zip_base64")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_ENTRIES:
                    error(413, "IMPORT_LIMIT", "ZIP has too many entries", "zip_base64")
                # Check every member path, even if excluded by policy; never extract.
                accepted: list[tuple[str, zipfile.ZipInfo]] = []
                declared_total = 0
                for info in infos:
                    raw_name = info.orig_filename
                    if "\x00" in raw_name:
                        error(422, "INVALID_PATH", "ZIP path contains a null character", "zip_base64")
                    directory = info.is_dir()
                    path = self.paths.add(raw_name[:-1] if directory else raw_name, directory)
                    mode = info.external_attr >> 16
                    kind = stat.S_IFMT(mode)
                    if (kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                        or (kind == stat.S_IFDIR and not directory)
                        or (kind == stat.S_IFREG and directory)
                        or (info.create_system == 0 and info.external_attr & 0x0400)):
                        error(422, "UNSAFE_ZIP_MEMBER", "ZIP links and special files are forbidden", "zip_base64")
                    if info.flag_bits & 1:
                        error(422, "ENCRYPTED_ZIP", "Encrypted ZIP members are not supported", "zip_base64")
                    reason = _ignore_reason(path)
                    if reason:
                        self.ignored.append({"path": path, "reason": reason})
                        continue
                    if directory:
                        continue
                    if info.file_size > MAX_FILE_BYTES:
                        error(413, "IMPORT_LIMIT", "ZIP member exceeds the size limit", "zip_base64")
                    declared_total += info.file_size
                    if len(accepted) >= MAX_FILES or declared_total > MAX_TOTAL_BYTES:
                        error(413, "IMPORT_LIMIT", "ZIP exceeds file count or total size limit", "zip_base64")
                    accepted.append((path, info))
                for path, info in accepted:
                    with archive.open(info, "r") as stream:
                        self.add(path, stream)
                        if self.files[-1]["size"] != info.file_size:
                            error(422, "INVALID_ZIP", "ZIP member length does not match its directory", "zip_base64")
        except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, NotImplementedError, ValueError):
            error(422, "INVALID_ZIP", "ZIP could not be read safely", "zip_base64")


def _content_digest(files: list[dict[str, Any]]) -> str:
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _read_text(root: Path, path: str, max_size: int = MAX_SOURCE_BYTES) -> str | None:
    target = root.joinpath(*path.split("/"))
    try:
        if target.stat().st_size > max_size:
            return None
        return target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None


class _EntryLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[tuple[str, str]] = []
        self.base_href = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "base" and attr.get("href"):
            self.base_href = True
        if tag in {"script", "img", "source", "video", "audio", "iframe"} and attr.get("src"):
            self.urls.append((tag, attr["src"] or ""))
        if tag == "link" and attr.get("href"):
            rel = (attr.get("rel") or "").lower().split()
            if set(rel) & {"stylesheet", "modulepreload", "preload", "icon", "manifest"}:
                self.urls.append((tag, attr["href"] or ""))


def _asset_root(entry: str) -> str:
    parent = posixpath.dirname(entry)
    if parent.split("/")[-1] in {"dist", "build", "out"}:
        return parent
    return ""


def _recognize(root: Path, manifest: list[dict[str, Any]], payload: ImportInput) -> dict[str, Any]:
    names = {item["path"] for item in manifest}
    stack: set[str] = set()
    for path in sorted(names):
        leaf = posixpath.basename(path).lower()
        if leaf == "package.json":
            body = _read_text(root, path)
            if body:
                try:
                    meta = json.loads(body)
                    deps: set[str] = set()
                    if isinstance(meta, dict):
                        for key in ("dependencies", "devDependencies", "peerDependencies"):
                            if isinstance(meta.get(key), dict):
                                deps.update(meta[key])
                    if "vue" in deps or "@vue/runtime-core" in deps:
                        stack.add("vue")
                    if "react" in deps or "react-dom" in deps:
                        stack.add("react")
                    if "vite" in deps:
                        stack.add("vite")
                except (TypeError, ValueError):
                    pass
        if leaf in {"requirements.txt", "pyproject.toml"} or leaf.startswith("requirements-"):
            body = _read_text(root, path)
            if body and re.search(r"\bfastapi\b", body, re.I):
                stack.add("fastapi")
        if leaf.endswith(".vue"):
            stack.add("vue")
        if leaf.endswith((".jsx", ".tsx")):
            stack.add("react")
        if leaf.endswith(".py"):
            body = _read_text(root, path, 128 * 1024)
            if body and re.search(r"^\s*(?:from\s+fastapi\b|import\s+fastapi\b)", body, re.M):
                stack.add("fastapi")
    htmls = sorted(path for path in names if path.lower().endswith((".html", ".htm")))
    if htmls:
        stack.add("static")
    builds = sorted(path for path in htmls if _asset_root(path))
    missing: list[str] = []
    explicit = payload.entry
    if explicit is not None:
        entry = _normalize_path(explicit)
        if entry not in names or entry not in htmls:
            missing.append("The requested HTML entry is absent from the snapshot")
    elif builds:
        entry = min(builds, key=lambda path: (not path.endswith("/index.html"), path.count("/"), path))
    elif "index.html" in names:
        entry = "index.html"
    elif htmls:
        entry = min(htmls, key=lambda path: (not path.endswith("/index.html"), path.count("/"), path))
    else:
        entry = None
    asset_root = _asset_root(entry) if entry else ""
    entry_url = None
    static_ready = False
    if entry and entry in htmls:
        entry_relative = entry[len(asset_root) + 1:] if asset_root else entry
        entry_url = "/" + quote(entry_relative, safe="/")
        body = _read_text(root, entry)
        if body is None:
            missing.append("HTML entry is not readable UTF-8 text within the entry budget")
        else:
            parser = _EntryLinks()
            try:
                parser.feed(body)
                if parser.base_href:
                    missing.append("HTML base href is unsupported; use relative snapshot resources")
                for tag, url in parser.urls:
                    parts = urlsplit(url.strip())
                    if parts.scheme == "data":
                        continue
                    if parts.scheme or parts.netloc:
                        missing.append("Entry references external resources; offline execution blocks them")
                        continue
                    if not parts.path:
                        continue
                    decoded = unquote(parts.path)
                    relative = posixpath.normpath(
                        decoded.lstrip("/") if decoded.startswith("/") else
                        posixpath.join(posixpath.dirname(entry_relative), decoded)
                    )
                    if relative in {".", ".."} or relative.startswith("../"):
                        missing.append("Entry references a resource outside the static root")
                        continue
                    candidate = posixpath.join(asset_root, relative) if asset_root else relative
                    if candidate not in names:
                        missing.append("Entry references missing local resources")
                    if tag == "script" and candidate.lower().endswith((".ts", ".tsx", ".jsx", ".vue")):
                        missing.append("Entry needs a prebuilt JavaScript artifact")
                if ("vue" in stack or "react" in stack) and not asset_root and (
                    entry.startswith("public/") or any("/src/" in "/" + path for path in names)
                ) and not builds:
                    # Framework source trees often contain index templates. Import
                    # them but require an existing artifact for offline testing.
                    if not parser.urls or entry.startswith("public/"):
                        missing.append("Framework source has no identified prebuilt HTML artifact")
            except (ValueError, UnicodeError):
                missing.append("Entry resource references could not be parsed")
            static_ready = not missing
    elif payload.mode == "static":
        missing.append("No HTML entry was found; source is available for indexing")
    if payload.mode == "source":
        missing.append("Source-only revision has no authorized execution target")
    missing = list(dict.fromkeys(missing))
    modes: list[str] = []
    if names:
        modes.append("source")
    if static_ready:
        modes.append("static")
    if payload.service:
        modes.append("service")
        if names:
            modes.append("combined")
    return {
        "entry": entry if entry in htmls else None,
        "asset_root": asset_root if entry in htmls else "",
        "entry_url": entry_url,
        "stack": sorted(stack),
        "artifacts": builds,
        "available_modes": modes,
        "static_ready": static_ready,
        "missing": missing,
        "can_run": (payload.mode == "static" and static_ready) or payload.mode in {"service", "combined"},
        "source_binding": "verified" if payload.mode == "static" and static_ready else "unverified",
    }


def _validate_service(service: ServiceInput | None) -> dict[str, Any] | None:
    if service is None:
        return None
    if not service.authorized:
        error(422, "TARGET_NOT_AUTHORIZED", "Explicit operator authorization is required", "service.authorized")
    try:
        parsed = urlsplit(service.base_url)
        port = parsed.port
    except ValueError:
        error(422, "INVALID_TARGET", "Service URL is invalid", "service.base_url")
    if (
        parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
        or not port or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
        or any(c.isspace() or c == "\\" for c in service.base_url)
    ):
        error(422, "INVALID_TARGET", "Use an HTTP(S) loopback address with an explicit port and no credentials or path", "service.base_url")
    # Canonical literal addresses avoid DNS and ambiguous host spellings.
    host = "[::1]" if parsed.hostname == "::1" else "127.0.0.1"
    prefix = _safe_service_path(service.path_prefix, "service.path_prefix")
    methods = service.allowed_methods
    if len(set(methods)) != len(methods) or any(method not in _ALLOWED_METHODS for method in methods):
        error(422, "INVALID_TARGET", "Allowed methods must be unique supported HTTP methods", "service.allowed_methods")
    return {
        "base_url": f"{parsed.scheme}://{host}:{port}",
        "path_prefix": prefix.rstrip("/") or "/",
        "allowed_methods": methods,
        "authorized": True,
        "backend_trace_authorized": service.backend_trace_authorized,
    }


def _safe_service_path(raw_path: str, field: str = "url") -> str:
    # Fail closed on encoded separators or ambiguous path normalization; a
    # backend may decode these differently. Non-ASCII path text is permitted.
    if not raw_path.startswith("/") or raw_path.startswith("//") or any(c in raw_path for c in "\\?#\x00"):
        error(422, "INVALID_TARGET_PATH", "Service path must be an unambiguous absolute URL path", field)
    if re.search(r"%(?![0-9a-fA-F]{2})|%2f|%5c|%25|%3f|%23|%00", raw_path, re.I):
        error(422, "INVALID_TARGET_PATH", "Encoded separators or ambiguous escapes are forbidden", field)
    try:
        decoded = unquote(raw_path, errors="strict")
    except UnicodeError:
        error(422, "INVALID_TARGET_PATH", "Service path encoding is invalid", field)
    if (
        "//" in decoded or any(part in {".", ".."} for part in decoded.split("/"))
        or any(unicodedata.category(c) in {"Cc", "Cs", "Cf"} for c in decoded)
        or any(c in decoded for c in "\\?#;")
    ):
        error(422, "INVALID_TARGET_PATH", "Path traversal and ambiguous service paths are forbidden", field)
    return decoded


def validate_service_url(revision_metadata: dict[str, Any], url: str, method: str) -> str:
    """Authorize an exact registered origin, path scope and HTTP method.

    Call for every request (including browser resource requests). A client
    must not follow redirects outside this check or use environment proxies.
    """
    service = revision_metadata.get("service")
    if not isinstance(service, dict) or service.get("authorized") is not True:
        error(403, "TARGET_NOT_AUTHORIZED", "No authorized service target is registered")
    if not isinstance(url, str) or not url or len(url) > 4096 or any(c.isspace() or c == "\\" for c in url):
        error(422, "INVALID_TARGET", "Request URL is invalid", "url")
    try:
        parsed = urlsplit(url)
        base = urlsplit(service["base_url"])
        same_origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)) == (base.scheme, base.hostname, base.port)
    except (ValueError, KeyError, TypeError):
        error(422, "INVALID_TARGET", "Request URL is invalid", "url")
    if (
        not same_origin or parsed.username is not None or parsed.password is not None or parsed.fragment
        or method not in service.get("allowed_methods", [])
    ):
        error(403, "TARGET_OUTSIDE_SCOPE", "Request origin or method is outside the registered target", "url")
    path = _safe_service_path(parsed.path or "/")
    prefix = service["path_prefix"]
    if prefix != "/" and not (path == prefix or path.startswith(prefix + "/")):
        error(403, "TARGET_OUTSIDE_SCOPE", "Request path is outside the registered target", "url")
    return url


def _schema(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS v2_projects (
            project_id TEXT PRIMARY KEY, name TEXT NOT NULL,
            latest_revision TEXT NOT NULL, created_at TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS v2_project_revisions (
            project_id TEXT NOT NULL REFERENCES v2_projects(project_id),
            revision TEXT NOT NULL,
            parent_revision TEXT,
            created_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            PRIMARY KEY(project_id, revision),
            UNIQUE(project_id, parent_revision)
        )
    """)
    db.commit()


def _snapshot_base() -> Path:
    return data_dir() / "v2_projects" / "snapshots"


def _metadata(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        error(404, "REVISION_NOT_FOUND", "Project revision was not found")
    metadata = json.loads(row["metadata_json"])
    # Pre-upgrade immutable snapshots did not have this opt-in. Normalize the
    # read view only; never migrate old service authorization into enabled.
    if isinstance(metadata.get("service"), dict):
        metadata["service"].setdefault("backend_trace_authorized", False)
    return metadata


def _lookup(db: sqlite3.Connection, project_id: str, revision: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT metadata_json FROM v2_project_revisions WHERE project_id=? AND revision=?", (project_id, revision)
    ).fetchone()


def _payload(payload: ImportInput | dict[str, Any]) -> ImportInput:
    if isinstance(payload, ImportInput):
        return payload
    try:
        return ImportInput.model_validate(payload)
    except ValidationError as exc:
        # Do not return raw input, unknown field names or validation contexts
        # that might contain secrets from uploaded files.
        known = {"name", "mode", "entry", "files", "zip_base64", "service", "parent_revision"}
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]["loc"]
        field = first[0] if first and first[0] in known else None
        error(422, "INVALID_IMPORT", "Invalid import fields or missing required project data", field)


def create_revision(payload: ImportInput | dict[str, Any], project_id: str | None = None) -> dict[str, Any]:
    request = _payload(payload)
    service = _validate_service(request.service)
    if project_id is None:
        if request.parent_revision is not None:
            error(422, "INVALID_PARENT", "Initial project import cannot have a parent revision", "parent_revision")
        name = (request.name or "").strip()
        if not name or any(unicodedata.category(c) in {"Cc", "Cs"} for c in name):
            error(422, "INVALID_NAME", "A valid nonblank project name is required", "name")
        project_id = new_id("project")
    elif request.parent_revision is None:
        error(422, "INVALID_PARENT", "Parent revision is required when appending a new revision", "parent_revision")
    else:
        name = ""
    revision = new_id("rev")
    stage_parent = data_dir() / "v2_projects" / "staging"
    final = _snapshot_base() / project_id / revision if _ID.fullmatch(project_id) else None
    if final is None:
        error(404, "PROJECT_NOT_FOUND", "Project was not found")
    moved = False
    stage_path: Path | None = None
    try:
        stage_parent.mkdir(parents=True, exist_ok=True)
        if _is_link(stage_parent.parent) or _is_link(stage_parent):
            error(409, "INVALID_SNAPSHOT", "Snapshot storage directory is a link")
        stage_path = Path(tempfile.mkdtemp(prefix="upload-", dir=stage_parent))
        stage = _Stage(stage_path)
        if request.files is not None:
            stage.folder(request.files)
        if request.zip_base64 is not None:
            stage.archive(request.zip_base64)
        if not stage.files and request.mode != "service":
            error(422, "EMPTY_SNAPSHOT", "No supported project files remain after exclusions", "files")
        files = sorted(stage.files, key=lambda f: f["path"])
        recognized = _recognize(stage_path, files, request)
        with closing(connect()) as db:
            _schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                if request.parent_revision is None:
                    count = db.execute("SELECT COUNT(*) FROM v2_projects").fetchone()[0]
                    if count >= MAX_PROJECTS:
                        error(409, "PROJECT_LIMIT", "Project registry limit has been reached")
                else:
                    current = db.execute("SELECT name, latest_revision FROM v2_projects WHERE project_id=?", (project_id,)).fetchone()
                    if current is None:
                        error(404, "PROJECT_NOT_FOUND", "Project was not found")
                    if current["latest_revision"] != request.parent_revision:
                        error(409, "STALE_PARENT", "A newer revision exists; refresh history before appending", "parent_revision")
                    if request.name is not None and request.name.strip() != current["name"]:
                        error(422, "IMMUTABLE_NAME", "Project name cannot change when appending a revision", "name")
                    name = current["name"]
                    count = db.execute("SELECT COUNT(*) FROM v2_project_revisions WHERE project_id=?", (project_id,)).fetchone()[0]
                    if count >= MAX_REVISIONS:
                        error(409, "REVISION_LIMIT", "Project revision limit has been reached")
                created_at = utc_now()
                metadata = {
                    "project_id": project_id,
                    "revision": revision,
                    "parent_revision": request.parent_revision,
                    "name": name,
                    "mode": request.mode,
                    "files": files,
                    "ignored": sorted(stage.ignored, key=lambda f: f["path"]),
                    "content_digest": _content_digest(files),
                    "created_at": created_at,
                    "service": service,
                    **recognized,
                }
                final.parent.mkdir(parents=True, exist_ok=True)
                if _is_link(final.parent.parent) or _is_link(final.parent):
                    error(409, "INVALID_SNAPSHOT", "Snapshot storage directory is a link")
                if final.exists():
                    error(409, "SNAPSHOT_COLLISION", "A snapshot cannot replace an existing revision")
                # The staging directory and final directory live on the same
                # filesystem. A rename publishes a complete snapshot, not a
                # partially written set of files.
                stage_path.rename(final)
                moved = True
                if request.parent_revision is None:
                    db.execute("INSERT INTO v2_projects VALUES (?,?,?,?)", (project_id, name, revision, created_at))
                db.execute(
                    "INSERT INTO v2_project_revisions VALUES (?,?,?,?,?)",
                    (project_id, revision, request.parent_revision, created_at,
                     json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), allow_nan=False)),
                )
                if request.parent_revision is not None:
                    db.execute("UPDATE v2_projects SET latest_revision=? WHERE project_id=?", (revision, project_id))
                db.commit()
                moved = False  # committed snapshots are never removed by this cleanup
                return metadata
            except BaseException:
                db.rollback()
                raise
    except (OSError, sqlite3.Error):
        error(500, "SNAPSHOT_WRITE_FAILED", "Local project snapshot could not be committed")
    finally:
        # Only the unique upload staging directory and this transaction's
        # not-yet-committed final revision may be cleaned up.
        if stage_path is not None and stage_path.exists():
            shutil.rmtree(stage_path, ignore_errors=True)
        if moved:
            shutil.rmtree(final, ignore_errors=True)


def get_revision(project_id: str, revision: str | None = None) -> dict[str, Any]:
    if revision is None:
        return latest_revision(project_id)
    with closing(connect()) as db:
        _schema(db)
        return _metadata(_lookup(db, project_id, revision))


def latest_revision(project_id: str) -> dict[str, Any]:
    with closing(connect()) as db:
        _schema(db)
        row = db.execute("SELECT latest_revision FROM v2_projects WHERE project_id=?", (project_id,)).fetchone()
        if row is None:
            error(404, "PROJECT_NOT_FOUND", "Project was not found")
        return _metadata(_lookup(db, project_id, row["latest_revision"]))


def list_projects() -> list[dict[str, Any]]:
    with closing(connect()) as db:
        _schema(db)
        rows = db.execute("""
            SELECT r.metadata_json FROM v2_projects p
            JOIN v2_project_revisions r ON r.project_id=p.project_id AND r.revision=p.latest_revision
            ORDER BY p.created_at DESC, p.project_id
        """).fetchall()
        return [_metadata(row) for row in rows]


def list_revisions(project_id: str) -> list[dict[str, Any]]:
    with closing(connect()) as db:
        _schema(db)
        parent = db.execute("SELECT latest_revision FROM v2_projects WHERE project_id=?", (project_id,)).fetchone()
        if parent is None:
            error(404, "PROJECT_NOT_FOUND", "Project was not found")
        latest = parent["latest_revision"]
        history = []
        seen: set[str] = set()
        while latest is not None:
            if latest in seen or len(seen) >= MAX_REVISIONS:
                error(409, "INVALID_LINEAGE", "Stored project revision lineage is inconsistent")
            seen.add(latest)
            current = _metadata(_lookup(db, project_id, latest))
            history.append(current)
            latest = current["parent_revision"]
        return history


def _is_link(path: Path) -> bool:
    # Symlinks and Windows junctions/reparse points are not valid snapshot files.
    attrs = path.lstat()
    return stat.S_ISLNK(attrs.st_mode) or bool(getattr(attrs, "st_file_attributes", 0) & 0x0400)


def _root(metadata: dict[str, Any]) -> Path:
    project_id, revision = metadata["project_id"], metadata["revision"]
    if not _ID.fullmatch(project_id) or not _ID.fullmatch(revision):
        error(409, "INVALID_SNAPSHOT", "Snapshot identifiers are inconsistent")
    base = _snapshot_base()
    root = base / project_id / revision
    try:
        for path in (base.parent, base, base / project_id, root):
            if _is_link(path) or not path.is_dir():
                error(409, "INVALID_SNAPSHOT", "Snapshot location is invalid")
    except OSError:
        error(409, "INVALID_SNAPSHOT", "Snapshot directory is missing")
    return root


def _verified_bytes(root: Path, item: dict[str, Any]) -> bytes:
    path = _normalize_path(item["path"])
    target = root.joinpath(*path.split("/"))
    try:
        current = root
        for part in path.split("/"):
            current = current / part
            if _is_link(current):
                error(409, "INVALID_SNAPSHOT", "Snapshot contains a link")
        if not target.is_file() or target.stat().st_size != item["size"] or item["size"] > MAX_FILE_BYTES:
            error(409, "INVALID_SNAPSHOT", "Snapshot file is missing or has changed")
        with target.open("rb") as stream:
            value = stream.read(MAX_FILE_BYTES + 1)
    except OSError:
        error(409, "INVALID_SNAPSHOT", "Snapshot file could not be read")
    if len(value) != item["size"] or hashlib.sha256(value).hexdigest() != item["sha256"]:
        error(409, "INVALID_SNAPSHOT", "Snapshot file contents have changed")
    return value


def snapshot_root(project_id: str, revision: str) -> Path:
    """Return a read-only-by-contract verified snapshot location."""
    metadata = get_revision(project_id, revision)
    root = _root(metadata)
    files = metadata["files"]
    if _content_digest(files) != metadata["content_digest"]:
        error(409, "INVALID_SNAPSHOT", "Snapshot manifest is inconsistent")
    expected = {item["path"] for item in files}
    actual: set[str] = set()
    try:
        for directory, dirs, names in os.walk(root, followlinks=False):
            directory_path = Path(directory)
            if any(_is_link(directory_path / name) for name in dirs + names):
                error(409, "INVALID_SNAPSHOT", "Snapshot contains a link")
            for name in names:
                actual.add((directory_path / name).relative_to(root).as_posix())
                if len(actual) > len(expected):
                    error(409, "INVALID_SNAPSHOT", "Snapshot contains unregistered files")
    except OSError:
        error(409, "INVALID_SNAPSHOT", "Snapshot directory could not be read")
    if actual != expected:
        error(409, "INVALID_SNAPSHOT", "Snapshot file list has changed")
    for item in files:
        _verified_bytes(root, item)
    return root


def read_snapshot_file(project_id: str, revision: str, path: str) -> bytes:
    """Read only one registered, digest-verified relative snapshot file."""
    metadata = get_revision(project_id, revision)
    if _content_digest(metadata["files"]) != metadata["content_digest"]:
        error(409, "INVALID_SNAPSHOT", "Snapshot manifest is inconsistent")
    normalized = _normalize_path(path)
    item = next((entry for entry in metadata["files"] if entry["path"] == normalized), None)
    if item is None:
        error(404, "FILE_NOT_FOUND", "File is not in the selected snapshot")
    return _verified_bytes(_root(metadata), item)


def mime_type(path: str) -> str:
    return _MIME_OVERRIDES.get(Path(path).suffix.lower()) or mimetypes.guess_type(path)[0] or "application/octet-stream"


def read_static_asset(project_id: str, revision: str, url_path: str) -> tuple[bytes, str]:
    """Serve snapshot bytes to an isolated browser route, never as API-origin HTML."""
    metadata = get_revision(project_id, revision)
    if metadata["mode"] != "static" or not metadata["static_ready"]:
        error(409, "TARGET_NOT_RUNNABLE", "Selected revision has no ready offline static entry")
    if not url_path.startswith("/") or url_path.startswith("//") or re.search(r"%(?![0-9A-Fa-f]{2})|%2f|%5c|%25", url_path, re.I):
        error(422, "INVALID_PATH", "Invalid or ambiguous resource URL path", "path")
    try:
        decoded = unquote(url_path[1:], errors="strict")
    except UnicodeError:
        error(422, "INVALID_PATH", "Invalid resource URL path encoding", "path")
    if not decoded:
        path = metadata["entry"]
    else:
        if decoded.endswith("/"):
            decoded += "index.html"
        relative = _normalize_path(decoded)
        root = metadata["asset_root"]
        path = f"{root}/{relative}" if root else relative
    data = read_snapshot_file(project_id, revision, path)
    return data, mime_type(path)


def diff_revisions(project_id: str, from_revision: str, to_revision: str) -> dict[str, Any]:
    old = get_revision(project_id, from_revision)
    new = get_revision(project_id, to_revision)
    before = {item["path"]: item["sha256"] for item in old["files"]}
    after = {item["path"]: item["sha256"] for item in new["files"]}
    return {
        "project_id": project_id,
        "from_revision": from_revision,
        "to_revision": to_revision,
        "added": sorted(after.keys() - before.keys()),
        "deleted": sorted(before.keys() - after.keys()),
        "changed": sorted(path for path in before.keys() & after.keys() if before[path] != after[path]),
        "unchanged_count": sum(before[path] == after[path] for path in before.keys() & after.keys()),
    }


def _reject_query(request: Request, allowed: set[str] = frozenset()) -> None:
    pairs = request.query_params.multi_items()
    if len({key for key, _ in pairs}) != len(pairs) or any(key not in allowed for key, _ in pairs):
        error(422, "INVALID_QUERY", "Unexpected or repeated query parameter")


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, val in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = val
    return result


async def _read_request(request: Request) -> ImportInput:
    _reject_query(request)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        error(415, "UNSUPPORTED_CONTENT_TYPE", "Project imports require application/json")
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError:
            error(400, "INVALID_CONTENT_LENGTH", "Content length is invalid")
        if size < 0:
            error(400, "INVALID_CONTENT_LENGTH", "Content length is invalid")
        if size > MAX_BODY_BYTES:
            error(413, "IMPORT_LIMIT", "Import exceeds the HTTP body size limit")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            error(413, "IMPORT_LIMIT", "Import exceeds the HTTP body size limit")
        body.extend(chunk)
    try:
        raw = json.loads(body.decode("utf-8"), object_pairs_hook=_object_pairs)
    except (UnicodeError, ValueError, RecursionError):
        error(422, "INVALID_JSON", "Project upload must be valid UTF-8 JSON with unique fields")
    if not isinstance(raw, dict):
        error(422, "INVALID_IMPORT", "Project import must be a JSON object")
    return _payload(raw)


@router.post("/projects/import", status_code=201)
async def import_project(request: Request) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(create_revision, await _read_request(request))


@router.get("/projects")
def projects_route(request: Request) -> list[dict[str, Any]]:
    _reject_query(request)
    return list_projects()


@router.get("/projects/{project_id}")
def project_route(project_id: str, request: Request) -> dict[str, Any]:
    _reject_query(request)
    return latest_revision(project_id)


@router.post("/projects/{project_id}/revisions", status_code=201)
async def append_route(project_id: str, request: Request) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(create_revision, await _read_request(request), project_id)


@router.get("/projects/{project_id}/revisions")
def history_route(project_id: str, request: Request) -> list[dict[str, Any]]:
    _reject_query(request)
    return list_revisions(project_id)


@router.get("/projects/{project_id}/revisions/{revision}")
def revision_route(project_id: str, revision: str, request: Request) -> dict[str, Any]:
    _reject_query(request)
    return get_revision(project_id, revision)


@router.get("/projects/{project_id}/diff")
def diff_route(project_id: str, request: Request) -> dict[str, Any]:
    _reject_query(request, {"from_revision", "to_revision"})
    before = request.query_params.get("from_revision")
    after = request.query_params.get("to_revision")
    if not before or not after:
        error(422, "INVALID_DIFF", "Both from_revision and to_revision are required")
    return diff_revisions(project_id, before, after)


@router.get("/projects/{project_id}/revisions/{revision}/diff")
def revision_diff_route(project_id: str, revision: str, request: Request) -> dict[str, Any]:
    _reject_query(request, {"from_revision"})
    current = get_revision(project_id, revision)
    prior = request.query_params.get("from_revision") or current["parent_revision"]
    if prior is None:
        error(422, "INVALID_DIFF", "Initial revision has no parent; select from_revision")
    return diff_revisions(project_id, prior, revision)


@router.get("/projects/{project_id}/revisions/{revision}/source")
def source_route(project_id: str, revision: str, request: Request) -> dict[str, Any]:
    _reject_query(request, {"path"})
    path = request.query_params.get("path")
    if not path:
        error(422, "INVALID_PATH", "Relative source path is required", "path")
    raw = read_snapshot_file(project_id, revision, path)
    if len(raw) > MAX_SOURCE_BYTES:
        error(413, "SOURCE_LIMIT", "Source text exceeds the display limit", "path")
    try:
        text = raw.decode("utf-8-sig")
        if "\x00" in text:
            raise UnicodeError("binary")
    except UnicodeError:
        error(422, "NOT_TEXT", "Selected source is not UTF-8 text", "path")
    return {
        "project_id": project_id,
        "revision": revision,
        "path": _normalize_path(path),
        "content": text,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
