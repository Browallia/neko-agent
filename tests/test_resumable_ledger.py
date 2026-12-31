import re
from datetime import datetime, timedelta, timezone

import pytest

from backend.agent import agent, harness
from backend.core import storage


def message(db, text, topic=None):
    return db.execute(
        "INSERT INTO messages(content,reply,created_at,topic_id,archived) VALUES (?,'',CURRENT_TIMESTAMP,?,0)",
        (text, topic),
    ).lastrowid


def task(db, text, *, mid=None, hours=0, status="done", owner="main", local=0, session="test-session", cwd=None):
    # Keep the fixture at whole-second precision so it cannot round ahead of SQLite now.
    finished = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=hours)
    return db.execute(
        """INSERT INTO subtasks(message_id,title,prompt,target_provider,target_model,created_at,finished_at,
                   status,native_session_id,owner,local_analysis,task_mode,workdir)
           VALUES (?,?,'Review','runner','default',?, ?,?,?,?,?, 'review',?)""",
        (mid, text, (finished - timedelta(days=8)).isoformat(), finished.isoformat(),
         status, session, owner, local, cwd),
    ).lastrowid


def line(ledger, label):
    return next((part for part in ledger.splitlines() if part.startswith(f"- {label}:")), "")


def test_recent_resumable_ground_truth_is_bounded_and_safe(memory_trust_home):
    with storage.database() as db:
        tasks = [task(db, "Review\n" + "x" * 300, status=status) for status in
                 ("done", "failed", "cancelled", "done", "failed", "done")]
        # Store a synthetic credential in a title; the ledger must redact before trimming.
        secret = "ghp_" + "abc123" * 6
        db.execute("UPDATE subtasks SET title=? WHERE id=?", (f"Review {secret}", tasks[-1]))
        task(db, "too old", hours=25)
        running = task(db, "still working", status="running")
        task(db, "owned", owner="plugin:sample")
        task(db, "local", local=1)
        task(db, "missing native session", session=" ")
        envelope = harness.assemble_prompt(db, domain="work", turn={"id": 1}, text_for_model="next")
    ledger = envelope.ledger
    recent = line(ledger, "Recent resumable")
    assert envelope.inflight_ids == (running,)
    assert envelope.dynamic_suffix.endswith(envelope.inflight)
    assert "still working" not in ledger
    assert len(recent) <= 300
    assert list(map(int, re.findall(r"#(\d+)\[", recent))) == tasks[:0:-1]
    assert "[cancelled/review/runner]" in recent
    assert secret not in ledger and secret[:14] not in ledger
    assert "test-session" not in ledger


@pytest.mark.parametrize("request_text", [
    "Re-review team/sample-app#15", "请复审 sample-app#15", "再看 #15",
    "https://code.example/team/sample-app/pull/15", "复查 sample-app",
])
def test_older_target_match_across_interleaved_turns(memory_trust_home, monkeypatch, request_text):
    with storage.database() as db:
        old = task(db, "Initial team/sample-app#15 review", hours=48)
        too_old = task(db, "Older team/sample-app#15", hours=169)
        recent = task(db, "Latest team/sample-app#15", hours=1)
        for _ in range(10):
            task(db, "Unrelated", mid=message(db, "An unrelated conversation"), hours=30)
        mid = message(db, request_text)
        turn = storage.fetch_turn(db, mid)

    def stream(*args, native_prompt, mcp_turn_ctx, **kwargs):
        ledger = native_prompt.envelope.ledger
        related = line(ledger, "Resumable on this topic or target")
        assert f"#{old}[done/review/runner]" in related
        assert f"#{recent}[" not in related and f"#{too_old}[" not in ledger
        assert f"#{recent}[" in line(ledger, "Recent resumable")
        assert old in mcp_turn_ctx["turn"]["_known_tasks"]
        assert "use `list_subtasks` first" in native_prompt.envelope.static_prefix
        yield {"round_end": {"content": "I found the earlier review.", "tool_calls": []}}

    monkeypatch.setattr(agent.runtime_chat, "stream_round", stream)
    list(agent.run_turn(turn, request_text, "codex", "test"))


def test_topic_and_host_matches_do_not_use_an_unrelated_pr(memory_trust_home):
    with storage.database() as db:
        topic = db.execute(
            """INSERT INTO space_topics(space_slug,slug,title,created_at,updated_at,last_activity_at)
               VALUES ('work','investigate','Investigate',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
        ).lastrowid
        topical = task(db, "Investigate", mid=message(db, "Investigate", topic), hours=48)
        hosted = task(db, "Check https://docs.example/guide", hours=48)
        repo = task(db, "Check current work", hours=48, cwd="/workspace/alder")
        task(db, "Review first/project#15", hours=48)
        task(db, "Review second/project#15", hours=48)
        for request in ("Review #15", "Review first/project#16", "Review third/project#15"):
            assert not line(harness.active_ledger(db, request=request), "Resumable on this topic or target")
        topic_line = line(harness.active_ledger(db, topic_id=topic, request="继续刚才那个"), "Resumable on this topic or target")
        assert f"#{topical}[" in topic_line and f"#{hosted}[" not in topic_line
        host_line = line(harness.active_ledger(db, request="follow up on docs.example"), "Resumable on this topic or target")
        assert f"#{hosted}[" in host_line and f"#{topical}[" not in host_line
        repo_line = line(harness.active_ledger(db, request="复查 alder"), "Resumable on this topic or target")
        assert f"#{repo}[" in repo_line


def test_related_resumables_keep_only_two_newest(memory_trust_home):
    with storage.database() as db:
        matches = [task(db, "Review team/sample-app#15", hours=48 + i) for i in range(3)]
        ledger = harness.active_ledger(db, request="Review team/sample-app#15")
    assert list(map(int, re.findall(r"#(\d+)\[", ledger))) == matches[:0:-1]
