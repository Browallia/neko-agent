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
