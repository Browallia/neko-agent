"""Local Markdown skills and plugin-bundled read-only skills."""

import json
import os
import re
import tempfile
from datetime import UTC, datetime

import yaml
from fastapi import HTTPException

from backend.core import events, i18n, storage
from backend.knowledge.router import SECRET

USER_SLUG = re.compile(r"[A-Za-z0-9_-]{1,64}")
PLUGIN_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{2,47}:[A-Za-z0-9_-]{1,64}")
DISABLED_PLUGIN_SKILLS_KEY = "disabled_plugin_skills"
PROMPT_INDEX_TOTAL_BUDGET = 3200
PROMPT_INDEX_USER_FLOOR = 1600


def _collapse_line(value: str, limit: int) -> str:
    single = " ".join(str(value).split()).strip()
    return single[:limit]


def parse_skill_markdown(text: str, *, fallback_slug: str = "") -> dict | None:
    """Parse either Neko single-line JSON comment header or YAML frontmatter."""
    if not isinstance(text, str) or "\x00" in text:
        return None
    normalized = text.lstrip("\ufeff")
    # Format 1: Neko single-line JSON comment header
    if normalized.startswith("<!-- "):
        newline = normalized.find("\n")
        if newline == -1:
            return None
        header = normalized[:newline].rstrip("\r")
        if not header.endswith(" -->"):
            return None
        try:
            fields = json.loads(header[5:-4])
        except ValueError:
            return None
        if not isinstance(fields, dict):
            return None
        title = fields.get("title")
        trigger = fields.get("trigger")
        executor = fields.get("executor", "main")
        content = normalized[newline + 1 :]
        if not all(isinstance(v, str) for v in (title, trigger, executor)):
            return None
        return {
            "title": title,
            "trigger": trigger,
            "executor": executor,
            "content": content,
        }

    # Format 2: Community YAML Frontmatter (--- ... ---)
    lines = normalized.splitlines(keepends=True)
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, min(len(lines), 120)):
            if lines[idx].strip() in ("---", "..."):
                end_idx = idx
                break
        if end_idx is not None:
            front = "".join(lines[1:end_idx])
            body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")
            try:
                meta = yaml.safe_load(front)
            except yaml.YAMLError:
                return None
            if not isinstance(meta, dict):
                return None
            raw_title = meta.get("title") or meta.get("name") or fallback_slug
            raw_trigger = meta.get("trigger") or meta.get("description") or ""
            raw_executor = meta.get("executor") or "main"
            if not isinstance(raw_title, str) or not isinstance(raw_trigger, str) or not isinstance(raw_executor, str):
                return None
            title = _collapse_line(raw_title, 80)
            trigger = _collapse_line(raw_trigger, 160)
            executor = _collapse_line(raw_executor, 40) or "main"
            if not title or not trigger or not body.strip():
                return None
            return {
                "title": title,
                "trigger": trigger,
                "executor": executor,
                "content": body,
            }
    return None


def is_plugin_slug(slug: str) -> bool:
    return isinstance(slug, str) and bool(PLUGIN_SLUG.fullmatch(slug))


def path_for(slug):
    folder = storage.MEM / "skills"
    if (
        not isinstance(slug, str)
        or not USER_SLUG.fullmatch(slug)
        or SECRET.search(slug)
        or folder.is_symlink()
    ):
        raise HTTPException(422, "无效的 Skill 标识")
    path = folder / f"{slug}.md"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise HTTPException(422, "无效的 Skill 文件")
    return path


def validate(title, trigger, executor, content):
    for value, limit in ((title, 80), (trigger, 160), (executor, 40), (content, 12000)):
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > limit
            or SECRET.search(value)
            or "\x00" in value
        ):
            raise HTTPException(422, "Skill 字段为空、过长或包含敏感信息")
    if any(
        len(x.splitlines()) != 1 or x != x.strip() for x in (title, trigger, executor)
    ):
        raise HTTPException(422, "Skill 索引字段必须为单行")


def disabled_plugin_skills() -> set[str]:
    try:
        with storage.database() as db:
            return _disabled_plugin_skills(db)
    except Exception:
        return set()


def _disabled_plugin_skills(db) -> set[str]:
    row = db.execute(
        "SELECT value FROM settings WHERE key=?", (DISABLED_PLUGIN_SKILLS_KEY,),
    ).fetchone()
    if not row:
        return set()
    try:
        raw = json.loads(row["value"])
    except (ValueError, TypeError):
        return set()
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if isinstance(item, str) and is_plugin_slug(item)}


def set_plugin_skill_enabled(canonical_slug: str, enabled: bool) -> dict:
    if not is_plugin_slug(canonical_slug):
        raise HTTPException(422, "仅支持独立开关插件内置 Skill")
    from backend.plugins import manager as plugin_manager

    plugin_id, local_slug = canonical_slug.split(":", 1)
    plugin_map = _plugin_skill_records()
    record = plugin_map.get(canonical_slug)
    host = plugin_manager.host()
    pkg = host.packages.get(plugin_id) if host else None
    declared_view = None
    if not record and pkg and host:
        declared_view = next(
            (item for item in host.package_skills_view(pkg) if item["slug"] == canonical_slug),
            None,
        )
    if not record and not declared_view:
        raise HTTPException(404, "插件 Skill 不存在或未安装")
    disabled = disabled_plugin_skills()
    if enabled:
        disabled.discard(canonical_slug)
    else:
        disabled.add(canonical_slug)
    with storage.database() as db:
        db.execute(
            """INSERT INTO settings(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (DISABLED_PLUGIN_SKILLS_KEY, json.dumps(sorted(disabled))),
        )
    events.publish("skills", canonical_slug)
    events.publish("plugins", plugin_id)
    user_slugs = _user_skill_slugs()
    if record:
        return _plugin_record_to_dict(
            record,
            index_only=False,
            disabled=disabled,
            user_slugs=user_slugs,
        )
    return {
        "slug": canonical_slug,
        "local_slug": local_slug,
        "title": declared_view["title"],
        "trigger": declared_view["trigger"],
        "executor": declared_view["executor"],
        "updated_at": datetime.now(UTC).isoformat(),
        "source": "plugin",
        "read_only": True,
        "source_plugin_id": plugin_id,
        "source_plugin_name": pkg.manifest.get("name", plugin_id) if pkg else plugin_id,
        "priority": declared_view["priority"],
        "enabled": canonical_slug not in disabled,
        "overridden_by_user": local_slug in user_slugs,
        "content": "",
    }


def _plugin_skill_records():
    from backend.plugins import manager as plugin_manager

    host = plugin_manager.host()
    if not host:
        return {}
    return host.skills()


def _user_skill_slugs() -> set[str]:
    folder = storage.MEM / "skills"
    if folder.is_symlink() or not folder.is_dir():
        return set()
    return {p.stem for p in folder.glob("*.md") if USER_SLUG.fullmatch(p.stem)}


def _missing_skill(db=None):
    if db is not None:
        return HTTPException(404, i18n.ui_text(db, "skill.missing"))
    with storage.database() as conn:
        return HTTPException(404, i18n.ui_text(conn, "skill.missing"))


def _read_user_skill(slug: str, *, index_only: bool = False, db=None) -> dict:
    path = path_for(slug)
    try:
        if path.stat().st_size > 65536:
            raise ValueError
        with path.open(encoding="utf8") as stream:
            header = stream.readline(4096)
            if not header.startswith("<!-- ") or not header.endswith(" -->\n"):
                raise ValueError
            content = None if index_only else stream.read()
        fields = json.loads(header[5:-5])
        info = {k: fields[k] for k in ("title", "trigger", "executor")}
        validate(**info, content=content if not index_only else "-")
        updated = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
        if not index_only:
            info["content"] = content
        return dict(
            info,
            slug=slug,
            updated_at=updated,
            source="user",
            read_only=False,
            source_plugin_id=None,
            source_plugin_name=None,
            enabled=True,
            overridden_by_user=False,
        )
    except FileNotFoundError:
        raise _missing_skill(db) from None
    except (ValueError, TypeError, KeyError):
        raise HTTPException(422, "Skill 文件格式错误") from None


def _plugin_record_to_dict(
    record,
    *,
    index_only: bool = False,
    disabled: set[str] | None = None,
    user_slugs: set[str] | None = None,
) -> dict:
    disabled_set = disabled if disabled is not None else disabled_plugin_skills()
    overridden = (
        record.slug in user_slugs
        if user_slugs is not None
        else record.slug in _user_skill_slugs()
    )
    item = {
        "slug": record.canonical_slug,
        "local_slug": record.slug,
        "title": record.title,
        "trigger": record.trigger,
        "executor": record.executor,
        "updated_at": record.updated_at,
        "source": "plugin",
        "read_only": True,
        "source_plugin_id": record.plugin_id,
        "source_plugin_name": record.plugin_name,
        "priority": record.priority,
        "enabled": record.canonical_slug not in disabled_set,
        "overridden_by_user": overridden,
    }
    if not index_only:
        item["content"] = record.content
    return item


def read_skill(slug, *, index_only=False, db=None):
    if not isinstance(slug, str) or not slug.strip():
        raise HTTPException(422, "无效的 Skill 标识")

    # Direct plugin canonical slug: <plugin_id>:<slug>
    if is_plugin_slug(slug):
        record = _plugin_skill_records().get(slug)
        if not record:
            raise _missing_skill(db)
        return _plugin_record_to_dict(record, index_only=index_only, disabled=_disabled_plugin_skills(db) if db is not None else disabled_plugin_skills())

    # User skill always takes precedence
    try:
        return _read_user_skill(slug, index_only=index_only, db=db)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise

    # Fallback: unique short slug match in active plugin skills
    if USER_SLUG.fullmatch(slug):
        disabled = _disabled_plugin_skills(db) if db is not None else disabled_plugin_skills()
        matches = [
            rec
            for rec in _plugin_skill_records().values()
            if rec.slug == slug and rec.canonical_slug not in disabled
        ]
        if len(matches) == 1:
            return _plugin_record_to_dict(
                matches[0], index_only=index_only, disabled=disabled
            )
    raise _missing_skill(db)


def list_skills(*, include_plugins: bool = True, db=None):
    user_items = []
    folder = storage.MEM / "skills"
    user_slugs = set()
    if not folder.is_symlink():
        for path in folder.glob("*.md"):
            try:
                item = _read_user_skill(path.stem, index_only=True)
            except (HTTPException, OSError):
                continue
            user_items.append(item)
            user_slugs.add(item["slug"])
    user_items.sort(key=lambda i: i["updated_at"], reverse=True)
    if not include_plugins:
        return user_items

    disabled = _disabled_plugin_skills(db) if db is not None else disabled_plugin_skills()
    plugin_items = [
        _plugin_record_to_dict(
            record, index_only=True, disabled=disabled, user_slugs=user_slugs
        )
        for record in _plugin_skill_records().values()
    ]
    plugin_items.sort(key=lambda i: (i["priority"], i["slug"]))
    return [*user_items, *plugin_items]


def save_skill(slug, title, trigger, executor, content, *, create_only=False):
    if is_plugin_slug(slug):
        raise HTTPException(403, "插件内置 Skill 为只读，请复制为自定义 Skill 后编辑")
    path = path_for(slug)
    validate(title, trigger, executor, content)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = json.dumps(
        dict(title=title, trigger=trigger, executor=executor), ensure_ascii=False
    )
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf8", delete=False
    ) as tmp:
        try:
            tmp.write(f"<!-- {header} -->\n{content}")
            tmp.close()
            if create_only:
                os.link(tmp.name, path)
            else:
                os.replace(tmp.name, path)
        except FileExistsError:
            raise HTTPException(409, "同名 Skill 已存在") from None
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
    events.publish("skills", slug)
    return _read_user_skill(slug)


def clone_plugin_skill(canonical_slug: str, target_slug: str | None = None) -> dict:
    if not is_plugin_slug(canonical_slug):
        raise HTTPException(422, "仅支持复制插件内置 Skill")
    record = _plugin_skill_records().get(canonical_slug)
    if not record:
        raise HTTPException(404, "插件 Skill 不存在")
    slug = (target_slug or record.slug).strip()
    return save_skill(
        slug,
        record.title,
        record.trigger,
        record.executor,
        record.content,
        create_only=False,
    )


def delete_skill(slug):
    if is_plugin_slug(slug):
        raise HTTPException(403, "插件内置 Skill 为只读，请停用或卸载对应插件")
    try:
        path_for(slug).unlink()
    except FileNotFoundError:
        raise _missing_skill() from None
    events.publish("skills", slug)


SKILLS_HEADING = "## Skills (call read_skill first when a skill matches)"


def prompt_index():
    all_items = list_skills(include_plugins=True)
    user_items = [item for item in all_items if item.get("source") != "plugin"]
    user_slugs = {item["slug"] for item in user_items}
    plugin_items = [
        item
        for item in all_items
        if item.get("source") == "plugin"
        and item.get("enabled", True)
        and item.get("local_slug") not in user_slugs
    ]

    user_lines = []
    used = 0
    # Guarantee user skills get priority up to PROMPT_INDEX_USER_FLOOR (and can use more if plugins don't need it).
    user_overflow = []
    for item in user_items:
        line = f"- {item['slug']} / {item['title']}: {item['trigger']}\n"
        if used + len(line) <= PROMPT_INDEX_USER_FLOOR:
            user_lines.append(line)
            used += len(line)
        else:
            user_overflow.append(line)

    # Round-robin across plugins ordered by priority so no single plugin monopolizes the remaining budget.
    by_plugin: dict[str, list[dict]] = {}
    for item in plugin_items:
        by_plugin.setdefault(item["source_plugin_id"], []).append(item)
    for bucket in by_plugin.values():
        bucket.sort(key=lambda i: (i.get("priority", 50), i["slug"]))
    plugin_order = sorted(
        by_plugin.keys(),
        key=lambda pid: (by_plugin[pid][0].get("priority", 50), pid),
    )

    plugin_lines = []
    remaining = PROMPT_INDEX_TOTAL_BUDGET - used
    index = 0
    while remaining > 0 and plugin_order:
        progressed = False
        for pid in plugin_order:
            bucket = by_plugin[pid]
            if index >= len(bucket):
                continue
            item = bucket[index]
            line = f"- {item['slug']} / {item['title']}: {item['trigger']}\n"
            if len(line) <= remaining:
                plugin_lines.append(line)
                remaining -= len(line)
                progressed = True
        if not progressed:
            break
        index += 1

    # If remaining budget still exists after plugins, allow overflow user skills in.
    for line in user_overflow:
        if len(line) <= remaining:
            user_lines.append(line)
            remaining -= len(line)

    lines = [*user_lines, *plugin_lines]
    return (
        SKILLS_HEADING + "\n" + "".join(lines)
        if lines
        else ""
    )
