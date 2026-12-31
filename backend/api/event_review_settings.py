"""Host-only editor for the repository portion of config.toml."""

import hashlib
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Literal

import tomlkit
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AoT, Comment, Table

from backend.core import config, event_review, file_lock, fs_security
from backend.ops.server_runtime import private_config

router = APIRouter(prefix="/api/settings/event-review")
_FIELDS = ("two_stage_review", "delivery", "path", "wiki_pages")
_HOST_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_MAX_CONFIG = 1024 * 1024


class Repository(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    repo: str = Field(min_length=1, max_length=512)
    two_stage_review: bool = False
    delivery: Literal["silent", "summary"] = "silent"
    path: str = Field(default="", max_length=4096)
    wiki_pages: list[str] = Field(default_factory=list, max_length=24)


class ReviewSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    repos: list[Repository] = Field(max_length=100)


def _repo_key(key):
    qualified = ":" in key
    if not (keys := event_review.target_keys(f"{key if qualified else 'gitlab:example.org:' + key}:mr:1")):
        raise HTTPException(400, "event_review_repo")
    if not qualified:
        return keys[1]
    host, _, port = keys[0].split(":", 1)[1].rsplit(":", 1)[0].partition(":")
    if (len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))
            or port and not 1 <= int(port) <= 65535):
        raise HTTPException(400, "event_review_repo")
    return keys[0]


def _validate(repos):
    from backend.core import event_review_context

    seen = set()
    for row in repos:
        key = _repo_key(row.repo)
        identity = key if key.startswith("gitlab:") else key.casefold()
        if identity in seen:
            raise HTTPException(400, "event_review_duplicate")
        seen.add(identity)
        if row.path:
            try:
                if not row.path.isprintable():
                    raise ValueError("control character")
                git_dir = event_review_context._git_directory(row.path)
                # Git recognizes a repository by its HEAD, object and ref stores.
                # Check without launching Git or following config includes.
                head = git_dir / "HEAD"
                if not (head.is_file() and (git_dir / "objects").is_dir() and (git_dir / "refs").is_dir()):
                    raise ValueError("not a supported Git repository")
                with fs_security.open_confined_regular(git_dir, Path("HEAD")) as source:
                    ref = source.read(1025).strip()
                if len(ref) > 1024 or not re.fullmatch(rb"(?:ref: refs/[!-~]+|[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", ref):
                    raise ValueError("invalid Git HEAD")
            except (OSError, ValueError, RuntimeError) as exc:
                raise HTTPException(400, {"code": "event_review_path", "message":
                    "Path must point to a supported Git repository outside protected directories."}) from exc
        if list(event_review_context._path_list(row.wiki_pages, wiki=True)) != row.wiki_pages:
            raise HTTPException(400, "event_review_wiki")


def _read(path: Path):
    with private_config(path, secret=False) as source:
        data = source.buffer.read(_MAX_CONFIG + 1) if source else b""
    if len(data) > _MAX_CONFIG:
        raise ValueError("oversize config")
    return data.decode("utf-8"), hashlib.sha256(data).hexdigest()


def _repos(document):
    section = document.get("event_review", {})
    if not isinstance(section, dict):
        raise ValueError("event_review must be a table")
    repos = section.get("repos", {})
    if not isinstance(repos, dict) or not all(isinstance(row, dict) for row in repos.values()):
        raise ValueError("repository bindings must be tables")
    return repos


def _view(document, revision):
    return ReviewSettings(revision=revision, repos=[
        Repository(repo=repo, **{key: row[key] for key in _FIELDS if key in row})
        for repo, row in _repos(document).items()
    ])


def _notes(item):
    # TOMLKit attaches standalone comments before the next header to the
    # preceding table. Keep those notes even when that repository is deleted.
    if isinstance(item, Comment):
        yield item
    elif isinstance(item, Table):
        for _, child in item.value.body:
            yield from _notes(child)
    elif isinstance(item, AoT):
        for child in item:
            yield from _notes(child)


def _edit(text, parsed, rows):
    doc = tomlkit.parse(text)
    table = doc.setdefault("event_review", tomlkit.table()).setdefault("repos", {})
    old = _repos(parsed)
    expected = {}
    for row in rows:
        repo = _repo_key(row.repo)
        current = table.setdefault(repo, {})
        previous = old.get(row.repo, old.get(repo, {}))
        updated = {key: value for key, value in previous.items() if key not in _FIELDS}
        if repo != row.repo:
            for key, value in updated.items():
                current[key] = value
        for key in _FIELDS:
            value = getattr(row, key)
            if value or key in ("two_stage_review", "delivery"):
                updated[key] = value
                if key not in current or current[key] != value:
                    current[key] = value
            elif key in current:
                del current[key]
        expected[repo] = updated
    for key in old.keys() - expected.keys():
        for note in _notes(table[key]):
            doc.add(note)
        del table[key]
    parsed.setdefault("event_review", {})["repos"] = expected
    canonical = json.dumps(parsed, default=repr, sort_keys=True)
    result = doc.as_string()
    try:
        if json.dumps(tomllib.loads(result), default=repr, sort_keys=True) == canonical:
            return result
    except tomllib.TOMLDecodeError:
        pass
    # Dotted keys can make a new table header resolve at the wrong depth. An
    # inline binding is unambiguous; still prove unrelated settings survived.
    doc = tomlkit.parse(text)
    table = tomlkit.inline_table()
    table.update(expected)
    section = doc.setdefault("event_review", tomlkit.table())
    notes = list(_notes(section.get("repos")))
    section["repos"] = table
    for note in notes:
        doc.add(note)
    result = doc.as_string()
    if json.dumps(tomllib.loads(result), default=repr, sort_keys=True) != canonical:
        raise ValueError("config edit is not lossless")
    return result


def _authorize(request):
    if not request.app.state.authorize_update(request):
        raise HTTPException(403, "event_review_host_only")


@router.get("")
def read_review_settings(request: Request) -> ReviewSettings:
    _authorize(request)
    try:
        text, revision = _read(config.ROOT / "config.toml")
        return _view(tomllib.loads(text), revision)
    except (OSError, ValueError) as exc:
        raise HTTPException(409, "event_review_config") from exc


@router.put("")
def save_review_settings(body: ReviewSettings, request: Request) -> ReviewSettings:
    _authorize(request)
    _validate(body.repos)
    path = config.ROOT / "config.toml"
    try:
        with os.fdopen(file_lock.open_exclusive_lock_file(path.with_suffix(".toml.lock")), "rb"):
            text, revision = _read(path)
            if body.revision != revision:
                raise HTTPException(409, "event_review_conflict")
            parsed = tomllib.loads(text)
            _view(parsed, revision)  # Reject unsupported existing shapes rather than overwrite them.
            result = _edit(text, parsed, body.repos)
            if _read(path)[1] != revision:
                raise HTTPException(409, "event_review_conflict")
            data = result.encode("utf-8")
            if len(data) > _MAX_CONFIG:
                raise ValueError("oversize config")
            if result != text:
                fs_security.atomic_write_bytes(path, data, private=True)
            return _view(tomllib.loads(result), hashlib.sha256(data).hexdigest())
    except (OSError, ValueError, TOMLKitError) as exc:
        raise HTTPException(409, "event_review_config") from exc
