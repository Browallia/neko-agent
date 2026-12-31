import pytest

from backend.core import storage
from backend.core.storage_acl import verify_database
from backend.version import DB_SCHEMA_VERSION


def use_root(monkeypatch, root):
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "MEM", root / "memory")


def test_template_clones_are_independent_and_writable(init_test_db, monkeypatch, tmp_path):
    def unexpected_init():
        pytest.fail("clean setup should use the template")

    monkeypatch.setattr(storage, "init", unexpected_init)
    for name in ("first", "second"):
        root = tmp_path / name
        use_root(monkeypatch, root)
        init_test_db()
        verify_database(root / "agent.sqlite3")
        assert sorted(p.name for p in root.glob("agent.sqlite3*")) == ["agent.sqlite3"]
        assert (storage.MEM / "profile.md").exists()
        assert (storage.MEM / "wiki" / "index.md").exists()
        with storage.database() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert not db.execute("SELECT 1 FROM settings WHERE key='fixture_test'").fetchone()
            db.execute("INSERT INTO settings VALUES ('fixture_test','1')")
        (storage.MEM / "wiki" / "index.md").unlink()


@pytest.mark.real_storage_init
def test_init_marker_uses_production_init(init_test_db, monkeypatch, tmp_path):
    use_root(monkeypatch, tmp_path / "agent")
    original = storage.init
    calls = []

    def init():
        calls.append(storage.ROOT)
        original()

    monkeypatch.setattr(storage, "init", init)
    init_test_db()
    assert calls == [storage.ROOT]
    assert storage.schema_version() == DB_SCHEMA_VERSION


def test_existing_zero_byte_database_runs_real_init(init_test_db, monkeypatch, tmp_path):
    use_root(monkeypatch, tmp_path)
    (tmp_path / "agent.sqlite3").touch()
    original = storage.init
    calls = []

    def init():
        calls.append(storage.ROOT)
        original()

    monkeypatch.setattr(storage, "init", init)
    init_test_db()
    assert calls == [tmp_path]
    assert storage.schema_version() == DB_SCHEMA_VERSION
