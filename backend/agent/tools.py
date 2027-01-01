"""Main conversation tool dispatch and domain operations."""

import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from datetime import date
from pathlib import Path

from fastapi import HTTPException

from backend.agent import checks, decisions, memory_trust, preferences, taint_policy
from backend.agent.tool_schemas import PREFERENCE_TOOLS
from backend.core import config, i18n, media, storage, todos
from backend.core.storage import (
    database,
    get_settings,
    propose_memory,
    read_profile,
    search_memory,
    write_profile,
)
from backend.knowledge import echoes, routines, semantic_router, skills, topics, wiki
from backend.knowledge.router import SECRET
from backend.runtime import continuations, subtasks
from backend.runtime.app_task_tools import GLOBAL_TASK_TOOLS, TASK_INTERVENTIONS
from backend.runtime.provider_registry import registry as runtime_registry

logger = logging.getLogger(__name__)


def checked_text(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or SECRET.search(value)
        or "\0" in value
    ):
        raise ValueError("内容为空或含敏感信息")
    return value.strip()


def edit_profile(args, *, source=None, db=None):
    scope = args.get("scope")
    if scope not in ("profile", "behavior"):
        raise ValueError("未知画像范围")
    text = storage.read_behavior() if scope == "behavior" else read_profile()
    lines = text.splitlines()
    action = args["action"]
    if action == "list":
        if (
            scope == "profile"
            and get_settings()["include_profile_in_cloud"].lower() != "true"
        ):
            raise ValueError("未开启画像共享")
        return {
            "scope": scope,
            "entries": [
                line[2:]
                for line in lines
                if line.startswith("- ") and not SECRET.search(line)
            ],
        }

    def entry(key):
        value = checked_text(args.get(key)).removeprefix("- ").strip()
        if not value or len(value.splitlines()) != 1:
            raise ValueError("每次仅操作一行")
        return "- " + value

    target = entry("content")
    if (
        action == "replace"
        and target not in lines
        and lines.count(entry("replacement")) == 1
    ):
        return {"scope": scope, "verified": True, "changed": False}
    if action == "add":
        if target not in lines:
            lines.append(target)
    elif action in ("remove", "replace") and lines.count(target) == 1:
        if action == "remove":
            lines.remove(target)
        else:
            replacement = entry("replacement")
            if replacement != target and replacement in lines:
                raise ValueError("新条目已存在，请核对后删除重复项")
            lines[lines.index(target)] = replacement
    else:
        raise ValueError("操作无效或条目未唯一匹配")
    updated = "\n".join(lines) + "\n"
    if len(updated) > max(8192, len(text)):
        raise ValueError("条目超过容量")
    if lines == text.splitlines():
        return {"scope": scope, "verified": True, "changed": False}
    confirmed_entry = None
    if action == "add":
        confirmed_entry = target.removeprefix("- ").strip()
    elif action == "replace":
        confirmed_entry = replacement.removeprefix("- ").strip()
    if scope == "behavior":
        storage.write_behavior(updated, source=source, confirmed_entry=confirmed_entry, db=db, actor="assistant")
    else:
        write_profile(updated, source=source, confirmed_entry=confirmed_entry, db=db, actor="assistant")
    if (storage.read_behavior() if scope == "behavior" else read_profile()) != updated:
        raise ValueError("偏好回读不一致")
    result = {"scope": scope, "verified": True, "changed": True}
    if scope == "behavior":
        result["entry_count"] = sum(line.startswith("- ") for line in lines)
        result["total_chars"] = len(updated)
    return result


def write_record(name, args, turn):
    import math

    todo = name == "manage_todo"
    action = args["action"] if todo else None
    due_at = (
        todos.normalize_due_at(args.get("due_at"))
        if action in ("create", "reschedule")
        else None
    )
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if todo and action != "create":
            mid = int(args["message_id"])
            if action == "delete":
                result = db.execute("DELETE FROM tasks WHERE source_msg_id=?", (mid,))
            elif action == "reschedule":
                if "due_at" not in args:
                    raise ValueError("请提供 due_at")
                result = todos.set_due_at(db, mid, due_at)
            else:
                status = {"complete": "done", "reopen": "todo"}[action]
                result = todos.set_status(db, mid, status)
            if not result.rowcount:
                raise ValueError("待办不存在")
            propose_memory(db, "daily")
            db.notify("message", mid)
            db.notify("topics")
            db.notify("briefing")
            result = {"message_id": mid}
            if action == "reschedule":
                result["due_at"] = due_at
            return result
        content = checked_text(
            args.get("content", turn.get("content") if todo else None)
        )
        domain = storage.redirect(db, "daily" if todo else args["domain"])
        if domain not in storage.labels(db, True):
            raise ValueError("空间不可用")
        # Reuse the source only for verbatim unlocked entries. Never overwrite chat text.
        orig_mid = turn.get("id")
        existing_todo = todos.find_active(db, content, due_at) if todo else None
        reused = bool(
            not existing_todo
            and orig_mid
            and db.execute(
                """UPDATE messages SET archived=1,domain=?
                   WHERE id=? AND content=? AND archived=0 AND coalesce(domain_locked,0)=0
                     AND (NOT ? OR NOT EXISTS(SELECT 1 FROM tasks WHERE source_msg_id=messages.id))""",
                (domain, orig_mid, content, todo),
            ).rowcount
        )
        if reused:
            mid = orig_mid
            turn["domain"] = domain
            turn["archived"] = 1
            db.notify("message", orig_mid)
        else:
            if existing_todo:
                mid = existing_todo["source_msg_id"]
            else:
                receipt = i18n.ui_text(db, "todo.added" if todo else "note.saved")
                source_mid = orig_mid if todo else None
                inserted = db.execute(
                    """INSERT INTO messages(domain,content,reply,created_at,archived,filed,system_record,context_kind,topic_id,topic_parent)
                       VALUES (?,?,?,?,1,1,1,'filing_receipt',
                         (SELECT topic_id FROM messages WHERE id=? AND domain=?),
                         (SELECT id FROM messages WHERE id=? AND domain=?)) RETURNING id,topic_id""",
                    (
                        domain,
                        content,
                        receipt,
                        subtasks.now(),
                        source_mid,
                        domain,
                        source_mid,
                        domain,
                    ),
                ).fetchone()
                mid = inserted["id"]
                storage.sync_message_fts(db, mid, content, receipt)
                if inserted["topic_id"]:
                    topics.refresh_activity(db, inserted["topic_id"])
                    db.notify("topics")
            if (
                orig_mid
                and db.execute(
                    """UPDATE messages SET domain=?, archived=1
                   WHERE id=?
                     AND coalesce(domain_locked,0)=0
                     AND (
                       domain IS NULL
                       OR trim(domain) IN ('','null','None')
                       OR (domain=? AND archived=0)
                     )""",
                    (domain, orig_mid, domain),
                ).rowcount
            ):
                turn["domain"] = domain
                turn["archived"] = 1
                db.notify("message", orig_mid)
        if todo:
            explicit_summary = todos.normalize_summary(args.get("summary"))
            context_hint = turn.get("quoted_text")
            computed_summary = todos.summarize_todo(
                content, explicit_summary, context_hint=context_hint
            )
            if existing_todo:
                if due_at is not None and existing_todo["due_at"] != due_at:
                    todos.set_due_at(db, mid, due_at)
                    db.notify("message", mid)
                else:
                    due_at = existing_todo["due_at"]
                if explicit_summary and existing_todo["summary"] != explicit_summary:
                    todos.set_summary(db, mid, explicit_summary)
                    db.notify("message", mid)
            else:
                db.execute(
                    "INSERT INTO tasks(source_msg_id,status,due_at,summary) VALUES (?,'todo',?,?)",
                    (mid, due_at, computed_summary or None),
                )
                db.notify("message", mid)
            db.notify("topics")
        elif args["category"] == "trade":
            symbol = args.get("symbol")
            db.execute(
                "INSERT OR REPLACE INTO trade_journal VALUES (?,?)",
                (mid, checked_text(symbol) if symbol else None),
            )
        elif args["category"] == "note" and domain != "life":
            db.execute(
                "INSERT OR IGNORE INTO work_notes VALUES (?)"
                if domain == "work"
                else "INSERT OR IGNORE INTO daily_notes VALUES (?)",
                (mid,),
            )
        elif args["category"] in ("expense", "health", "note"):
            amount = args.get("amount")
            if amount is not None and (
                args["category"] != "expense"
                or type(amount) not in (int, float)
                or not math.isfinite(amount)
            ):
                raise ValueError("无效金额")
            db.execute(
                "INSERT OR REPLACE INTO life_logs VALUES (?,?,?)",
                (mid, args["category"], amount),
            )
        else:
            raise ValueError("未知分类")
        propose_memory(db, domain)
        if todo:
            db.notify("briefing")
        result = {"message_id": mid, "domain": domain}
        if todo:
            result["due_at"] = due_at
            result["summary"] = computed_summary
        return result


def knowledge_tool(name, args, turn):
    data = args.copy()
    if name == "manage_space":
        action = data.pop("action")
        target = data.pop("merge_into", None)
        if action == "list":
            return wiki.list_spaces(True)
        if action == "create":
            return wiki.create_space(wiki.Space(**data))
        slug = data.pop("slug")
        if action == "merge" and not target:
            raise ValueError("缺少合并目标")
        if action in ("merge", "delete"):
            return wiki.delete_space(slug, target)
        if action in ("archive", "restore"):
            data["archived"] = action == "archive"
        if action not in ("update", "rename", "archive", "restore"):
            raise ValueError("未知操作")
        return wiki.patch_space(slug, wiki.SpacePatch(**data))
    if name == "read_wiki":
        level = data.get("level", "full")
        if data.get("page_id") is not None:
            return wiki.read_for_tool(data["page_id"], level=level, as_of=data.get("as_of"),
                                      max_chars=data.get("max_chars", 6000), include_timeline=data.get("include_timeline"))
        if level != "full" or data.get("as_of") is not None:
            raise ValueError("大纲、溯源或时光机查询需提供 page_id")
        return wiki.search_cards(data.get("space_slug"), data.get("query", ""))
    if name == "save_to_wiki":
        if not data.get("message_id"):
            if turn.get("domain"):
                data.setdefault("space_slug", turn["domain"])
            if turn.get("id") and (data.get("content") or data.get("conclusions")):
                data["message_id"] = turn["id"]
        return wiki.compile_page(wiki.Compile(**data))
    action = data.pop("action", "create")
    if action == "list":
        return echoes.list_echoes(data.get("status", "all"))
    if action == "resolve":
        return echoes.review(data.pop("echo_id"), echoes.Review(**data))
    if action != "create":
        raise ValueError("未知操作")
    if not data.get("message_id") and turn.get("domain"):
        data.setdefault("space_slug", turn["domain"])
        if turn.get("quoted_text"):
            data.setdefault("decision_quote", turn["quoted_text"])
    return echoes.create_echo(echoes.Echo(**data))


TOOL_LABELS = {
    "attach_reply_image": "附加图片",
    "web_search": "联网检索",
    "web_fetch": "网页抓取",
    "read_skill": "读取 Skill",
    "dispatch_subtask": "派发后台任务",
    "schedule_continuation": "安排自动续跑",
    "cancel_continuation": "取消自动续跑",
    "list_continuations": "查看自动续跑",
    "list_subtasks": "查看后台任务",
    "get_subtask_result": "查看任务进展",
    "cancel_subtask": "停止后台任务",
    "retry_subtask": "重试后台任务",
    "send_subtask_message": "向后台任务追加消息",
    "search_memory": "检索历史记忆",
    "list_todos": "查看待办",
    "toggle_todo": "更新待办",
    "manage_todo": "管理待办",
    "manage_profile": "管理个人画像",
    "manage_behavior": "管理交互规则",
    "check_cli": "主聊核验程序",
    "manage_routing_rule": "管理任务路由",
    "log_record": "写入记录",
    "manage_schedule": "管理定时任务",
    "update_profile": "更新个人画像",
    "manage_space": "管理空间",
    "assign_space": "归类空间",
    "read_wiki": "查阅 Wiki",
    "save_to_wiki": "写入 Wiki",
    "manage_echo": "决策复盘",
    "present_options": "生成确认选项",
}


def plugin_tool_risk(binding):
    package, tool, _ = binding
    risk = tool["risk_level"]
    if tool.get("side_effect") == "external_write":
        from backend.safety.policy import permission_level

        return permission_level("plugin", "outbound")
    if risk in ("L0", "L1") and not package.official and any(
        p == "network:private" or p.startswith("network:outbound")
        for p in package.manifest["permissions"]
    ):
        # Package permissions describe capability, not the effects of each tool.
        if tool.get("uses_network") or tool.get("side_effect") in ("write", "external_write"):
            return "L2"
        return None
    return risk


def local_plugin_write(binding, args):
    if not binding:
        return False
    _, tool, _ = binding
    # A tool capable of scheduling follow-up work keeps its own approval flow.
    continuation = {"continue_work", "continue_with"}
    return (tool.get("side_effect") == "write" and not tool.get("uses_network")
            and continuation.isdisjoint(tool.get("parameters", {}).get("properties", {}))
            and continuation.isdisjoint(args))


def execute_tool(
    name: str,
    args: dict,
    turn: dict,
    *,
    request_approval: Callable[[str, dict, dict], str] | None = None,
    plugin_only: bool = False,
    emit_reply_media: bool = True,
    model_facing: bool = False,
) -> tuple[bool, dict, str, dict | None]:
    """Execute a registered tool safely. Returns (ok, payload, summary, created_subtask)."""
    from backend.plugins import manager as plugins
    from backend.plugins.secrets import redact_data
    from backend.runtime.lead import TASK_TOOLS, owns_tasks
    from backend.safety.policy import (
        SafetyContext,
        bound_safety_context,
        get_policy_engine,
    )

    if turn.get("_plugin_event"):
        with storage.database() as db:
            error = i18n.ui_text(db, "chat.event_read_only")
        return False, {"ok": False, "error": error, "safety_denied": True}, error, None
    service = plugins.host()
    binding = service.binding(name) if service else None
    caller = bound_safety_context()
    base_ctx = caller or SafetyContext()
    # A main message also carries subtask_id once it has dispatched its first task.
    # A default SafetyContext is suitable for policy, not a global access grant.
    main = caller is not None and caller.scope_type == "main_chat" and caller.subtask_id is None
    from backend.plugins import continuation as signals

    if binding and binding[1].get("scope") == "owner":
        return False, {"ok": False, "error": "请在对应的独立会话中使用此工具"}, "工具不可用", None
    if binding and signals.main_only(binding):
        if not main or not turn.get("id") or turn.get("_background_app_mcp") or not signals.enabled(service, binding[0].id):
            return False, {"ok": False, "error": "只有主会话可以管理此关注"}, "工具不可用", None
        if args.get("continue_with") is None:
            args = {k: v for k, v in args.items() if k != "continue_with"}
    if caller is not None and not main:
        if not binding or owns_tasks(binding[0]):
            return False, {"ok": False, "error": "执行任务不能再次派发任务或管理其他会话"}, "工具不可用", None
    if (name in TASK_TOOLS or name in GLOBAL_TASK_TOOLS) and {
        "owner", "owner_id", "request_id", "dispatch_key",
    }.intersection(args):
        return False, {"ok": False, "error": "任务来源由宿主指定"}, "任务来源无效", None
    if plugin_only and binding is None:
        return False, {"ok": False, "error": "插件工具已停用或不存在"}, "插件不可用", None
    direct = bool(binding and main and caller.user_message_id and owns_tasks(binding[0])
                  and caller.user_message_id == caller.message_id == turn.get("id")
                  and "_continuation_context" not in turn and not turn.get("_background_app_mcp")
                  and not any(turn.get(k) for k in ("system_record", "callback_subtask_id", "morning_briefing", "capture_source")))
    risk = plugin_tool_risk(binding) if binding else None
    if binding:
        args = redact_data(args)
    tool_label = TOOL_LABELS.get(name, "执行操作")
    try:
        from backend.runtime.adapters.process import get_current_cancel_token
        from backend.safety.broker import get_approval_broker

        mid = turn.get("id") if isinstance(turn, dict) else None
        eff_ctx = SafetyContext(
            scope_type=base_ctx.scope_type,
            message_id=mid if mid is not None else base_ctx.message_id,
            subtask_id=base_ctx.subtask_id,
            subtask_attempt=base_ctx.subtask_attempt,
            session_key=base_ctx.session_key or "main",
            turn_key=f"msg:{mid}" if mid is not None and base_ctx.scope_type == "main_chat" else base_ctx.turn_key,
            workdir=base_ctx.workdir,
            adapter="app_tool",
            emit_event=base_ctx.emit_event,
            cancel_token=base_ctx.cancel_token or get_current_cancel_token(),
        )
        policy = get_policy_engine()
        decision = policy.evaluate(
            name,
            args if isinstance(args, dict) else {},
            cwd=eff_ctx.workdir,
            session_key=eff_ctx.session_key,
            adapter="app_tool",
            source="mcp" if binding else "app_tool",
            risk_hint=risk, direct_plugin_write=direct and local_plugin_write(binding, args),
        )
        if decision.level == "L3":
            get_approval_broker().record_audit(
                ctx=eff_ctx,
                tool_name=name,
                decision=decision,
                outcome="hard_denied",
                reason=decision.summary,
            )
            return (
                False,
                {"ok": False, "error": f"安全策略禁止执行：{decision.summary}", "safety_denied": True},
                f"已禁止：{decision.summary}",
                None,
            )
        if decision.level in ("L1", "L2"):
            if request_approval is not None:
                reason = request_approval(name, args, turn)
            else:
                broker = get_approval_broker()
                grant = broker.request_and_wait_sync(
                    name,
                    decision,
                    ctx=eff_ctx,
                    cancel_token=eff_ctx.cancel_token,
                )
                reason = ""
                if not grant.approved:
                    reason = grant.reason or "未获批准"
                elif not broker.verify_and_consume_token(grant.token, decision.fingerprint, payload=args):
                    return (
                        False,
                        {"ok": False, "error": "审批一次性令牌校验失败或已过期"},
                        "审批令牌无效",
                        None,
                    )
            if reason:
                return (
                    False,
                    {
                        "ok": False,
                        "error": f"操作未执行：{reason}",
                        "safety_denied": True,
                        "reason": reason,
                    },
                    f"已拒绝：{reason}",
                    None,
                )
        if binding:
            package = binding[0]
            plan = None
            if signals.main_only(binding):
                if not main or not mid or turn.get("_background_app_mcp") or not signals.enabled(service, package.id):
                    raise ValueError("只有主会话可以管理此关注")
                if "continue_with" in args:
                    from uuid import uuid4

                    # Arm first. The source sees only a host-issued handle, never the instruction.
                    ref = uuid4().hex
                    body = continuations.EventSchedule(wait_for_event=f"{package.id}:{ref}",
                                                       instruction=args["continue_with"])
                    plan = continuations.schedule(mid, body)
                    args = {**args, "continue_with": ref}
            external = memory_trust.plugin_is_external(binding)
            if external:
                if caller and caller.scope_type == "subtask" and caller.subtask_id and caller.subtask_attempt:
                    from backend.runtime.subtask_provenance import record

                    record({"id": caller.subtask_id, "attempt": caller.subtask_attempt}, "worker:plugin")
                else:
                    storage.mark_turn_tainted(turn.get("_trust_turn_id") or mid, f"plugin:{name}")
            accepted = False
            try:
                if main and caller.user_message_id and owns_tasks(package) and not turn.get("_background_app_mcp"):
                    from backend.runtime import session_input

                    subjects = [v for k, v in args.items() if k.endswith("_id") and k != "request_id"]
                    with session_input.incoming(package, args, subjects, message_id=caller.user_message_id,
                                                direct=direct):
                        result = service.invoke_sync(name, args, binding)
                else:
                    result = service.invoke_sync(name, args, binding)
                accepted = bool(result.get("ok"))
                if plan and accepted:
                    result["plan_id"] = plan["id"]
            except plugins.PluginError as exc:
                return False, {"ok": False, "error": str(exc)}, "插件调用失败", None
            finally:
                if plan and not accepted:
                    continuations.cancel(plan["id"])
            if isinstance(result, dict) and "_ui_view" in result:
                raw_ui_view = result.pop("_ui_view", None)
                card = service.resolve_tool_ui_view_sync(binding[0], raw_ui_view)
                if card is not None:
                    fallback = card.get("fallback_markdown")
                    if fallback and "ui_view_summary" not in result:
                        result["ui_view_summary"] = fallback
                    if eff_ctx.message_id:
                        cards = storage.append_message_ui_card(
                            eff_ctx.message_id, card, max_cards=2
                        )
                        if isinstance(turn, dict):
                            turn["_ui_cards"] = cards
                        if eff_ctx.emit_event is not None:
                            try:
                                eff_ctx.emit_event({"ui_card": card})
                            except Exception:
                                pass
                    elif isinstance(turn, dict):
                        existing = turn.setdefault("_ui_cards", [])
                        if isinstance(existing, list) and len(existing) < 2:
                            existing.append(card)
            ok = bool(result.get("ok"))
            if external and model_facing:
                from backend.runtime.tool_output import mark_untrusted_external

                output_policy = result.pop("_output_policy", None)
                result = {"ok": ok, **mark_untrusted_external(result, source=name)}
                if output_policy:
                    result["_output_policy"] = output_policy
            return ok, result, "插件调用完成" if ok else "插件调用失败", None
        choice = (turn.get("_preference_choice") or {}).get("choice")
        if choice and name == "present_options":
            raise ValueError("用户已选择，按已确认的决定继续")
        if (
            choice in ("once", "keep")
            and name in PREFERENCE_TOOLS
            and (name == "update_profile" or args.get("action") != "list")
        ):
            raise ValueError("此次选择保留长期偏好，禁止写入")
        if name == "attach_reply_image":
            path, media_id = args.get("path"), args.get("media_id")
            caption = args.get("caption", "")
            if (
                not eff_ctx.message_id or eff_ctx.scope_type != "main_chat" or turn.get("_background_app_mcp")
                or bool(path) == bool(media_id) or not isinstance(caption, str)
            ):
                return False, {"ok": False, "error": "请在当前回复中提供一个图片路径或续跑图片引用"}, "附图未成功", None
            try:
                with ExitStack() as staged:
                    image = None
                    if path:
                        local_workdir = Path(eff_ctx.workdir or config.SUBTASK_WORKDIR).expanduser().absolute()
                        workdir = config.router_workspace() if turn.get("_app_mcp") else local_workdir
                        roots = media.source_roots(workdir, local_workdir)
                        try:
                            image = staged.enter_context(media.stage_image(
                                path, allowed_roots=roots, workdir=workdir, caption=caption,
                            ))
                        except media.MediaError as exc:
                            if (
                                not turn.get("_app_mcp") or not isinstance(exc.__cause__, FileNotFoundError)
                                or Path(path).is_absolute() or path.startswith("~")
                            ):
                                raise
                            image = staged.enter_context(media.stage_image(
                                path, allowed_roots=roots, workdir=local_workdir, caption=caption,
                            ))
                    db = staged.enter_context(database())
                    db.execute("BEGIN IMMEDIATE")
                    mid = storage.reply_anchor(db, eff_ctx.message_id)
                    active = db.execute("SELECT steer_status FROM messages WHERE id=?", (mid,)).fetchone()
                    plan = continuations.running_turn(db, mid)
                    cancelled = eff_ctx.cancel_token is not None and eff_ctx.cancel_token.is_cancelled
                    wrong_turn = base_ctx.message_id is not None and storage.reply_anchor(db, base_ctx.message_id) != mid
                    if active is None or cancelled or wrong_turn or (active["steer_status"] != "running" and not plan):
                        raise media.MediaError("当前回复已结束或不存在")
                    if media_id:
                        item = media.attach_pending(db, media_id, mid, continuations.media_task_ids(db, plan))
                    else:
                        item = media.commit_image(db, image, message_id=mid)
            except (media.MediaError, OSError, RuntimeError, UnicodeError) as exc:
                error = str(exc) if isinstance(exc, media.MediaError) else "图片路径或存储不可用"
                return False, {"ok": False, "error": error}, "附图未成功", None
            if emit_reply_media and eff_ctx.emit_event is not None:
                eff_ctx.emit_event({"reply_media": item})
            return True, {"ok": True, "media": item}, "已附加图片", None
        if name == "check_cli":
            if (args.get("program"), args.get("probe")) not in turn.get("_checks", ()):
                raise ValueError("当前对话没有可用的受信检查项")
            result = checks.check_cli(args["program"], args["probe"])
            summary = f"{args['program']} · {args['probe']} · {result['state']}（{result['exit']}）"
            return result["ok"], result, summary, None
        if name == "read_skill":
            item = skills.read_skill(args["slug"])
            return True, {"ok": True, **item}, f"已读取「{item['title']}」", None
        if name == "assign_space":
            mid = turn.get("id")
            if not mid:
                raise ValueError("缺少当前消息编号")
            raw_domain = args.get("domain")
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                if not row:
                    raise ValueError("消息不存在")
                if row["domain_locked"]:
                    return (
                        True,
                        {"ok": True, "locked": True, "domain": row["domain"]},
                        "已保留用户手动指定的空间",
                        None,
                    )
                if semantic_router.is_empty_domain(raw_domain):
                    if not row["archived"]:
                        db.execute(
                            "UPDATE messages SET domain=NULL, archived=0 WHERE id=? AND coalesce(domain_locked,0)=0",
                            (mid,),
                        )
                        db.notify("message", mid)
                    turn["_space_decided"] = True
                    return True, {"ok": True, "domain": None}, "已保持仅聊天", None
                slug = storage.redirect(db, str(raw_domain).strip())
                names = storage.labels(db, True)
                if slug not in names:
                    raise ValueError("目标空间不存在或已归档")
                semantic_router.apply_domain_update(
                    db,
                    mid,
                    slug,
                    sync_record=True,
                    notify=True,
                    include_unarchived=True,
                )
                turn["domain"] = slug
                turn["archived"] = 1
                turn["_space_decided"] = True
            return (
                True,
                {"ok": True, "domain": slug, "label": names[slug]},
                f"已归入「{names[slug]}」空间",
                None,
            )
        if name in ("manage_space", "read_wiki", "save_to_wiki", "manage_echo"):
            result = knowledge_tool(name, args, turn)
            if name == "manage_echo":
                action = str(args.get("action") or "create")
                echo_summary = {
                    "list": "已查看决策复盘",
                    "resolve": "已完成决策复盘",
                }.get(action, "已预约复盘")
            else:
                echo_summary = {
                    "manage_space": "已更新空间",
                    "read_wiki": "已查阅 Wiki",
                    "save_to_wiki": "已写入 Wiki",
                }[name]
            payload = {"ok": True, "result": result}
            if name == "save_to_wiki" or (name == "read_wiki" and args.get("page_id") and result.get("found") is not False):
                payload["wiki_page"] = {"id": result["id"], "title": result["title"]}
                if result.get("historical"):
                    payload["wiki_page"].update(space_slug=result["space_slug"], as_of=result["resolved_sha"])
            return True, payload, echo_summary, None
        if name in TASK_INTERVENTIONS:
            with database() as db:
                target = db.execute(
                    "SELECT owner FROM subtasks WHERE id=?", (int(args["subtask_id"]),)
                ).fetchone()
            if not target or (target["owner"] != "main" and not main):
                raise ValueError("该任务不在当前会话中")
            project_task = target["owner"] != "main"

        if name == "schedule_continuation":
            plan = continuations.schedule(turn["id"], continuations.Schedule.model_validate(args))
            if plan["status"] == "failed":
                return False, {"ok": False, "error": plan["error"], "plan": plan}, plan["error"], None
            return True, {"ok": True, "plan": plan}, f"自动续跑计划 #{plan['id']}（{plan['status']}）", None

        if name == "cancel_continuation":
            plan = continuations.cancel(int(args["plan_id"]))
            return True, {"ok": True, "plan": plan}, f"已取消自动续跑 #{plan['id']}", None

        if name == "list_continuations":
            plans = continuations.listing()
            return True, {"ok": True, "plans": plans}, f"已查看 {len(plans)} 项自动续跑", None

        if name == "dispatch_subtask":
            call_id = turn.get("_tool_call_id")
            root_id = turn.get("_trust_turn_id") or turn["id"]
            dispatch_key = f"main:{root_id}:{call_id}" if call_id else None
            task = subtasks.main_dispatch(dispatch_key)
            if task is None:
                prompt = str(args.get("prompt") or "").strip()
                title = args.get("title")
                provider = str(args.get("target_provider") or "auto").strip().lower()
                model = args.get("target_model")
                if not prompt:
                    raise ValueError("任务内容不能为空")
                if provider not in (runtime_registry.known_provider_ids() - {"local"}):
                    raise ValueError("未知执行器")
                # An explicit Hub selection already reflects the current turn and memory.
                # Only auto should fall back to legacy routing rules.
                if provider != "auto" and subtasks.is_runner_quota_exhausted(provider):
                    raise HTTPException(
                        429, "指定执行器额度不足，未改派。请确认是否更换执行器。"
                    )
                workdir = args.get("workdir")
                raw_deps = args.get("depends_on")
                depends_on = (
                    [int(d) for d in raw_deps]
                    if isinstance(raw_deps, list) and raw_deps
                    else None
                )
                on_dep_fail = str(args.get("on_dep_fail") or "fail").strip().lower()
                raw_mode = str(args.get("task_mode") or "execute").strip().lower()
                if raw_mode not in {"execute", "design", "review", "research"}:
                    raise ValueError("task_mode 仅支持 execute / design / review / research")
                task = subtasks.enqueue_for_message(
                    _dispatch_key=dispatch_key,
                    message_id=turn["id"],
                    domain=turn.get("domain"),
                    prompt=prompt,
                    title=str(title).strip() if title else None,
                    target_provider=provider,
                    target_model=str(model).strip() if model else None,
                    workdir=workdir,
                    base_ref=args.get("base_ref"),
                    delivery_mode="callback",
                    task_kind=args.get("task_kind"),
                    task_mode=raw_mode,
                    target_effort=str(args.get("target_effort") or "").strip(),
                    fresh_session=args.get("fresh_session") is True,
                    depends_on=depends_on,
                    on_dep_fail=on_dep_fail,
                    dependency_mode=args.get("dependency_mode"),
                )
            payload = {
                "ok": True,
                "subtask_id": task["id"],
                "title": task["title"],
                "status": task["status"],
                "target_provider": task["target_provider"],
                "target_model": task["target_model"],
                "target_effort": task.get("target_effort", ""),
                "task_mode": task.get("task_mode", "execute"),
                "task_kind": task.get("task_kind", ""),
                "dependency_mode": task["dependency_mode"],
                "message": "子任务已加入后台队列，执行完成后结果会自动回传到主会话。",
            }
            summary = f"已派发后台任务：{task['title']}"
            return True, payload, summary, task

        if name == "list_subtasks":
            status = args.get("status")
            limit = max(1, min(20, int(args.get("limit") or 8)))
            with database() as db:
                rows = db.execute(
                    """SELECT id, owner, title, target_provider, target_model, target_effort, status,
                              created_at, started_at, finished_at, progress, error,
                              report_path, workdir, task_mode, runner_meta,
                              result, coalesce(result,'') AS result_preview
                       FROM subtasks
                       WHERE (? OR owner='main') AND (? IS NULL OR status=?)
                       ORDER BY id DESC LIMIT ?""",
                    (main, status, status, limit),
                ).fetchall()
            items = [dict(r) for r in rows]
            if any(taint_policy.subtask_is_externally_tainted(item) for item in items):
                storage.mark_turn_tainted(turn.get("_trust_turn_id") or mid, taint_policy.SUBTASK_RESULT)
            for item in items:
                item["delivery_status"] = subtasks.delivery_status(item)
                item["blocker_kind"] = subtasks.blocker_kind(item)
                item.pop("result", None)
                item.pop("report_path", None)
                workdir = item.pop("workdir", None)
                item["task_mode"] = item.get("task_mode") or "execute"
                item["sandbox"] = subtasks.safe_detail(
                    subtasks._json_object(item.pop("runner_meta", None)).get("sandbox"), workdir
                )
                item["waiting_auth"] = item["delivery_status"] == "waiting_auth"
                for key in ("title", "result_preview", "error", "progress"):
                    item[key] = subtasks.safe_detail(item[key], workdir)
            return (
                True,
                {"ok": True, "count": len(items), "subtasks": items},
                f"查到 {len(items)} 项后台任务",
                None,
            )

        if name == "get_subtask_result":
            tid = int(args["subtask_id"])
            if "_known_tasks" in turn and tid not in turn["_known_tasks"]:
                raise ValueError(
                    "仅使用后台列表中的真实编号。核验当前状态请直接用 check_cli。"
                )
            include_steps = bool(args.get("include_steps", False))
            tail_live_chars = max(0, min(8000, int(args.get("tail_live_chars", 1000))))
            row = subtasks.detail(tid)
            if row.get("owner", "main") != "main" and not main:
                raise ValueError("该任务不在当前会话中")
            exec_data = subtasks.execution(tid)
            with database() as db:
                # The task can start a new attempt between detail and execution reads.
                is_external = taint_policy.subtask_result_is_external(db, args, missing_is_external=True)
            if taint_policy.subtask_is_externally_tainted(row) or is_external:
                storage.mark_turn_tainted(turn.get("_trust_turn_id") or mid, taint_policy.SUBTASK_RESULT)
            raw_steps = [
                {
                    "kind": s.get("kind"),
                    "status": s.get("step_status"),
                    "title": s.get("title") or s.get("detail") or "",
                    "summary": s.get("summary") or "",
                    "output_preview": (s.get("output_preview") or "")[:400],
                    "duration_ms": s.get("duration_ms"),
                }
                for s in (exec_data.get("steps") or [])
                if include_steps and s.get("event_type") != "lifecycle"
            ]
            live_buf = exec_data.get("live_output") or ""
            if row["status"] == "running" and tail_live_chars > 0 and live_buf:
                live_buf = live_buf[-tail_live_chars:]
            else:
                live_buf = ""
            stats = exec_data.get("stats") or {}
            files_touched = list(stats.get("files_touched") or [])
            closeout_data = exec_data.get("closeout")
            report_path = row.get("report_path")
            if report_path and not include_steps and isinstance(closeout_data, dict):
                # The source report remains authoritative for long diagnostic fields.
                limits = {
                    "status": 32, "blocker_kind": 24, "answer": 350, "did": 120, "artifacts": 160,
                    "verified": 120, "pitfalls": 80, "risk": 120, "next": 120,
                }
                closeout_data = {
                    key: ("、".join(map(str, value)) if isinstance(value, list) else str(value))[:limits[key]]
                    for key, value in closeout_data.items() if key in limits and value
                }
            result_text = subtasks.safe_detail(row.get("result"), row.get("workdir"))
            if report_path and not include_steps and len(result_text or "") > 240:
                # The report pointer already gives the caller the complete result.
                result_text = "完整结果已保存到报告。"
            if include_steps and isinstance(closeout_data, dict):
                raw_arts = closeout_data.get("artifacts")
                art_items = (
                    [a.strip() for a in re.split(r"[,，、;；\n]+", raw_arts) if a.strip()]
                    if isinstance(raw_arts, str)
                    else (raw_arts if isinstance(raw_arts, list) else [])
                )
                for art in art_items:
                    if isinstance(art, str) and art and art not in files_touched:
                        files_touched.append(art)
            return (
                True,
                {
                    "ok": True,
                    "subtask": {
                        "id": row["id"],
                        "owner": row.get("owner", "main"),
                        "title": row["title"],
                        "status": row["status"],
                        "delivery_status": exec_data["delivery_status"],
                        "blocker_kind": exec_data["blocker_kind"],
                        "task_mode": row.get("task_mode") or "execute",
                        "sandbox": exec_data.get("sandbox"),
                        "target_provider": row["target_provider"],
                        "target_model": row["target_model"],
                        "target_effort": row["target_effort"],
                        "progress": row.get("progress"),
                        "result": result_text,
                        "report_path": row.get("report_path"),
                        "report_chars": row.get("report_chars"),
                        "files_touched": files_touched[:20] if include_steps else [],
                        "steps": raw_steps[-12:] if include_steps else [],
                        "live_buffer": subtasks.safe_detail(live_buf, row.get("workdir")) if live_buf else "",
                        "closeout": closeout_data,
                        "workspace": exec_data.get("workspace"),
                        "waiting_auth": exec_data["delivery_status"] == "waiting_auth",
                        "error": subtasks.safe_detail(row.get("error"), row.get("workdir")),
                        "created_at": row["created_at"],
                        "finished_at": row.get("finished_at"),
                        "tokens": row.get("tokens", 0),
                    },
                },
                f"已查看「{row['title']}」的进展",
                None,
            )

        if name == "cancel_subtask":
            tid = int(args["subtask_id"])
            row = subtasks.cancel(tid)
            return (
                True,
                {"ok": True, "subtask_id": tid, "status": row["status"]},
                f"已停止「{row['title']}」",
                row,
            )

        if name == "retry_subtask":
            tid = int(args["subtask_id"])
            retry = subtasks.RetryBody.model_validate({
                "fresh": args.get("fresh"), "target_model": args.get("target_model"),
            })
            if project_task:
                row = subtasks.retry(tid, body=retry)
            else:
                row = subtasks.retry_for_turn(
                    tid, turn["id"], fresh=bool(retry.fresh), target_model=retry.target_model
                )
            return (
                True,
                {
                    "ok": True,
                    "subtask_id": tid,
                    "status": row["status"],
                    "attempt": row["attempt"],
                    "task_mode": row.get("task_mode", "execute"),
                },
                f"已重新开始「{row['title']}」",
                row,
            )

        if name == "send_subtask_message":
            tid = int(args["subtask_id"])
            if "_known_tasks" in turn and tid not in turn["_known_tasks"]:
                raise ValueError(
                    "仅使用后台列表中的真实编号，请先调用 list_subtasks 核实后再追加。"
                )
            content = str(args.get("message") or "").strip()
            mode = str(args.get("mode") or "queue").strip().lower()
            if mode not in ("queue", "steer"):
                mode = "queue"
            res = subtasks.send_message(
                tid,
                content,
                mode=mode,
                # The personal assistant may steer a project, not claim its reply.
                source="auto" if project_task else "main_chat",
                anchor_message_id=None if project_task else turn.get("id"),
            )
            row = res["subtask"]
            action_text = {
                "steered": "已立即纠偏",
                "queued_live": "已顺延追加到运行中任务",
                "queued_pending": "已追加到排队中任务",
                "resumed": "已唤醒续跑",
            }.get(res["action"], "已发送消息")
            return (
                True,
                {
                    "ok": True,
                    "subtask_id": tid,
                    "action": res["action"],
                    "status": row["status"],
                    "mode": mode,
                    "message_id": res["message"]["id"],
                },
                f"{action_text}「{row['title']}」",
                row,
            )

        if name == "search_memory":
            query = str(args.get("query") or "").strip()
            domain = args.get("domain")
            limit = max(1, min(15, int(args.get("limit") or 8)))
            with database() as db:
                if query:
                    rows = search_memory(db, query, domain, limit)
                else:
                    sql = """SELECT id, domain, content, reply, created_at, archived
                             FROM messages WHERE archived=1"""
                    params: list = []
                    if domain:
                        sql += " AND domain=?"
                        params.append(domain)
                    sql += " ORDER BY id DESC LIMIT ?"
                    params.append(limit)
                    rows = [dict(r) for r in db.execute(sql, params).fetchall()]
            safe_rows = []
            for r in rows:
                c = r.get("content") or ""
                rep = r.get("reply") or ""
                if SECRET.search(c) or SECRET.search(rep):
                    continue
                safe_rows.append(
                    {
                        "id": r.get("id"),
                        "domain": r.get("domain"),
                        "created_at": r.get("created_at"),
                        "content": c,
                        "reply": rep,
                    }
                )
            return (
                True,
                {"ok": True, "count": len(safe_rows), "items": safe_rows},
                f"查阅到 {len(safe_rows)} 条历史记录",
                None,
            )

        if name == "list_todos":
            status = str(args.get("status") or "todo")
            with database() as db:
                if status != "todo":
                    todos.purge_completed(db, date.today())
                if status == "all":
                    rows = db.execute(
                        """SELECT m.id, m.content, m.created_at, m.quoted_text,
                                  t.status, t.due_at, t.completed_at, t.summary,
                                  st.title AS topic_title
                           FROM tasks t
                           JOIN messages m ON m.id=t.source_msg_id
                           LEFT JOIN space_topics st ON st.id=m.topic_id
                           ORDER BY m.id DESC LIMIT 20"""
                    ).fetchall()
                else:
                    rows = db.execute(
                        """SELECT m.id, m.content, m.created_at, m.quoted_text,
                                  t.status, t.due_at, t.completed_at, t.summary,
                                  st.title AS topic_title
                           FROM tasks t
                           JOIN messages m ON m.id=t.source_msg_id
                           LEFT JOIN space_topics st ON st.id=m.topic_id
                           WHERE t.status=? ORDER BY m.id DESC LIMIT 20""",
                        (status,),
                    ).fetchall()
            items = []
            for r in rows:
                item = dict(r)
                hint = item.pop("topic_title", None) or item.pop("quoted_text", None)
                item["summary"] = todos.summarize_todo(
                    item["content"], item.get("summary"), context_hint=hint
                )
                items.append(item)
            return (
                True,
                {"ok": True, "count": len(items), "todos": items},
                f"查到 {len(items)} 条待办",
                None,
            )

        if name == "toggle_todo":
            mid = int(args["message_id"])
            done = bool(args["done"])
            new_status = "done" if done else "todo"
            with database() as db:
                if not todos.set_status(db, mid, new_status).rowcount:
                    return (
                        False,
                        {"ok": False, "error": "待办不存在"},
                        "待办不存在",
                        None,
                    )
                propose_memory(db, "daily")
                db.notify("message", mid)
                db.notify("briefing")
            return (
                True,
                {"ok": True, "message_id": mid, "status": new_status},
                f"待办已标记为{'完成' if done else '未完成'}",
                None,
            )

        if name == "manage_schedule":
            action = str(args.get("action") or "")
            if action == "list":
                jobs = [dict(r) for r in routines.schedules()]
                return (
                    True,
                    {"ok": True, "schedules": jobs},
                    f"共有 {len(jobs)} 项定时安排",
                    None,
                )
            if action == "create":
                body = routines.Schedule(kind=args["kind"], at=args.get("at"), weekday=args.get("weekday"),
                                         watch=args.get("watch"))
                job = dict(routines.create(body))
                return (
                    True,
                    {"ok": True, "schedule": job},
                    f"已添加定时安排（{job['at']}）",
                    None,
                )
            if action == "toggle":
                sid = int(args["schedule_id"])
                job = dict(
                    routines.update_schedule(sid, routines.SchedulePatch(enabled=args["enabled"]))
                )
                return (
                    True,
                    {"ok": True, "schedule": job},
                    f"已{'开启' if job['enabled'] else '暂停'}定时安排",
                    None,
                )
            if action == "run":
                sid = int(args["schedule_id"])
                from backend.agent.cli_chat import run_sync

                job = dict(run_sync(routines.run_schedule(sid)))
                return (
                    True,
                    {
                        "ok": True,
                        "schedule_id": sid,
                        "last_run": job["last_run"],
                        "result_preview": (job.get("result") or "")[:1200],
                    },
                    "已执行定时任务",
                    None,
                )
            if action == "delete":
                sid = int(args["schedule_id"])
                routines.delete_schedule(sid)
                return (
                    True,
                    {"ok": True, "deleted": sid},
                    "已删除定时安排",
                    None,
                )
            return (
                False,
                {"ok": False, "error": f"不支持的定时任务操作：{action}"},
                "操作无效",
                None,
            )

        if name in ("manage_todo", "log_record"):
            result = write_record(name, args, turn)
            return True, {"ok": True, **result}, tool_label + "成功", None

        def preference_guard(db):
            return memory_trust.guard(db, name, args, turn)

        if name == "manage_routing_rule":
            return (
                True,
                {"ok": True, "rules": preferences.manage(args, source=turn.get("id"), guard=preference_guard)},
                tool_label + "成功",
                None,
            )
        if name in ("manage_profile", "manage_behavior", "update_profile"):
            # Older clients used an explicit scope or the append-only alias.
            scope = (
                args.get("scope", "profile") if name == "manage_profile" else "behavior"
            )
            if name == "manage_behavior" and args.get("scope", scope) != scope:
                raise ValueError("交互规则不能修改画像")
            if scope == "behavior":
                tool_label = TOOL_LABELS["manage_behavior"]
            writing = name == "update_profile" or args.get("action") != "list"
            with (storage.preference_transaction() if writing else nullcontext()) as db:
                source = preference_guard(db) if writing else None
                if name == "update_profile":
                    note = checked_text(args["note"])
                    edit_profile({"scope": "profile", "action": "add", "content": note}, source=source, db=db)
                    return True, {"ok": True, "added": note}, "已更新个人画像", None
                result = edit_profile({**args, "scope": scope}, source=source, db=db)
            summary = tool_label + (
                "：条目已存在，无需修改" if result.get("changed") is False else "成功"
            )
            return True, {"ok": True, **result}, summary, None

        if name == "present_options":
            decision, lead = decisions.normalize_decision(args)
            body = str(args.get("body") or "").strip()
            return (
                True,
                {
                    "ok": True,
                    "decision": decision,
                    "lead": lead,
                    "body": body or lead,
                },
                "已生成确认选项",
                None,
            )

        return (
            False,
            {"ok": False, "error": f"不支持该操作：{name}"},
            "暂不支持该操作",
            None,
        )
    except memory_trust.Blocked as exc:
        return False, {"ok": False, "error": str(exc), "blocked_by": exc.reason,
                       "confirmation_tool": "present_options",
                       **({"preference_write": exc.proposal} if exc.proposal else {})}, str(exc), None
    except HTTPException as exc:
        return (
            False,
            {"ok": False, "error": exc.detail},
            f"{tool_label}未成功：{exc.detail}",
            None,
        )
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        OverflowError,
        sqlite3.Error,
    ) as exc:
        logger.warning("工具 %s 执行失败 (%s: %s)", name, type(exc).__name__, exc)
        return (
            False,
            {"ok": False, "error": f"执行失败：{exc}"},
            (
                f"{tool_label}未成功：{exc}"
                if name in PREFERENCE_TOOLS and isinstance(exc, ValueError)
                else f"{tool_label}未成功"
            ),
            None,
        )
