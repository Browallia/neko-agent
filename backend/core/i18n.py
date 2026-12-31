"""Language preferences and short, host-generated messages. Never translate user data."""

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, get_args

Language = Literal["auto", "zh-CN", "en"]
ResolvedLanguage = Literal["zh-CN", "en"]
DEFAULT_LANGUAGE: ResolvedLanguage = "zh-CN"
DEFAULT_SETTINGS = dict.fromkeys(("ui_locale", "reply_language"), DEFAULT_LANGUAGE)
LANGUAGES = get_args(Language)
_request_language = ContextVar("request_language", default=DEFAULT_LANGUAGE)


def resolve_ui_locale(setting: str, accept_language: str = "") -> ResolvedLanguage:
    if setting == "en":
        return "en"
    if setting != "auto":
        return DEFAULT_LANGUAGE

    best_weight = 0.0
    locale = DEFAULT_LANGUAGE
    for entry in accept_language.split(","):
        tag, sep, parameters = entry.partition(";")
        primary = tag.strip().lower().replace("_", "-").split("-", 1)[0]
        if primary not in ("zh", "en"):
            continue
        name, _, value = parameters.partition("=")
        if sep and name.strip().lower() != "q":
            continue
        try:
            weight = float(value) if sep else 1.0
        except ValueError:
            continue
        if best_weight < weight <= 1:
            locale = "zh-CN" if primary == "zh" else "en"
            best_weight = weight
    return locale


def resolve_reply_language(
    settings: Mapping[str, str], accept_language: str = ""
) -> ResolvedLanguage:
    """Concrete language for fixed replies, or the fallback for ambiguous auto turns."""
    reply = settings.get("reply_language")
    if reply == "auto":
        return resolve_ui_locale(
            settings.get("ui_locale", DEFAULT_LANGUAGE), accept_language
        )
    return "en" if reply == "en" else DEFAULT_LANGUAGE


def output_language(db, accept_language: str = "") -> ResolvedLanguage:
    """Jobs omit the header so that evidence and the triggering client never pick the language."""
    return resolve_reply_language(
        dict(
            db.execute(
                "SELECT key,value FROM settings WHERE key IN ('ui_locale','reply_language')"
            )
        ),
        accept_language,
    )


def language_name(language: str) -> str:
    return "English" if language == "en" else "Simplified Chinese"


def output_instruction(language: str) -> str:
    return (
        f"Write user-facing text in {language_name(language)}. Preserve JSON keys, enum values, "
        "identifiers and verbatim quotes regardless of source language."
    )


def reply_instruction(
    settings: Mapping[str, str], accept_language: str = "", *, user_turn=True
) -> str:
    name = language_name(resolve_reply_language(settings, accept_language))
    if user_turn and settings.get("reply_language") == "auto":
        rule = (
            "Reply in the language of the latest user-authored message, ignoring quotes, "
            f"tools and injected context. If unclear, use {name}."
        )
    else:
        rule = f"Reply in natural {name}."
    return f"Reply language: {rule} Honor explicit requests for another language."


MESSAGES = {
    "update.windows_manual": (
        "Windows 需手动升级。先停止 Neko，在安装根目录用 PowerShell 逐条运行以下命令，成功后重新启动：\n{commands}",
        "Windows requires a manual update. Stop Neko, run these PowerShell commands from the installation "
        "root one at a time, and restart after they succeed:\n{commands}",
    ),
    "subtask.windows_no_sandbox": (
        "Windows 暂不支持隔离执行本机命令。请使用工作区文件工具。",
        "Sandboxed commands are unavailable on Windows. Use the workspace file tools instead.",
    ),
    "subtask.command_permission": (
        "需要在沙箱外执行本机命令，可能访问其他文件和账号。请确认本次操作。",
        "This command would run outside the sandbox and may access other files and accounts. Confirm this operation.",
    ),
    "todo.added": ("已加入待办。", "Added to your to-do list."),
    "note.saved": ("已写入记录。", "Note saved."),
    "write.unconfirmed": (
        "未能确认写入成功。",
        "I couldn't verify that this was saved.",
    ),
    "write.no_tool": (
        "\n\n> ⚠️ **系统核验提示**：本轮未检测到成功的写入工具调用，上述保存或更新操作尚未实际生效。",
        "\n\n> **Verification:** No write tool succeeded. The change has not been saved.",
    ),
    "write.partial": (
        "\n\n> ⚠️ **系统核验提示**：部分写入操作未能确认成功，请核实状态。",
        "\n\n> **Verification:** Some changes could not be verified.",
    ),
    "write.preference_saved": ("已保存为长期偏好。", "Saved as a long-term preference."),
    "write.preference_unchanged": ("这条长期偏好已是最新内容，不用再改。", "This preference is already up to date."),
    "write.preference_skipped": ("已保留原来的长期偏好。", "Your long-term preferences were left unchanged."),
    "write.preference_failed": ("偏好写入未成功", "Could not save the preference"),
    "write.failures": (
        "\n偏好操作中出现失败：{details}",
        "\nPreference errors: {details}",
    ),
    "write.memory_warning": (
        "\n\n> 系统核验：未能确认本次明确要求的长期记忆已保存。",
        "\n\n> **Verification:** I couldn't verify that your request was saved to long-term memory.",
    ),
    "write.preference_unverified": (
        "\n未能确认长期偏好更新成功。",
        "\nI couldn't verify the preference update.",
    ),
    "session.no_request": ("本轮没有关联的用户请求。", "No user request is linked to this turn."),
    "session.directory": ("请使用本机现有目录的完整路径。", "Use the full path to an existing local directory."),
    "chat.report_preview_more": ("其余内容见完整报告。", "See the full report for more."),
    "chat.results": ("操作结果：{details}", "Results: {details}"),
    "chat.choice": (
        "已收到你的选择，未重复发卡。",
        "Got your choice. I skipped the duplicate card.",
    ),
    "chat.card_missing": (
        "\n\n> 系统核验：本轮未能交付选项卡；如正文列有选项，可直接回复你的选择。",
        "\n\n> The options card couldn't be displayed. If the choices are listed above, reply with your pick.",
    ),
    "chat.approval": ("等待安全确认：{action}", "Waiting for approval: {action}"),
    "chat.approved": ("已确认，继续执行…", "Approved. Continuing…"),
    "chat.resolved": ("审批已结束，继续处理…", "Approval closed. Continuing…"),
    "chat.error": (
        "主 Agent 执行异常，请检查服务日志。",
        "The chat failed. Check the service logs for details.",
    ),
    "chat.expired": (
        "安全审批已过期，相关操作未执行。可点击重试并重新审批。",
        "Approval expired, so the action did not run. Retry to review it again.",
    ),
    "chat.approval_timeout": (
        "等待安全审批期间执行超时，审批已取消。可点击重试。",
        "The request timed out while waiting for approval. Approval was cancelled. Please retry.",
    ),
    "chat.idle": (
        "模型长时间无响应，已因静默超时结束本轮。可点击重试。",
        "The model stopped responding. Please retry.",
    ),
    "chat.timeout": (
        "模型调用超时，本轮已结束。可点击重试。",
        "The model request timed out. Please retry.",
    ),
    "chat.provider_error": (
        "{provider} 调用失败，请检查登录、模型权限或网络。",
        "The request to {provider} failed. Check your sign-in, model access or network connection.",
    ),
    "chat.invalid_request": (
        "{provider} 拒绝了本轮请求：输入内容或请求参数未通过校验。",
        "{provider} rejected this request because its input or parameters did not pass validation.",
    ),
    "chat.invalid_history": (
        "{provider} 拒绝了本轮请求：原生会话中的文本格式无效。请尝试新开会话或切换模型。",
        "{provider} rejected this request because the native conversation contains invalid text. Try starting a fresh session or switching models.",
    ),
    "chat.call_failed": (
        "主 Agent 调用失败（{outcome}）。",
        "The chat request failed ({outcome}).",
    ),
    "chat.analysis_offline": (
        "本次分析未完成。请切换到可用的主聊模型后重新发起。",
        "Analysis incomplete. Select an available chat model and retry.",
    ),
    "chat.analysis_key": (
        "本次分析未完成。请配置 DeepSeek API 密钥后重新发起。",
        "Analysis incomplete. Configure the DeepSeek API key and retry.",
    ),
    "chat.review_failed": (
        "本次评审未完成。请在来源插件中重新发起评审。",
        "Review incomplete. Please retry from the source plugin.",
    ),
    "chat.event_limit": (
        "本批动态的派工额度已用完。", "The dispatch limit for this batch has been reached.",
    ),
    "chat.event_read_only": (
        "动态分析仅允许查询和明确指定的只读派工。", "Event analysis permits queries and explicit read-only dispatch only.",
    ),
    "chat.analysis_incomplete": (
        "后台用量已达到上限，本次处理未完成。可在来源插件中查看动态。",
        "Background usage limit reached. Processing is incomplete. Check the source plugin for updates.",
    ),
    "chat.unavailable": (
        "当前主聊执行器已停用或不可用。",
        "The selected chat provider is disabled or unavailable.",
    ),
    "chat.no_vision": (
        "图片已保存。当前执行器无法读取图片，请切换到支持图片的模型。",
        "Image saved. Switch to a model that can read images to use it in chat.",
    ),
    "chat.unconfirmed_turn": (
        "连接中断，无法确认请求是否已执行。为避免重复操作，未自动重试，请先核实结果。",
        "The connection was lost. Your request may have run, so it wasn’t retried. Check the result before trying again.",
    ),
    "copilot.install": (
        "请先安装或更新 GitHub Copilot。",
        "Install or update GitHub Copilot to continue.",
    ),
    "copilot.wrapper": (
        "无法安全启动此 Windows 脚本。请安装官方 @github/copilot，或将 [runtimes.copilot] 的 bin 设为原生 copilot.exe 路径。",
        "This Windows launcher can’t run safely. Install the official @github/copilot package or set bin in [runtimes.copilot] to the native copilot.exe.",
    ),
    "copilot.context_tier": (
        "GitHub Copilot 未接受长上下文设置。请更新 Copilot 或切换回默认上下文后重试。",
        "GitHub Copilot didn’t accept the longer context. Update Copilot or switch to the default context and try again.",
    ),
    "copilot.sign_in": (
        "请在 Neko 中重新登录 GitHub Copilot。",
        "Sign in to GitHub Copilot again in Neko.",
    ),
    "copilot.isolation": (
        "无法安全启动 GitHub Copilot。请为 Neko 使用独立的配置目录，不要添加外部工具。",
        "GitHub Copilot can’t start safely. Use a separate settings folder for Neko with no external tools.",
    ),
    "copilot.resume": (
        "GitHub Copilot 无法恢复这段对话，请开始新对话。",
        "GitHub Copilot couldn’t resume this conversation. Start a new one.",
    ),
    "copilot.incomplete": (
        "GitHub Copilot 未能完成本次回复。",
        "GitHub Copilot couldn’t finish this reply.",
    ),
    "copilot.truncated": (
        "回复已达到长度上限，尚未完成。请检查已有内容，再决定是否继续。",
        "The reply reached its length limit and is incomplete. Review it before continuing.",
    ),
    "chat.no_model": (
        "当前没有可执行续跑的主聊模型。",
        "No chat model is available to continue this task.",
    ),
    "chat.decision": ("已记录你的决定。", "Decision recorded."),
    "check.login": ("已确认登录", "Login confirmed"),
    "check.unverified": ("尚未核实登录状态。", "Login status not verified."),
    "check.no_result": ("尚未取得核验结果。", "No verification result yet."),
    "check.waiting": ("等待授权或登录", "Waiting for authorization or login"),
    "check.failed": ("无法确认", "Unconfirmed"),
    "chat.approval_cancelled": (
        "执行超时，审批已取消",
        "Request timed out. Approval cancelled.",
    ),
    "chat.no_reply": ("主 Agent 未生成回复。", "The model returned no reply."),
    "chat.continuation_failed": (
        "自动续跑未完成。{error}",
        "Couldn't continue automatically. {error}",
    ),
    "chat.stopped": ("已停止回复。", "Reply stopped."),
    "chat.interrupted": (
        "服务重启，回复已中断。",
        "Reply interrupted by a service restart.",
    ),
    "chat.attachment": ("附件已保存。", "Attachment saved."),
    "chat.received": ("收到。", "Got it."),
    "chat.empty": ("还没有相关记录。", "No matching records yet."),
    "chat.greeting": (
        "你好！今天想记点什么，或者需要我派发后台子任务帮你调研吗？",
        "Hello! Want to save a note or start a background research task?",
    ),
    "callback.done": ("后台已完成", "Task completed"),
    "callback.partial": ("后台任务部分完成", "Task partially completed"),
    "callback.pending_wrapup": (
        "后台任务部分完成（待收尾）",
        "Task partially completed (pending wrap-up)",
    ),
    "callback.blocked": ("后台任务受阻", "Task blocked"),
    "callback.failed": ("后台任务未完成", "Task failed"),
    "callback.waiting_auth": ("等待授权", "Awaiting authorization"),
    "subtask.queued": (
        "已安排后台处理，完成后结果会自动发到这里。",
        "Queued for background processing. Results will appear here.",
    ),
    "subtask.retry": ("已重新开始这项后台任务。", "Background task restarted."),
    "subtask.requeued": (
        "服务重启，已自动重新排队处理。",
        "Task requeued after a service restart.",
    ),
    "record.expense": (
        "已记下这笔支出，共 {amount} 元。",
        "Recorded an expense of CNY {amount}.",
    ),
    "record.life": ("已收进生活记录。", "Saved to Life."),
    "record.stock": (
        "已存入股票笔记，方便之后复盘。",
        "Saved to Investing for review.",
    ),
    "record.work": ("已收进工作笔记。", "Saved to Work."),
    "record.space": ("已收进空间笔记。", "Saved to the space."),
    "record.todo": (
        "已加入日常待办。当前只记录，不会定时通知。",
        "Added to your daily to-dos. No reminder is scheduled.",
    ),
    "record.daily": ("已记在日常里。", "Saved to Daily."),
    "loose_end.resume": (
        "继续聊聊之前提到的这件事：{title}",
        "Let's revisit this: {title}",
    ),
    "schedule.missing": ("任务不存在", "Schedule not found"),
    "subtask.dependency_failure": (
        "前置子任务 #{id} 未成功（{state}）",
        "Prerequisite task #{id} did not succeed ({state})",
    ),
    "subtask.dependency_failure_reason": ("{detail}：{reason}", "{detail}: {reason}"),
    "subtask.dependency_not_found": (
        "找不到前置任务 #{id}。", "Prerequisite task #{id} was not found.",
    ),
    "subtask.dependency_rejected": (
        "前置任务 #{id} 未成功（{state}）。请先补齐前置交付；仅在接受前置失败的情况下显式使用 on_dep_fail=continue 重派。",
        "Prerequisite task #{id} did not succeed ({state}). Complete it first, or explicitly redispatch with "
        "on_dep_fail=continue if you accept the unsuccessful prerequisite.",
    ),
    "subtask.dependency_skip": (
        "{detail}，已跳过下游任务",
        "{detail}; the downstream task was skipped",
    ),
    "subtask.dependency_abort": (
        "{detail}，已中止下游任务",
        "{detail}; the downstream task was stopped",
    ),
    "subtask.dependency_partial_hint": (
        "。请补齐前置交付；仅在接受所有前置未成功的后果时，才显式使用 on_dep_fail=continue 重派。",
        ". Complete the prerequisite delivery. Only redispatch with on_dep_fail=continue "
        "if you accept the consequences of every unsuccessful prerequisite.",
    ),
    "subtask.dependency_paused": (
        "因前置任务「{title}」未成功，已暂停此步骤。",
        "Paused because prerequisite “{title}” did not succeed.",
    ),
    "subtask.dependency_missing": (
        "前置任务不可用，已暂停此步骤。",
        "A prerequisite is unavailable, so this step was paused.",
    ),
    "morning.title": ("今日早报", "Morning briefing"),
    "morning.digest": ("每日早报", "Daily briefing"),
    "morning.todos": ("待办", "To-dos"),
    "morning.no_todos": ("暂无待办", "No open to-dos"),
    "morning.notes": (
        "{turns} 轮对话，{notes} 条去重记录",
        "Turns: {turns} · Unique notes: {notes}",
    ),
    "morning.today": ("今日简报", "Today at a glance"),
    "morning.empty": ("今天暂无待跟进事项", "Nothing to follow up on today"),
    "morning.todo_count": ("{n} 项待办", "Open to-dos: {n}"),
    "morning.topics": ("{n} 个近期主题", "Recent topics: {n}"),
    "morning.echoes": ("{n} 条复盘到期", "Reviews due: {n}"),
    "weekly.title": ("每周报告", "Weekly report"),
    "weekly.empty": ("本周暂无新记录", "No new records this week"),
    "weekly.turns": ("{n} 轮对话", "Turns: {n}"),
    "weekly.done": ("完成 {n} 项待办", "To-dos completed: {n}"),
    "weekly.topics": ("{n} 个活跃主题", "Active topics: {n}"),
    "weekly.wiki": ("更新 {n} 篇 Wiki", "Wiki pages updated: {n}"),
    "dream.empty": ("记忆已整理 · 暂无近期主题", "Memory reviewed · No recent topics"),
    "dream.follow_up": ("{n} 项待办待跟进", "To-dos to follow up on: {n}"),
    "dream.filed": ("整理并归类了 {n} 条未归类对话", "Turns classified: {n}"),
    "dream.title": ("Dreaming 整理", "Dreaming review"),
    "dream.todos": ("待办与提醒", "To-dos and reminders"),
    "dream.archived": ("已归档", "Archived"),
    "dream.topics": ("核心主题进展", "Key topic updates"),
    "dream.insights": ("沉淀的决策与偏好", "Decisions and preferences"),
    "dream.pending": ("待确认提案", "Pending proposals"),
    "dream.history": ("提案记录", "Proposal history"),
    "dream.lint": ("待核对事项", "Items to verify"),
    "dream.accepted": ("已接受", "Accepted"),
    "dream.rejected": ("已忽略", "Dismissed"),
    "dream.unavailable": ("状态未知", "Status unknown"),
    "memory.conflict_behavior": ("请核对相冲突的回复偏好。", "Review conflicting reply preferences."),
    "memory.conflict_profile": ("点击查看并核对相冲突的个人记录", "Review conflicting personal notes"),
    "memory.conflict_pair": ("「{a}」与「{b}」存在冲突", '“{a}” and “{b}” conflict'),
    "memory.conflict_shared": ("「{a}」与另外 {n} 条规则存在冲突", '“{a}” conflicts with {n} other rules'),
    "memory.conflict_groups": ("涉及「{a}」「{b}」等 {n} 组规则", '{n} pairs, including “{a}” and “{b}”'),
    "memory.conflict_review": ("有几条偏好可能互相矛盾，请核对", "Check preferences that may contradict each other"),
    "memory.conflict_changed": ("偏好已有变更，请刷新后再核对。", "Preferences changed. Refresh before reviewing again."),
    "dream.conflicts": ("记忆冲突待核对：", "Memory conflicts to check: "),
    "dream.overview": ("整理概览", "Overview"),
    "dream.summary": (
        "近 48 小时进行中主题 {topics} 个，待办 {todos} 项",
        "Last 48 hours: {topics} active topics, {todos} open to-dos",
    ),
    "skill.missing": ("Skill 不存在", "Skill not found"),
}


def t(key: str, language: str = DEFAULT_LANGUAGE, **params) -> str:
    zh, en = MESSAGES[key]
    return (en if language == "en" else zh).format(**params)


@contextmanager
def request_language(header: str):
    token = _request_language.set(resolve_ui_locale("auto", header))
    try:
        yield
    finally:
        _request_language.reset(token)


def ui_locale(db) -> ResolvedLanguage:
    row = db.execute("SELECT value FROM settings WHERE key='ui_locale'").fetchone()
    return resolve_ui_locale(
        row[0] if row else DEFAULT_LANGUAGE, _request_language.get()
    )


def ui_text(db, key: str, **params) -> str:
    return t(key, ui_locale(db), **params)


def legacy_callback_state(prefix: str) -> tuple[str, bool]:
    """Only for historical deliveries with no structured callback_deliveries snapshot."""
    for key in (
        "waiting_auth",
        "partial",
        "pending_wrapup",
        "blocked",
        "failed",
        "done",
    ):
        if prefix in MESSAGES["callback." + key]:
            return ("partial", True) if key == "pending_wrapup" else (key, False)
    if prefix.startswith("等待授权"):
        return "waiting_auth", False
    for fragment, status in (
        ("部分完成", "partial"),
        ("受阻", "blocked"),
        ("未完成", "failed"),
        ("失败", "failed"),
    ):
        if fragment in prefix:
            return status, status == "partial" and "待收尾" in prefix
    return "done", False
