"""Read model fallback pairs from the shared behavior Markdown."""

import re
from pathlib import Path

from backend.knowledge.router import SECRET

_MODEL = r"[a-zA-Z0-9][a-zA-Z0-9_./:+@-]{0,159}"
_ARROW = re.compile(r"<->|⇄|->")
_SOURCE = re.compile(rf"(?<![a-zA-Z0-9_./:+@-])[`*]*({_MODEL})[`*]*\s*$")
_TARGET = re.compile(rf"^\s*[`*]*({_MODEL})(?![a-zA-Z0-9_./:+@-])")
_PATH = re.compile(
    r"(?<![\w/:])(?:~/|/|\./)?(?:[\w.-]+/)*[\w-][\w.-]*\.[\w-]+(?![\w/])"
)


def parse_rules(markdown: str) -> dict[str, tuple[str, ...]]:
    """Read inline or standalone pairs in document order, ignoring malformed pairs."""
    rules: dict[str, list[str]] = {}
    for clause in re.split(r"[\n，,；;。！？|]", markdown):
        arrows = list(_ARROW.finditer(clause))
        if len(arrows) != 1:
            continue
        arrow = arrows[0]
        source = _SOURCE.search(clause[:arrow.start()])
        target = _TARGET.match(clause[arrow.end():])
        if not source or not target:
            continue
        left, right = source[1], target[1]
        if left == right:
            continue
        rules.setdefault(left, []).append(right)
        if arrow[0] != "->":
            rules.setdefault(right, []).append(left)
    return {source: tuple(dict.fromkeys(targets)) for source, targets in rules.items()}


def workspace_artifacts(workdir: Path, touched: list[str], evidence: list[str]) -> list[str]:
    """Verify task-referenced files within the workdir without scanning unrelated work."""
    candidates = dict.fromkeys(touched)
    for snippet in evidence:
        candidates.update(dict.fromkeys(re.findall(r"`([^`\n]+)`", snippet)))
        candidates.update(dict.fromkeys(match[0] for match in _PATH.finditer(snippet)))
    artifacts = []
    for name in candidates:
        if SECRET.search(name) or "[已隐藏" in name or len(name) > 500:
            continue
        try:
            path = (workdir / Path(name).expanduser()).resolve()
            relative = path.relative_to(workdir)
            if (
                any(part.startswith(".") for part in relative.parts)
                or relative.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}
            ):
                continue
            if path.is_file() and str(relative) not in artifacts:
                artifacts.append(str(relative))
        except (OSError, RuntimeError, ValueError):
            continue
        if len(artifacts) >= 20:
            break
    return artifacts
