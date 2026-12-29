"""A plugin can satisfy its own one-shot waits, never start a chat."""

import json
import re

from backend.core import storage
from backend.plugins.models import is_package_ready
from backend.plugins.secrets import redact
from backend.runtime import continuations
from backend.safety.secret_detector import redact_secrets

PERMISSION = "continuation:signal"


def main_only(binding):
    package, tool, _ = binding
    return (PERMISSION in getattr(package, "manifest", {}).get("permissions", ())
            and "continue_with" in tool.get("parameters", {}).get("properties", {}))


def enabled(host, plugin_id):
    package = host.packages.get(plugin_id) if host else None
    generation = getattr(package, "generation", None)
    return bool(package and is_package_ready(package) and PERMISSION in package.manifest["permissions"]
                and generation and generation.current() and not generation.loading
                and PERMISSION in generation.permissions)


class Signals:
    def __init__(self, host, generation):
        self.host, self.generation = host, generation

    def _ref(self, ref):
        package = self.generation.package
        if not enabled(self.host, package.id) or not self.generation.current() or self.host.packages[package.id] is not package:
            return None
        if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{32}", ref):
            raise ValueError("无效的事件编号")
        return f"{package.id}:{ref}"

    def signal(self, ref, *, event_id, summary):
        if any(not isinstance(s, str) or not s.strip() or len(s) > limit or "\0" in s
               for s, limit in ((event_id, 256), (summary, 500))):
            raise ValueError("事件编号或摘要无效")
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            key = self._ref(ref)
            if not key:
                return "retry"
            plan = db.execute("SELECT * FROM continuation_plans WHERE wait_for_event=?", (key,)).fetchone()
            if not plan:
                return "inactive"
            if plan["status"] != "pending":
                try:
                    previous = json.loads(plan["dependency_context"] or "null")
                except (TypeError, ValueError, RecursionError):
                    return "inactive"
                if isinstance(previous, dict) and previous.get("event_id") == event_id:
                    return "duplicate"
                return "inactive"
            data = dict(source=self.generation.package.id, event_id=event_id, summary=redact_secrets(redact(summary))[:500])
            now = continuations._now()
            db.execute("""UPDATE continuation_plans SET status='triggered', triggered_at=?, updated_at=?,
                          hop_count=hop_count+1, dependency_context=? WHERE id=? AND status='pending'""",
                       (now, now, json.dumps(data, ensure_ascii=False), plan["id"]))
            storage.invalidate_continuation_status(db, plan)
            return "accepted"

    def cancel(self, ref):
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            key = self._ref(ref)
            if not key:
                return False
            plans = db.execute("""UPDATE continuation_plans SET status='cancelled',updated_at=? WHERE wait_for_event=?
                       AND status IN ('pending','triggered','paused_budget') AND message_id IS NULL
                       RETURNING source_message_id,message_id""", (continuations._now(), key)).fetchall()
            for plan in plans:
                storage.invalidate_continuation_status(db, plan)
            return True
