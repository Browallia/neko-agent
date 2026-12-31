"""Host-owned opt-in for bounded review tools; never infer identity from prose."""

import re

DEFAULTS = dict(trusted_event_source="", trusted_event_repos="", trusted_event_authors="")
_LOGIN = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?"
_REPO_NAME = r"[a-zA-Z0-9_.-]{1,100}"
_REPO = rf"{_LOGIN}/{_REPO_NAME}"
_PR = re.compile(rf"github:github\.com:({_REPO}):mr:([1-9][0-9]*)")
_TARGET = re.compile(
    r"(github|gitlab):([a-zA-Z0-9.-]+(?::[0-9]{1,5})?):"
    r"([a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+):mr:([1-9][0-9]*)"
)
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_TITLE_PR = re.compile(
    rf"(?<![\w/.-])(?:https://github\.com/({_REPO})/pull/([1-9][0-9]*)|"
    rf"({_REPO}|{_REPO_NAME})?#([1-9][0-9]*))(?![\w/-])", re.IGNORECASE | re.ASCII,
)


def target(reference):
    if match := _PR.fullmatch(reference or ""):
        return match[1].lower(), match[2]
    return None


def title_target(title):
    """Extract an unambiguous title hint; abbreviated repos cannot match a full ref."""
    targets = {((url_repo or ref_repo).lower(), url_num or ref_num)
               for url_repo, url_num, ref_repo, ref_num in _TITLE_PR.findall(title)}
    return next(iter(targets)) if len(targets) == 1 else None


def _valid(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) and value.split("/")[-1] not in (".", "..")


def names(value, key):
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("无效的信任列表")
    entries = [v.strip(" ") for v in value.split(",") if v.strip(" ")]
    pattern = _REPO if key == "trusted_event_repos" else _LOGIN
    if not all(_valid(v, pattern) for v in entries):
        raise ValueError("请用英文逗号分隔完整仓库名或账号，不含链接和通配符")
    return tuple(dict.fromkeys(v.lower() for v in entries))


def sources(host):
    if not host:
        return {}
    return {f"{pid}@{pkg.fingerprint}": f"{pkg.manifest['name']} ({pid})"
            for pid, pkg in list(host.packages.items()) if pkg.enabled and (pkg.official or pkg.approved)
            and callable(getattr(pkg.instance, "fetch_event_context", None))}


def snapshot(facts, refs, fingerprint):
    """Old batches remain plain reference lists; no mutable inbox lookup after claim."""
    ctx = facts.get("review_context")
    if (len(refs) != 1 or not isinstance(ctx, dict) or ctx.get("reference") != refs[0]
            or not fingerprint or not _valid(ctx.get("head_sha"), _SHA)):
        return refs
    selected = {k: ctx[k] for k in ("head_sha", "prev_sha", "base_sha") if _valid(ctx.get(k), _SHA)}
    identity = {key: ctx[key] for key, pattern in (("head_repo", _REPO), ("author", _LOGIN))
                if _valid(ctx.get(key), pattern)}
    return {refs[0]: {"context": selected, "fingerprint": fingerprint, "identity": identity}}


def trusted(source, saved, metadata, settings, fingerprint):
    ref = source["reference"]
    context = saved.get("context")
    if (source["task_mode"] != "review" or source["dispatch_key"] != f"event:{source['message_id']}:triage"
            or not (match := _PR.fullmatch(ref)) or saved.get("fingerprint") != fingerprint
            or settings.get("trusted_event_source") != f"{source['plugin_id']}@{fingerprint}"
            or not isinstance(metadata, dict) or metadata.get("ref") != ref
            # Older sources do not report visibility. An explicit private/invalid flag always vetoes opt-in.
            or metadata.get("private", False) is not False
            or not isinstance(context, dict) or not _valid(context.get("head_sha"), _SHA)
            or metadata.get("head_sha") != context["head_sha"]):
        return False
    repo, author = metadata.get("head_repo"), metadata.get("author")
    if (not (_valid(repo, _REPO) and _valid(author, _LOGIN))
            or saved.get("identity") != {"head_repo": repo, "author": author}):
        return False
    try:
        repos = names(settings["trusted_event_repos"], "trusted_event_repos")
        authors = names(settings["trusted_event_authors"], "trusted_event_authors")
        return (repo.lower() == match[1].lower() and repo.lower() in repos) or author.lower() in authors
    except (ValueError, KeyError):
        return False


def target_keys(reference):
    """Derive config keys only from the selection persisted by the host."""
    match = _TARGET.fullmatch(reference)
    if not match:
        return ()
    forge, host, repo, _ = match.groups()
    if any(part in (".", "..") for part in repo.split("/")):
        return ()
    return (f"{forge}:{host.lower()}:{repo}", repo)


def baseline_revisions(source, saved, metadata):
    """An advertised base is usable only if the claimed and fetched revisions agree."""
    context = saved.get("context")
    context = context if isinstance(context, dict) else {}
    metadata = metadata if isinstance(metadata, dict) and metadata.get("ref") == source["reference"] else {}
    heads = {value.lower() for value in (context.get("head_sha"), metadata.get("head_sha"))
             if _valid(value, _SHA)}
    base = context.get("base_sha")
    if (not _valid(base, _SHA) or not _valid(context.get("head_sha"), _SHA)
            or not _valid(metadata.get("base_sha"), _SHA) or not _valid(metadata.get("head_sha"), _SHA)
            or base.lower() != metadata["base_sha"].lower()
            or context["head_sha"].lower() != metadata["head_sha"].lower() or base.lower() in heads):
        return None, heads
    return base.lower(), heads


def remote_baseline_repo(source, saved, metadata, settings, fingerprint):
    """Remote reads are stricter than author-based public-web opt-in."""
    if (source["dispatch_key"] != f"event:{source['message_id']}:triage"
            or not (match := _PR.fullmatch(source["reference"]))
            or saved.get("fingerprint") != fingerprint
            or settings.get("trusted_event_source") != f"{source['plugin_id']}@{fingerprint}"
            or not isinstance(metadata, dict) or metadata.get("private") is not False):
        return None
    try:
        allowed = names(settings.get("trusted_event_repos", ""), "trusted_event_repos")
    except ValueError:
        return None
    repo = match[1].lower()
    return repo if repo in allowed else None
