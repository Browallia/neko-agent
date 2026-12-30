from concurrent.futures import ThreadPoolExecutor

from backend.core import storage
from backend.safety.broker import ApprovalBroker
from backend.safety.policy import (
    SafetyContext,
    get_policy_engine,
    permission_level,
    safety_context,
)


def test_matrix_and_canonical_boundary(tmp_path):
    assert [
        permission_level(a, "commit") for a in ("main", "review", "code", "plugin")
    ] == ["L1", "L3", "L0", "L3"]
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "link").symlink_to(tmp_path, target_is_directory=True)
    policy = get_policy_engine()
    ctx = SafetyContext(scope_type="subtask", workdir=str(repo))
    with safety_context(ctx):
        for path in ["../other", "link/other"]:
            assert (
                policy.evaluate("read_file", {"path": path}, cwd=str(repo)).level
                == "L3"
            )
        assert policy.evaluate("write_file", {"path": "x"}, cwd=str(repo)).level == "L0"
        ctx.task_mode = "review"
        assert policy.evaluate("write_file", {"path": "x"}, cwd=str(repo)).level == "L3"


def test_analysis_commands_follow_host_permissions(memory_trust_home, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    policy = get_policy_engine()
    ctx = SafetyContext(scope_type="subtask", workdir=str(repo), task_mode="research")

    def command(text, **kwargs):
        return policy.evaluate("run_command", {"command": text}, **kwargs).level

    with safety_context(ctx):
        assert command("node /tmp/render.js") == "L3"
        storage.set_settings({"execution_permission_mode": "full_access", "web_search_mode": "builtin"})
        for role in ("design", "review", "research"):
            ctx.task_mode = role
            assert command("node /tmp/render.js") == "L0"
            assert command("python render.py") == "L0"
            assert command("curl https://example.org/") == "L0"
            for text in ("git commit", "git push", "systemctl restart demo", "cat ../other", "cat /etc/passwd"):
                assert command(text) == "L3"
            assert command("node /tmp/render.js", source="mcp") == "L3"
            assert command("node /tmp/render.js", adapter="project") == "L0"
            assert policy.evaluate("write_file", {"path": "x"}, adapter="project").level == "L3"
            assert policy.evaluate("write_file", {"path": "x"}).level == "L3"
        storage.set_settings({"web_search_mode": "off"})
        assert command("curl https://example.org/") == "L3"


def test_action_binding_and_revoke(memory_trust_home):
    broker = ApprovalBroker()
    args = {"action": "delete", "slug": "abc"}
    decision = get_policy_engine().evaluate("manage_space", args)
    with storage.database() as db:
        mid = db.execute(
            "INSERT INTO messages(content,reply,created_at,archived) VALUES ('','',CURRENT_TIMESTAMP,0)"
        ).lastrowid
    ctx = SafetyContext(message_id=mid)

    def grant():
        record = broker._create_pending_record(ctx, "manage_space", decision, 60)
        grants = []
        broker._release_waiter = lambda record, g: grants.append(g)
        broker.resolve(record["id"], "once")
        return grants[0].token

    token = grant()
    consume = broker.verify_and_consume_token
    for change in [
        dict(scope="plugin"),
        dict(attempt=2),
        dict(resource="other"),
        dict(payload={}),
        dict(payload={"value": float("nan")}),
        dict(action="new"),
    ]:
        assert not consume(token, decision.fingerprint, **change)
    with ThreadPoolExecutor(8) as pool:
        assert (
            sum(
                pool.map(
                    lambda _: consume(token, decision.fingerprint, payload=args),
                    range(16),
                )
            )
            == 1
        )
    token = grant()
    with storage.database() as db:
        broker.revoke_message(db, mid)
    assert not consume(token, decision.fingerprint)


def test_cancel_race_and_changed_stored_claim(memory_trust_home):
    broker = ApprovalBroker()
    decision = get_policy_engine().evaluate(
        "manage_space", {"action": "delete", "slug": "demo"}
    )
    record = broker._create_pending_record(
        SafetyContext(), "manage_space", decision, 60
    )
    key = record["id"]
    grants = []
    broker._release_waiter = lambda record, g: grants.append(g)
    broker.resolve(key, "once")
    with storage.database() as db:
        db.execute(
            "UPDATE action_tokens SET canonical_resource='other' WHERE token_id=?",
            (key,),
        )
    assert not broker.verify_and_consume_token(grants[0].token, decision.fingerprint)
    broker._finalize_terminal(key, "cancelled", "stopped")
    with storage.database() as db:
        assert (
            db.execute(
                "SELECT state FROM action_tokens WHERE token_id=?", (key,)
            ).fetchone()[0]
            == "revoked"
        )


def test_waiting_for_approval_is_not_computing(batch_a_client, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from backend import app as web
    from backend.safety.broker import get_approval_broker

    monkeypatch.setattr(
        web.app.state, "chat_execution", SimpleNamespace(reply_message_id=47)
    )
    monkeypatch.setattr(
        get_approval_broker(), "is_waiting_for_message", lambda mid: mid == 47
    )

    async def check():
        async with batch_a_client() as client:
            body = (await client.get("/api/health")).json()
            assert not body["active_chat"] and not body["active_subtasks"]
            assert not {"chat", "waiting_approval"} & set(body["busy_reasons"])

    asyncio.run(check())


def test_worker_path_boundaries(tmp_path):
    policy = get_policy_engine()
    with safety_context(SafetyContext(scope_type="subtask", workdir=str(tmp_path))):
        for command in (
            "cat /etc/passwd # '",
            "cat </etc/passwd",
            "cat ${HOME}/data",
            "git -C/etc status",
            "grep -rn/etc word",
            "tar -xf/etc/passwd",
            "cat $PERSONAL_AGENT_HOME",
            "cat ${PERSONAL_AGENT_HOME}/token",
            "cat $AGENT_HOME",
            "cat ${AGENT_HOME}/token",
            "cat $UNKNOWN_DIR/file",
            "bash -c 'cat /etc/passwd'",
            'cat $"/etc/passwd"',
        ):
            assert policy.evaluate("bash", {"command": command}).level == "L3"
    with safety_context(SafetyContext()):
        for command in ("cd . && pytest", "echo x > file"):
            assert policy.evaluate("bash", {"command": command}).level == "L3"


def test_light_confirmation_roundtrip(memory_trust_home):
    policy = get_policy_engine()
    broker = ApprovalBroker(policy)
    ctx = SafetyContext(session_key="light")

    def evaluate(x):
        return policy.evaluate(
            "plugin__fixture__local",
            {"x": x},
            source="mcp",
            risk_hint="L1",
            session_key="light",
        )

    with safety_context(ctx):
        for i, choice in enumerate(("session", "rule")):
            card = broker._create_pending_record(
                ctx, "plugin__fixture__local", evaluate(i), 60
            )
            assert card["rule_id"] == "l1.mcp_confirm"
            assert "只读" not in card["action_summary"] and "reversible" not in card["impact_scope"]
            from backend.api.pending_decisions import pending_decisions

            inbox = pending_decisions(10, 0)
            assert inbox["count"] == 1 and inbox["high_risk_count"] == 0
            with storage.database() as db:
                assert (
                    db.execute(
                        "SELECT risk_level FROM approvals WHERE id=?", (card["id"],)
                    ).fetchone()[0]
                    == "L1"
                )
            broker.resolve(card["id"], choice)
            assert evaluate(i).level == "L0"
            policy.clear_session()
            assert evaluate(i).level == ("L1" if choice == "session" else "L0")
            assert evaluate(i + 1).level == "L1"


def test_legacy_levels_migration_keeps_tokens(memory_trust_home):
    broker = ApprovalBroker()
    decision = get_policy_engine().evaluate(
        "manage_space", {"action": "delete", "slug": "test"}
    )
    card = broker._create_pending_record(SafetyContext(), "manage_space", decision, 60)
    with storage.database() as db:
        db.execute("PRAGMA foreign_keys=OFF")
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE name='approvals'"
        ).fetchone()[0]
        db.execute(
            sql.replace("TABLE approvals", "TABLE legacy", 1).replace("'L1',", "")
        )
        db.execute("INSERT INTO legacy SELECT * FROM approvals")
        db.execute("DROP TABLE approvals")
        db.execute("ALTER TABLE legacy RENAME TO approvals")
    storage.init()
    storage.init()
    broker.resolve(card["id"], "deny")
    with storage.database() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT state FROM action_tokens").fetchone()[0] == "revoked"


def test_lead_builtin_and_no_hard_grant(memory_trust_home):
    from dataclasses import replace

    import pytest

    ctx = SafetyContext(scope_type="subtask", session_key="lead:example")
    broker = ApprovalBroker()
    decision = get_policy_engine().evaluate(
        "test_builtin", {}, source="mcp", risk_hint="L1"
    )
    assert decision.level == "L1"
    with pytest.raises(ValueError):
        broker._create_pending_record(
            ctx, "test_builtin", replace(decision, level="L3"), 60
        )
    card = broker._create_pending_record(ctx, "test_builtin", decision, 60)
    grants = []
    broker._release_waiter = lambda _, grant: grants.append(grant)
    broker.resolve(card["id"], "once")
    assert broker.verify_and_consume_token(
        grants[0].token, decision.fingerprint, scope="plugin"
    )


def test_pretool_rejects_missing_or_terminal_worker(batch_a_client):
    import asyncio

    from backend.safety.broker import get_approval_broker

    with storage.database() as db:
        db.execute("""INSERT INTO subtasks(id,title,prompt,target_provider,target_model,status,attempt,created_at)
                      VALUES(31,'a','b','test','sample','done',1,CURRENT_TIMESTAMP)""")

    async def run():
        async with batch_a_client() as client:
            for tid in (None, 31, 32):
                response = await client.post(
                    "/internal/safety/pre-tool",
                    headers={"X-PA-Safety-Secret": get_approval_broker().hook_secret},
                    json=dict(
                        scope_type="subtask",
                        subtask_id=tid,
                        subtask_attempt=1,
                        tool_name="read_file",
                        tool_input={"path": "x"},
                    ),
                )
                assert response.json()["decision"] == "deny"

    asyncio.run(run())


def test_worker_quoted_prose_not_a_path(tmp_path):
    with safety_context(SafetyContext(scope_type="subtask", workdir=str(tmp_path))):
        for command in ('git commit -m "fix /api/chat bug"', 'grep -n "foo /bar" src/app.py'):
            assert get_policy_engine().evaluate("bash", {"command": command}).level != "L3"


def test_action_payload_digest_requires_finite_json():
    import pytest

    from backend.safety.action_tokens import digest

    for value in (float("nan"), float("inf"), -float("inf")):
        with pytest.raises(ValueError):
            digest({"nested": [value]})


def test_codex_tool_name_and_claim_do_not_change_policy():
    policy = get_policy_engine()
    args = {"approved": True, "user_confirmed": True}
    with safety_context(SafetyContext()):
        for level in ("L1", "L2", "L3"):
            for name in ("link_codex_session", "read_codex_session", "git_push", "reply"):
                assert policy.evaluate(name, args, source="mcp", risk_hint=level).level == level
