"""User-visible entry points that consume both personal and project work."""

from backend.agent import harness
from backend.core import storage
from backend.knowledge import organizer
from backend.plugins import views


def test_personal_context_excludes_project_and_local_tasks(batch_a_home):
    with storage.database() as db:
        db.execute("INSERT INTO messages(id,content,reply,created_at,archived) VALUES (1,'question','answer','2026-12-25',0)")
        db.executemany(
            """INSERT INTO subtasks(id,message_id,owner,title,local_analysis,status,prompt,target_provider,
               target_model,created_at) VALUES (?,?,?,?,?,'running','sample','codex','default','2026-12-25')""",
            [(1, 1, 'main', 'personal-visible', 0),
             (2, None, 'neko-plugin-dev-projects/proj-1', 'private-project', 0),
             (3, 1, 'main', 'private-analysis', 1)],
        )
        envelope = harness.assemble_prompt(db, domain="work", turn={"id": 2}, text_for_model="next")
        for text in (str(storage.context_messages(db, "system", "next", "work")), envelope.full_system_prompt):
            assert "personal-visible" in text
            assert "private-project" not in text and "private-analysis" not in text
        db.execute("UPDATE subtasks SET status='done' WHERE id IN (2,3)")
    assert organizer.compile_subtask_closeout_to_wiki(2) is None
    assert organizer.compile_subtask_closeout_to_wiki(3) is None


def test_progress_cards_remain_distinct_and_reject_unsafe_links(batch_a_home):
    with storage.database() as db:
        db.execute("INSERT INTO messages(id,content,reply,created_at,archived) VALUES (1,'start','ok','2026-12-25',0)")
    for link in ("https://invalid.example", "#projects/../settings", "#projects/%2fadmin", 2):
        assert views.view_link(link) == {}
    for key, title in (("a", "first"), ("b", "second"), ("a", "updated")):
        card = views.sanitize_view_payload(
            dict(view_id="progress", title=title, deep_link="#projects/" + key,
                 spec={"blocks": [{"type": "text", "text": title}]}), plugin_id="demo",
        )
        storage.append_message_ui_card(1, card)
    with storage.database() as db:
        cards = storage.fetch_turn(db, 1)["ui_cards"]
        assert [(c["deep_link"], c["title"]) for c in cards] == [
            ("#projects/a", "updated"), ("#projects/b", "second"),
        ]
