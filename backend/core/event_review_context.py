"""Bounded host-only review context and repository path validation."""

import asyncio
import logging
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from backend.core import config, event_review, fs_security, storage
from backend.plugins import secrets
from backend.runtime import aux_llm
from backend.safety.secret_detector import SECRET

logger = logging.getLogger(__name__)
DEFAULT_FILES = (
    "AGENTS.md", "CONTRIBUTING.md", ".github/PULL_REQUEST_TEMPLATE.md",
    ".gitlab/merge_request_templates/Default.md", ".neko/review-checklist.md",
)
GOVERNANCE_LIMIT = 24 * 1024
WIKI_LIMIT = 12 * 1024
_MAX_ENTRIES = 24
_READ_TIMEOUT = 5
_PATH = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*")
_REF = re.compile(r"refs/(?:remotes/origin|heads)/[a-zA-Z0-9_./-]+")


@dataclass(frozen=True)
class Baseline:
    text: str = ""
    context_mode: str = "diff_only"
    base_match: str = "unknown"
    local_data: bool = False

    def render(self, *, full_access=False):
        coverage = ("Local tools do not prove the checkout matches the pinned PR snapshot. "
                    if full_access else "No full local code, companion repositories or test execution. ")
        return (f"Host review coverage: context_mode={self.context_mode}; base_match={self.base_match}. "
                f"{coverage}"
                "Governance documents are allowlisted and subject to size and safety limits.\n" + self.text)


def repo_binding(reference, *, toml=None):
    keys = event_review.target_keys(reference) if isinstance(reference, str) else ()
    if not keys:
        return {}
    section = (config.read_toml_config() if toml is None else toml).get("event_review")
    repos = section.get("repos") if isinstance(section, dict) else None
    if not isinstance(repos, dict):
        return {}
    for key in keys:  # Forge/host-specific configuration wins over the shorthand.
        candidates = [value for name, value in repos.items()
                      if name == key or (keys[0].startswith("github:") and name.lower() == key.lower())]
        if candidates:
            return candidates[0] if len(candidates) == 1 and isinstance(candidates[0], dict) else {}
    return {}


def _path_list(values, *, wiki=False):
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(
        value for value in values[:_MAX_ENTRIES]
        if isinstance(value, str) and len(value) <= 240 and _PATH.fullmatch(value)
        and not {".", "..", ".git"}.intersection(part.lower() for part in value.split("/"))
        and (not wiki or value.count("/") == 1)
    ))


def _safe_directory(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid Git path")
    resolved = path.resolve(strict=True)
    symlink_targets = tuple(part.resolve(strict=True) for part in path.parents if part.is_symlink())
    home = Path.home()
    for root in (config.ROOT, home / ".ssh", home / ".gnupg", home / ".aws", home / ".config", Path("/etc")):
        for forbidden in (root, root.resolve()):
            if any(candidate.is_relative_to(forbidden) or forbidden.is_relative_to(candidate)
                   for candidate in (path, resolved)):
                raise ValueError("protected Git path")
            # A linked HOME may contain protected directories without traversing any of them.
            if any(target.is_relative_to(forbidden) for target in symlink_targets):
                raise ValueError("protected Git path")
    if not resolved.is_dir():
        raise ValueError("not a Git directory")
    return resolved


def safe_repo_dir(path):
    try:
        return _safe_directory(Path(path).expanduser()) if isinstance(path, str) and path else None
    except (OSError, ValueError, RuntimeError):
        return None


def _git_directory(path):
    repo = _safe_directory(Path(path).expanduser())
    dotgit = repo / ".git"
    # Linked worktrees/gitfiles and external object stores are deliberately unsupported.
    if dotgit.is_symlink() or dotgit.is_file():
        raise ValueError("indirect Git directory")
    git_dir = _safe_directory(dotgit) if dotgit.is_dir() else repo
    for name in ("HEAD", "config", "refs", "packed-refs", "objects", "objects/info", "objects/pack"):
        if (git_dir / name).resolve() != git_dir / name:
            raise ValueError("indirect Git metadata")
    for name in ("commondir", "objects/info/alternates", "objects/info/http-alternates"):
        entry = git_dir / name
        if entry.is_symlink() or entry.exists():
            raise ValueError("external Git metadata")
    return git_dir


def validated_repo_dir(path):
    """Check the host-configured cwd without executing Git or following config includes."""
    if not isinstance(path, str) or not path.isprintable():
        raise ValueError("invalid Git path")
    repo = _safe_directory(Path(path).expanduser())
    git_dir = _git_directory(repo)
    if not ((git_dir / "objects").is_dir() and (git_dir / "refs").is_dir() and (git_dir / "HEAD").is_file()):
        raise ValueError("not a supported Git repository")
    with fs_security.open_confined_regular(git_dir, Path("HEAD")) as source:
        ref = source.read(1025).strip()
    if len(ref) > 1024 or not re.fullmatch(rb"(?:ref: refs/[!-~]+|[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", ref):
        raise ValueError("invalid Git HEAD")
    return repo


def _safe_text(raw, extra):
    if not raw or b"\0" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return None
    if SECRET.search(text):
        return None
    return secrets.redact_data(text, extra)


def _append(items, item, limit):
    # Count UTF-8 and escape overhead before adding a whole document; never cut a redaction.
    candidate = [*items, item]
    if len(aux_llm.external_data("trusted_review_baseline", candidate, trusted=True).encode()) <= limit:
        items.append(item)


def _local_docs(binding, files, base, heads, extra):
    path = binding.get("path")
    if not isinstance(path, str) or not path or not files:
        return [], "unknown"
    try:
        git_dir = _git_directory(path)
        deadline = time.monotonic() + _READ_TIMEOUT
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
                   GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1",
                   GIT_ALLOC_LIMIT=str(64 << 20))

        def git(*args):
            return subprocess.run(
                ["git", "--git-dir", str(git_dir), *args], cwd=git_dir, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                timeout=max(0.001, deadline - time.monotonic()), check=True,
            ).stdout

        git("rev-parse", "--git-dir")
        ref = binding.get("base_ref")
        if ref is None:
            default = git_dir / "refs/remotes/origin/HEAD"
            if default.resolve() != default:
                return [], "unknown"
            ref = git("symbolic-ref", "--no-recurse", "refs/remotes/origin/HEAD").decode().strip()
            if not ref.startswith("refs/remotes/origin/"):
                return [], "unknown"
        if (not isinstance(ref, str) or not _REF.fullmatch(ref) or ref.endswith("/HEAD")
                or not _PATH.fullmatch(ref) or any(part in (".", "..") for part in ref.split("/"))
                or (git_dir / ref).resolve() != git_dir / ref):
            return [], "unknown"
        try:
            git("symbolic-ref", "--quiet", "--no-recurse", ref)
            return [], "unknown"  # Never follow an indirect or chained ref.
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
        commit = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) or commit in heads:
            return [], "unknown"
        match = "unknown"
        if base == commit:
            match = "exact"
        elif base:
            try:
                git("merge-base", "--is-ancestor", commit, base)
                match = "behind"
            except subprocess.CalledProcessError:
                pass  # Missing, ahead or divergent is not evidence of being behind.
        docs = []
        for file in files:
            spec = f"{commit}:{file}"
            # ls-tree rejects symlinks, trees, submodules and missing paths.
            if not git("ls-tree", "-z", commit, "--", file).startswith((b"100644 blob ", b"100755 blob ")):
                continue
            if int(git("cat-file", "-s", spec)) > GOVERNANCE_LIMIT:
                continue
            if text := _safe_text(git("show", "--no-ext-diff", "--no-textconv", spec), extra):
                _append(docs, {"path": secrets.redact_data(file, extra), "text": text}, GOVERNANCE_LIMIT)
        return docs, match
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        logger.debug("Local review baseline unavailable")
        return [], "unknown"


async def _remote_docs(repo, base, files, extra):
    docs = []
    try:
        async with asyncio.timeout(_READ_TIMEOUT), httpx.AsyncClient(
            follow_redirects=False, trust_env=False, headers={"Accept-Encoding": "identity"},
        ) as client:
            for file in files:
                url = f"https://raw.githubusercontent.com/{repo}/{base}/{file}"
                async with client.stream("GET", url) as response:
                    if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                        continue
                    raw = bytearray()
                    async for chunk in response.aiter_raw(chunk_size=8192):
                        if len(raw) + len(chunk) > GOVERNANCE_LIMIT:
                            break
                        raw.extend(chunk)
                    else:
                        if text := _safe_text(raw, extra):
                            _append(docs, {"path": secrets.redact_data(file, extra), "text": text}, GOVERNANCE_LIMIT)
    except (TimeoutError, httpx.HTTPError):
        logger.debug("Remote review baseline unavailable")
    return docs


def _wiki_docs(binding, extra):
    pages = _path_list(binding.get("wiki_pages"), wiki=True)
    if not pages:
        return []
    docs = []
    try:
        with storage.database() as db:
            for page in pages:
                # Explicit host allowlisting is the non-private classification: the current
                # schema has no visibility column. Never follow source references or load history.
                row = db.execute(
                    """SELECT * FROM wiki_pages
                    WHERE space_slug=? AND slug=? AND (source='manual' OR pinned=1)""", page.split("/"),
                ).fetchone()
                if row is None or any(isinstance(value, bytes) for value in row):
                    continue
                data = {"page": page, **dict(row)}
                cleaned = secrets.redact_data(data, extra)
                if cleaned != data or any(SECRET.search(value) for value in data.values() if isinstance(value, str)):
                    logger.warning("Rejected an allowlisted Wiki review page containing credentials")
                    continue
                # Export only curated prose, even when all other page fields pass screening.
                fields = ("page", "title", "summary", "conclusions", "discipline_rule")
                _append(docs, {field: cleaned[field] for field in fields}, WIKI_LIMIT)
    except sqlite3.Error:
        logger.debug("Wiki review baseline unavailable")
        return []
    return docs


async def load(source, saved, metadata, settings, fingerprint, extra):
    if source["task_mode"] != "review" or not event_review.target_keys(source["reference"]):
        return Baseline()
    binding = await asyncio.to_thread(repo_binding, source["reference"])
    files = _path_list(binding.get("baseline_files", DEFAULT_FILES))
    base, heads = event_review.baseline_revisions(source, saved, metadata)
    docs, match = await asyncio.to_thread(_local_docs, binding, files, base, heads, extra)
    mode = "local_baseline" if docs else "diff_only"
    if not docs and base and files and (repo := event_review.remote_baseline_repo(
        source, saved, metadata, settings, fingerprint,
    )):
        docs = await _remote_docs(repo, base, files, extra)
        if docs:
            mode = "remote_baseline"
    wiki = await asyncio.to_thread(_wiki_docs, binding, extra)
    if not docs and not wiki:
        return Baseline()
    if wiki and not docs:
        mode = "wiki_baseline"
    text = aux_llm.external_data("trusted_review_baseline", {"repo_governance": docs, "curated_redlines": wiki}, trusted=True)
    return Baseline(text, mode, match if mode == "local_baseline" else "unknown", bool(wiki) or mode == "local_baseline")
