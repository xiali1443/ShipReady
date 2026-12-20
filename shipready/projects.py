"""Private local snapshots for the explicitly supported single-file HTML fixture."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from .db import utc_now

MAX_HTML_BYTES = 256 * 1024
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
MAX_PROJECTS = 200
MAX_PROJECT_REVISIONS = 20  # includes the original, never silently evict a snapshot
PROJECT_ID = re.compile(r"[0-9a-f]{32}\Z")
REVISION = re.compile(r"[0-9a-f]{64}\Z")
RevisionId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)]
_METADATA_KEYS = ("id", "name", "revision", "checks_count", "created_at")
PORTABLE_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"
Identifier = Annotated[str, StringConstraints(pattern=PORTABLE_ID, min_length=1, max_length=64)]
CaseId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$", min_length=1, max_length=64),
]
_DOS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\Z", re.IGNORECASE)
CheckType = Literal["visible", "text_contains", "click_then_text", "fill_click_reload_text", "no_overflow"]
_REQUIRED: dict[CheckType, set[str]] = {
    "visible": {"test_id"},
    "text_contains": {"test_id", "expected"},
    "click_then_text": {"test_id", "action_test_id", "expected"},
    "fill_click_reload_text": {"test_id", "action_test_id", "input_test_id", "value", "expected"},
    "no_overflow": set(),
}
_EXTRA = frozenset({"test_id", "action_test_id", "input_test_id", "value", "expected"})


class ProjectSnapshotError(ValueError):
    """A stored project snapshot could not be read or verified."""


class ProjectLimitError(ValueError):
    """The local project registry is at capacity."""


class ProjectRevisionConflict(ValueError):
    """The new version cannot extend the current immutable lineage."""


class ProjectWriteError(ProjectSnapshotError):
    """Could not persist a local project snapshot."""


class ProjectCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: CaseId
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    type: CheckType
    test_id: Identifier | None = None
    action_test_id: Identifier | None = None
    input_test_id: Identifier | None = None
    expected: str | None = Field(default=None, min_length=1, max_length=400)
    value: str | None = Field(default=None, max_length=400)

    @field_validator("id")
    @classmethod
    def portable_case_id(cls, value: str) -> str:
        if _DOS_DEVICE.fullmatch(value):
            raise ValueError("Check ID is a reserved Windows device name")
        return value

    @field_validator("expected")
    @classmethod
    def nonblank_expected(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("expected cannot be whitespace only")
        return value

    @field_validator("title", "expected", "value")
    @classmethod
    def require_text(cls, value: str | None) -> str | None:
        if value is not None:
            _check_unicode(value)
        return value

    @model_validator(mode="after")
    def type_fields(self) -> ProjectCheck:
        needed = _REQUIRED[self.type]
        if self.model_fields_set & _EXTRA != needed or any(getattr(self, key) is None for key in needed):
            raise ValueError(f"This check type requires exactly: {', '.join(sorted(needed)) or 'no other fields'}")
        return self


class ProjectPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    html: str = Field(min_length=1, max_length=MAX_HTML_BYTES)
    checks: list[ProjectCheck] = Field(min_length=1, max_length=12)

    @field_validator("html")
    @classmethod
    def check_source(cls, value: str) -> str:
        size = _check_unicode(value)
        if size > MAX_HTML_BYTES:
            raise ValueError("HTML exceeds 256 KiB when encoded as UTF-8")
        if not value.strip():
            raise ValueError("HTML cannot be blank")
        return value

    @field_validator("checks")
    @classmethod
    def unique_ids(cls, value: list[ProjectCheck]) -> list[ProjectCheck]:
        if len({item.id.casefold() for item in value}) != len(value):
            raise ValueError("Check IDs must be unique within a project, ignoring case")
        return value


class CreateProject(ProjectPayload):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

    @field_validator("name")
    @classmethod
    def require_name_text(cls, value: str) -> str:
        _check_unicode(value)
        return value


class AddProjectRevision(ProjectPayload):
    base_revision: RevisionId


def _check_unicode(value: str) -> int:
    if "\x00" in value:
        raise ValueError("Text cannot contain a NUL byte")
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("Text must be valid Unicode") from None


def _revision(html: str, checks: list[dict[str, Any]]) -> str:
    stable = json.dumps({"html": html, "checks": checks}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def _write_private(path: Path, value: dict[str, Any]) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())


def _read_private(path: Path, limit: int) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            payload = stream.read(limit + 1)
        if len(payload) > limit:
            raise ValueError
        data = json.loads(payload.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, ValueError, RecursionError):
        raise ProjectSnapshotError("The local project snapshot is unavailable or invalid.") from None


class ProjectStore:
    def __init__(self, root: Path):
        self.root = root

    def initialize(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _directory(self, project_id: str) -> Path | None:
        if not PROJECT_ID.fullmatch(project_id):
            return None
        directory = self.root / project_id
        return directory if not directory.is_symlink() and directory.is_dir() else None

    def create(self, definition: CreateProject) -> dict[str, Any]:
        limit_count = sum(
            1 for item in self.root.iterdir() if PROJECT_ID.fullmatch(item.name)
            and not item.is_symlink() and item.is_dir()
        )
        if limit_count >= MAX_PROJECTS:
            raise ProjectLimitError("The local project registry is full.")
        check_data = [item.model_dump(exclude_none=True) for item in definition.checks]
        project_id = uuid4().hex
        meta = {
            "id": project_id,
            "name": definition.name,
            "revision": _revision(definition.html, check_data),
            "checks_count": len(check_data),
            "created_at": utc_now(),
        }
        staging = Path(tempfile.mkdtemp(prefix=".register-", dir=self.root))
        try:
            _write_private(staging / "project.json", meta)
            _write_private(staging / "snapshot.json", {"html": definition.html, "checks": check_data})
            staging.rename(self.root / project_id)
        except OSError as exc:
            raise ProjectSnapshotError("Could not save the local project snapshot.") from exc
        finally:
            if staging.is_dir():
                shutil.rmtree(staging, ignore_errors=True)
        return meta

    @staticmethod
    def _metadata(directory: Path, project_id: str, parent: str | None) -> dict[str, Any]:
        data = _read_private(directory / "project.json", 8192)
        if (
            data.get("id") != project_id or not isinstance(data.get("name"), str)
            or not isinstance(data.get("revision"), str) or not REVISION.fullmatch(data["revision"])
            or type(data.get("checks_count")) is not int or not 1 <= data["checks_count"] <= 12
            or not isinstance(data.get("created_at"), str)
            or data.get("parent_revision") != parent
        ):
            raise ProjectSnapshotError("The local project metadata is invalid.")
        return {**{key: data[key] for key in _METADATA_KEYS}, "parent_revision": parent}

    def _lineage(self, project_id: str) -> list[tuple[dict[str, Any], Path]]:
        directory = self._directory(project_id)
        if directory is None:
            return []
        root = self._metadata(directory, project_id, None)
        history = [(root, directory)]
        seen = {root["revision"]}
        revisions = directory / "revisions"
        if revisions.is_symlink() or (revisions.exists() and not revisions.is_dir()):
            raise ProjectSnapshotError("The local project revision directory is invalid.")
        # Read a complete prefix even while another process appends: a child becomes
        # visible only when its fully written directory is installed.
        while True:
            parent = history[-1][0]["revision"]
            child = revisions / parent
            if child.is_symlink():
                raise ProjectSnapshotError("The local project revision metadata is invalid.")
            if not child.exists():
                return history
            if not child.is_dir() or len(history) >= MAX_PROJECT_REVISIONS:
                raise ProjectSnapshotError("The local project revision lineage is invalid.")
            metadata = self._metadata(child, project_id, parent)
            if metadata["revision"] in seen or metadata["name"] != root["name"]:
                raise ProjectSnapshotError("The local project revision lineage is invalid.")
            seen.add(metadata["revision"])
            history.append((metadata, child))

    def history(self, project_id: str) -> list[dict[str, Any]] | None:
        history = self._lineage(project_id)
        return [metadata for metadata, _ in reversed(history)] if history else None

    def metadata(self, project_id: str) -> dict[str, Any] | None:
        history = self._lineage(project_id)
        if not history:
            return None
        latest = history[-1][0]
        return {key: latest[key] for key in _METADATA_KEYS}

    def add_revision(self, project_id: str, definition: AddProjectRevision) -> dict[str, Any] | None:
        history = self._lineage(project_id)
        if not history:
            return None
        previous, previous_directory = history[-1]
        if previous["revision"] != definition.base_revision:
            raise ProjectRevisionConflict("The project has a newer revision. Refresh and try again.")
        checks = [item.model_dump(exclude_none=True) for item in definition.checks]
        revision = _revision(definition.html, checks)
        if any(metadata["revision"] == revision for metadata, _ in history):
            raise ProjectRevisionConflict("This HTML and checklist already exist in the project. Rerun the existing revision.")
        if len(history) >= MAX_PROJECT_REVISIONS:
            raise ProjectRevisionConflict("The project revision limit is reached. Existing snapshots were kept.")
        self._snapshot(previous, previous_directory)
        metadata = {
            "id": project_id, "name": previous["name"], "revision": revision,
            "checks_count": len(checks), "created_at": utc_now(), "parent_revision": definition.base_revision,
        }
        revisions = history[0][1] / "revisions"
        target = revisions / definition.base_revision
        staging = None
        try:
            revisions.mkdir(exist_ok=True, mode=0o700)
            if revisions.is_symlink():
                raise ProjectSnapshotError("The local project revision directory is invalid.")
            staging = Path(tempfile.mkdtemp(prefix=".append-", dir=revisions))
            _write_private(staging / "project.json", metadata)
            _write_private(staging / "snapshot.json", {"html": definition.html, "checks": checks})
            # Each parent has exactly one child slot. A competing append first
            # fills this directory; rename cannot replace that nonempty directory.
            staging.rename(target)
        except OSError as exc:
            if target.is_dir() and not target.is_symlink():
                raise ProjectRevisionConflict("The project has a newer revision. Refresh and try again.") from None
            raise ProjectWriteError("Could not save the local project revision.") from exc
        finally:
            if staging is not None and staging.is_dir():
                shutil.rmtree(staging, ignore_errors=True)
        return metadata

    def list(self, limit: int, offset: int) -> list[dict[str, Any]]:
        items = []
        for directory in self.root.iterdir():
            try:
                meta = self.metadata(directory.name)
            except ProjectSnapshotError:
                continue
            if meta is not None:
                items.append(meta)
        items.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
        return items[offset:offset + limit]

    def snapshot(self, project_id: str, revision: str | None = None) -> dict[str, Any] | None:
        history = self._lineage(project_id)
        if not history:
            return None
        if revision is None:
            meta, directory = history[-1]
        else:
            match = next((item for item in history if item[0]["revision"] == revision), None)
            if match is None:
                return None
            meta, directory = match
        return self._snapshot(meta, directory)

    @staticmethod
    def _snapshot(meta: dict[str, Any], directory: Path) -> dict[str, Any]:
        data = _read_private(directory / "snapshot.json", MAX_PAYLOAD_BYTES)
        # Validate again after persistence; never run an edited local snapshot with
        # the old revision label.
        try:
            raw = CreateProject.model_validate({**data, "name": meta["name"]})
        except ValueError:
            raise ProjectSnapshotError("The local project snapshot did not pass validation.") from None
        checks = [item.model_dump(exclude_none=True) for item in raw.checks]
        if meta["checks_count"] != len(checks) or meta["revision"] != _revision(raw.html, checks):
            raise ProjectSnapshotError("The local project content does not match its stored revision.")
        return {**meta, "html": raw.html, "checks": checks}
