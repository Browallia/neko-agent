"""Index and describe bundled plugin skills."""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType

from backend.core import events
from backend.plugins.manifest import (
    MAX_BUNDLED_SKILL_BYTES,
    matches_config,
    normalize_bundled_skill,
    skill_path,
)
from backend.plugins.models import Package, PluginSkillRecord, is_package_ready

logger = logging.getLogger(__name__)


class SkillBridge:
    def __init__(self):
        self.records: dict[str, PluginSkillRecord] = {}

    @staticmethod
    def _parse_bundled_skill(raw_bytes: bytes, fallback_slug: str) -> dict | None:
        from backend.knowledge import skills as knowledge_skills

        if len(raw_bytes) > MAX_BUNDLED_SKILL_BYTES:
            return None
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None
        parsed = knowledge_skills.parse_skill_markdown(
            text, fallback_slug=fallback_slug
        )
        if not parsed:
            return None
        try:
            knowledge_skills.validate(
                parsed["title"],
                parsed["trigger"],
                parsed["executor"],
                parsed["content"],
            )
        except Exception:
            return None
        return parsed

    def rebuild_skills(self, *, packages):
        previous_keys = set(self.records)
        previous_signatures = {
            k: (v.title, v.trigger, v.executor, v.priority, v.content)
            for k, v in self.records.items()
        }
        rebuilt: dict[str, PluginSkillRecord] = {}
        now_iso = datetime.now(UTC).isoformat()
        for package in packages.values():
            if not is_package_ready(package):
                continue
            declared = package.manifest.get("bundled_skills", [])
            if not declared or "skills" not in package.manifest.get("capabilities", []):
                continue
            for raw_entry in declared:
                entry = normalize_bundled_skill(raw_entry)
                if not entry or not skill_path(entry["path"]):
                    continue
                if entry["match_config"] and not matches_config(
                    entry["match_config"], package.config
                ):
                    continue
                raw_bytes = package.files.get(entry["path"])
                if raw_bytes is None:
                    logger.warning(
                        "插件 %s 缺少内置 Skill 文件：%s", package.id, entry["path"]
                    )
                    continue
                parsed = self._parse_bundled_skill(raw_bytes, entry["slug"])
                if not parsed:
                    logger.warning(
                        "插件 %s 内置 Skill 格式或内容校验失败：%s",
                        package.id,
                        entry["path"],
                    )
                    continue
                canonical = f"{package.id}:{entry['slug']}"
                existing = self.records.get(canonical)
                rebuilt[canonical] = PluginSkillRecord(
                    canonical_slug=canonical,
                    slug=entry["slug"],
                    plugin_id=package.id,
                    plugin_name=package.manifest.get("name", package.id),
                    path=entry["path"],
                    priority=entry["priority"],
                    title=parsed["title"],
                    trigger=parsed["trigger"],
                    executor=parsed["executor"],
                    content=parsed["content"],
                    updated_at=existing.updated_at if existing else now_iso,
                )
        self.records = rebuilt
        new_signatures = {
            k: (v.title, v.trigger, v.executor, v.priority, v.content)
            for k, v in rebuilt.items()
        }
        if previous_keys != set(rebuilt) or previous_signatures != new_signatures:
            events.publish("skills")

    def skills(self) -> Mapping[str, PluginSkillRecord]:
        return MappingProxyType(self.records)

    def package_skills_view(self, package: Package) -> list[dict]:
        from backend.knowledge import skills as knowledge_skills

        declared = package.manifest.get("bundled_skills", [])
        if not declared or "skills" not in package.manifest.get("capabilities", []):
            return []
        disabled = knowledge_skills.disabled_plugin_skills()
        user_slugs = knowledge_skills._user_skill_slugs()
        items = []
        for raw_entry in declared:
            entry = normalize_bundled_skill(raw_entry)
            if not entry:
                continue
            canonical = f"{package.id}:{entry['slug']}"
            active_record = self.records.get(canonical)
            if active_record:
                title = active_record.title
                trigger = active_record.trigger
                executor = active_record.executor
                active = True
            else:
                raw_bytes = package.files.get(entry["path"])
                parsed = (
                    self._parse_bundled_skill(raw_bytes, entry["slug"])
                    if raw_bytes is not None
                    else None
                )
                title = parsed["title"] if parsed else entry["slug"]
                trigger = parsed["trigger"] if parsed else ""
                executor = parsed["executor"] if parsed else "main"
                active = False
            items.append(
                {
                    "slug": canonical,
                    "local_slug": entry["slug"],
                    "title": title,
                    "trigger": trigger,
                    "executor": executor,
                    "priority": entry["priority"],
                    "enabled": canonical not in disabled,
                    "active": active,
                    "overridden_by_user": entry["slug"] in user_slugs,
                }
            )
        return items
