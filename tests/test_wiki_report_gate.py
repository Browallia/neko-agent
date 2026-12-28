from backend.core import storage
from backend.knowledge import wiki_pipeline


def test_long_reports_require_reusable_delta_and_merge_by_stable_title(
    memory_trust_home, monkeypatch
):
    def ingest(n):
        with storage.database() as db:
            return wiki_pipeline.ingest_to_wiki(
                db,
                wiki_pipeline.WikiIngestRequest(
                    kind="subtask",
                    subtask_id=n,
                    title=f"run {n}",
                    space_slug="work",
                    content="log " * 600 + str(n),
                ),
            )

    def generate(prompt, payload, *, structured, timeout, internal):
        if structured:
            return {
                "should_save": True,
                "durable_kind": None if payload["title"] == "run 1" else "decision",
            }
        existing = payload.get("existing_page", {}).get("conclusions", "")
        return {"title": "Retention policy", "body": existing + "\nKeep backups."}

    monkeypatch.setattr(wiki_pipeline, "_complete", generate)
    assert ingest(1) is None
    assert len(list((storage.MEM / "reports").glob("*.md"))) == 1
    first, second = ingest(2), ingest(3)
    assert first["id"] == second["id"] and len(second["sources"]) == 2
    assert ingest(3)["sources"] == second["sources"]


def test_unattended_curation_only_merges_identical_pages(
    memory_trust_home, monkeypatch
):
    from backend.knowledge import dreaming, wiki
    from backend.runtime import aux_llm

    with storage.database() as db:
        ids = [
            wiki.compile_to_wiki(
                db,
                space_slug="work",
                title=title,
                content=title + body,
                summary=body,
                conclusions=body,
                source="turn",
            )["id"]
            for title, body in [
                ("Policy", "Keep backups."),
                ("Duplicate", "Keep backups."),
                ("Other", "Keep logs."),
                ("Different", "Rotate logs."),
            ]
        ]
    target, duplicate, other, different = ids
    plan = {
        "merges": [
            {"source_id": different, "target_id": target},
            {"source_id": duplicate, "target_id": target},
        ],
        "prunes": [{"page_id": other}],
    }
    monkeypatch.setattr(aux_llm, "routes", lambda: [("mock", "test")])
    monkeypatch.setattr(aux_llm, "complete", lambda *args, **kwargs: plan)
    token = dreaming.unattended_curation.set(True)
    try:
        with storage.database() as db:
            result = dreaming.curate_wiki(db, scope="all")
            assert [m["source_id"] for m in result["merged"]] == [duplicate]
            assert not result["pruned"] and result["rollback_sha"]
        with storage.database() as db:
            assert not dreaming.curate_wiki(db, scope="all")["merged"]
    finally:
        dreaming.unattended_curation.reset(token)
