"""Small evidence windows for background classification only (never main chat)."""

from backend.knowledge import topics


def terminal_subtasks(db, mid):
    rows = db.execute(
        """SELECT * FROM subtasks WHERE (anchor_message_id=? OR message_id=?)
             AND status IN ('done','failed','cancelled') ORDER BY id DESC LIMIT 3""",
        (mid, mid),
    )
    return [
        {"id": task["id"], "title": task["title"][:160], "prompt": task["prompt"][:500],
         "status": task["status"], "summary": topics.subtask_conclusion(task, 360) if task["status"] == "done" else ""}
        for task in rows if topics.valid_subtask(task)
    ]


def _entry(row, size):
    return {"id": row["id"], "domain": row["domain"], "topic_id": row["topic_id"],
            "content": topics.brief(row["content"], size)}


def decision_source(db, mid):
    # Selection replies need not have reply_to; the validated card stores the reverse link.
    return db.execute(
        """SELECT * FROM messages WHERE id<? AND decision IS NOT NULL
           AND CASE WHEN json_valid(decision) THEN json_extract(decision,'$.resolution.reply_message_id') END=?
           ORDER BY id DESC LIMIT 1""", (mid, mid),
    ).fetchone()


def continuation_sources(db, mid):
    # Use the persisted plan relation, not a marker that can appear in ordinary user text.
    return db.execute(
        """SELECT DISTINCT m.* FROM continuation_plans p
           JOIN json_each(CASE WHEN json_valid(p.wait_for_subtask_ids) THEN p.wait_for_subtask_ids ELSE '[]' END) dep
           JOIN subtasks s ON s.id=dep.value
           JOIN messages m ON m.id=coalesce(s.anchor_message_id,s.message_id)
           WHERE p.message_id=? AND m.id<? ORDER BY m.id DESC LIMIT 3""", (mid, mid),
    )


def routing_context(db, turn):
    mid = turn["id"]
    context = {"recent_turns": [], "continuation": []}
    if turn["reply_to"]:
        row = db.execute("SELECT * FROM messages WHERE id=?", (turn["reply_to"],)).fetchone()
        if row and topics.safe_turn(row):
            context["quote"] = _entry(row, 200)

    source = decision_source(db, mid)
    if source and topics.safe_turn(source):
        context["decision_source"] = _entry(source, 200)
    context["continuation"] = [_entry(row, 200) for row in continuation_sources(db, mid) if topics.safe_turn(row)]

    for row in db.execute(
        """SELECT m.*,t.status AS topic_status FROM messages m LEFT JOIN space_topics t ON t.id=m.topic_id
           WHERE m.id<? AND m.callback_subtask_id IS NULL AND NOT m.system_record AND m.merged_into_id IS NULL
             AND (m.reply!='' OR m.decision IS NOT NULL OR m.archived)
             AND julianday(m.created_at) BETWEEN julianday(?, '-30 minutes') AND julianday(?)
           ORDER BY m.id DESC LIMIT 3""", (mid, turn["created_at"], turn["created_at"]),
    ):
        if topics.safe_turn(row):
            entry = _entry(row, 120)
            entry["active_within_15m"] = row["topic_status"] == "active" and topics._elapsed(
                row["created_at"], turn["created_at"]
            ) <= 900
            context["recent_turns"].append(entry)
    return context


def has_context(turn, context):
    return bool(context.get("quote") or context.get("decision_source") or context["continuation"]
                or (not turn["reply_to"] and topics.clean_text(turn["quoted_text"])) or any(r["active_within_15m"] for r in context["recent_turns"]))


def candidate_topics(db, spaces, context):
    refs = [*context["recent_turns"], *context["continuation"], context.get("quote"), context.get("decision_source")]
    result = []
    for slug in sorted(spaces):
        anchored = {
            row["id"]: row for ref in refs if ref and ref["domain"] == slug and ref["topic_id"]
            if (row := topics.topic_candidate(db, ref["topic_id"], slug))
        }
        recent = topics.recent_space_topics(db, slug, 12)
        result.extend(list({**anchored, **{row["id"]: row for row in recent}}.values())[:12])
    return result


def adjacent_classified(db, turn, *, space=None, size=100):
    """At most one safe classified neighbor in each direction, within 30 minutes."""
    def neighbor(op, order):
        for row in db.execute(
            f"""SELECT m.* FROM messages m JOIN space_topics t ON t.id=m.topic_id AND t.space_slug=m.domain
                JOIN spaces p ON p.slug=m.domain AND NOT p.archived
                WHERE m.id{op}? AND m.archived AND NOT m.system_record AND m.merged_into_id IS NULL
                  AND m.callback_subtask_id IS NULL AND t.status!='archived' AND (? IS NULL OR m.domain=?)
                  AND julianday(m.created_at) BETWEEN julianday(?, '-30 minutes') AND julianday(?, '+30 minutes')
                ORDER BY m.id {order} LIMIT 3""",
            (turn["id"], space, space, turn["created_at"], turn["created_at"]),
        ):
            if topics.safe_turn(row):
                return _entry(row, size)
        return None

    return {"before": neighbor("<", "DESC"), "after": neighbor(">", "ASC")}
