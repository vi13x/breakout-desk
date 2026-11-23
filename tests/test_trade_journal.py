"""Personal annotations and optimistic concurrency in a dedicated local database."""

import json
import sqlite3
import threading

import pytest

from walt_breakout.trade_journal import MAX_REVISIONS, JournalConflict, TradeJournal


@pytest.fixture
def journal(tmp_path):
    clock = {"now": 1000}
    result = TradeJournal(tmp_path / "analytics-journal.sqlite3", clock_ms=lambda: clock["now"])
    result.clock = clock
    return result


def test_empty_journal_has_no_invented_annotations(journal):
    assert journal.get_entry("paper:pro:1") is None
    assert journal.list_entries() == {"items": [], "total": 0, "limit": 100, "offset": 0}
    assert journal.stats()["entries"] == 0
    assert journal.get_history("paper:pro:1") == []


def test_create_update_and_restore_persist_metadata_without_trading_payload(journal):
    first = journal.save_entry(
        "paper:pro:1",
        {
            "notes": "Закрытие по стопу\nРазобрать вход",
            "tags": ["ПРОБОЙ", "объём", "пробой"],
            "favorite": True,
        },
    )
    assert first["revision"] == 1 and first["tags"] == ["объём", "пробой"]
    assert first["created_ms"] == first["updated_ms"] == 1000
    journal.clock["now"] = 2000
    updated = journal.save_entry("paper:pro:1", {"notes": "Разобрано", "status": "reviewed"}, 1)
    assert updated["revision"] == 2 and updated["favorite"]
    assert updated["tags"] == first["tags"] and updated["created_ms"] == 1000
    restored = TradeJournal(journal.path).get_entry("paper:pro:1")
    assert restored == updated
    assert journal.get_history("paper:pro:1")[0]["action"] == "saved"
    previous = journal.restore_entry("paper:pro:1", 1, 2)
    assert previous["revision"] == 3 and previous["notes"] == first["notes"]
    assert previous["status"] == "new"


def test_updates_need_current_revision_and_failed_cas_preserves_note(journal):
    first = journal.save_entry("trade-1", {"notes": "Original"}, 0)
    for expected in (None, 0, 5):
        with pytest.raises(JournalConflict):
            journal.save_entry("trade-1", {"notes": "Lost update"}, expected)
    assert journal.get_entry("trade-1") == first
    assert len(journal.get_history("trade-1")) == 1


def test_delete_tombstone_prevents_aba_and_explicit_restore_is_possible(journal):
    first = journal.save_entry("trade-1", {"notes": "Keep history", "pinned": True})
    deleted = journal.delete_entry("trade-1", first["revision"])
    assert deleted["deleted"] and deleted["revision"] == 2
    assert journal.get_entry("trade-1") is None and not journal.list_entries()["items"]
    assert journal.get_entry("trade-1", include_deleted=True)["revision"] == 2
    with pytest.raises(JournalConflict):
        journal.save_entry("trade-1", {"notes": "Stale writer"}, 1)
    restored = journal.restore_entry("trade-1", 1, 2)
    assert restored["revision"] == 3 and not restored["deleted"]
    assert restored["notes"] == "Keep history" and restored["pinned"]


def test_batch_updates_are_atomic_when_one_revision_is_stale(journal):
    journal.save_entry("a", {"notes": "A"})
    journal.save_entry("b", {"notes": "B"})
    journal.save_entry("b", {"notes": "B2"}, 1)
    with pytest.raises(JournalConflict):
        journal.bulk_update(["a", "b"], {"tags": ["Reviewed"]}, {"a": 1, "b": 1})
    assert journal.get_entry("a")["revision"] == 1 and journal.get_entry("a")["tags"] == []
    result = journal.bulk_update(["a", "b"], {"tags": ["Reviewed"]}, {"a": 1, "b": 2})
    assert [entry["revision"] for entry in result] == [2, 3]
    assert all(entry["tags"] == ["reviewed"] for entry in result)
    assert journal.get_history("a")[0]["action"] == "batch_saved"


def test_separate_instances_cannot_overwrite_each_other_from_same_revision(journal):
    journal.save_entry("trade-1", {"notes": "Original"})
    peer = TradeJournal(journal.path)
    barrier = threading.Barrier(2)
    results = []

    def save(instance, text):
        barrier.wait(timeout=2)
        try:
            entry = instance.save_entry("trade-1", {"notes": text}, 1)
            results.append(("saved", entry["notes"]))
        except JournalConflict:
            results.append(("conflict", text))

    threads = [
        threading.Thread(target=save, args=(journal, "one")),
        threading.Thread(target=save, args=(peer, "two")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=4)
        assert not thread.is_alive()
    assert sorted(status for status, _ in results) == ["conflict", "saved"]
    assert journal.get_entry("trade-1")["revision"] == 2
    assert len(journal.get_history("trade-1")) == 2


def test_unicode_search_is_casefolded_and_wildcards_are_literal(journal):
    journal.save_entry("a", {"notes": "РАЗБОР РИСКА 100%", "tags": ["Уровень"]})
    journal.save_entry("b", {"notes": "No percent, unrelated"})
    assert journal.list_entries({"search": "разбор риска"})["total"] == 1
    assert journal.list_entries({"search": "%"})["items"][0]["trade_id"] == "a"
    assert journal.list_entries({"search": "_"})["total"] == 0
    assert journal.list_entries({"tag": "УРОВЕНЬ"})["total"] == 1
    assert journal.list_entries({"search": "' OR 1=1 --"})["total"] == 0


def test_exact_tags_support_all_any_and_do_not_match_prefixes(journal):
    journal.save_entry("a", {"tags": ["trend", "volume"], "status": "reviewed"})
    journal.save_entry("b", {"tags": ["trending", "volume"], "favorite": True})
    assert journal.list_entries({"tags": ["trend", "volume"]})["total"] == 1
    assert journal.list_entries({"tags": ["trend", "missing"], "tag_mode": "any"})["total"] == 1
    assert journal.list_entries({"tag": "trend"})["items"][0]["trade_id"] == "a"
    assert journal.list_entries({"status": "reviewed", "favorite": False})["total"] == 1
    assert journal.list_entries({"trade_ids": []})["total"] == 0
    assert journal.list_entries({"trade_ids": ["b"]})["items"][0]["trade_id"] == "b"


def test_pagination_order_is_pinned_then_favorite_then_update_and_stable_id(journal):
    journal.save_entry("a", {"notes": "old"})
    journal.clock["now"] = 2000
    journal.save_entry("b", {"notes": "new"})
    journal.save_entry("c", {"favorite": True})
    journal.save_entry("d", {"pinned": True})
    first = journal.list_entries(limit=2)
    second = journal.list_entries(limit=2, offset=2)
    assert first["total"] == second["total"] == 4
    assert [entry["trade_id"] for entry in first["items"] + second["items"]] == ["d", "c", "b", "a"]


def test_statistics_count_only_active_notes_and_normalized_tags(journal):
    journal.save_entry("a", {"tags": ["one", "two"], "pinned": True})
    journal.save_entry("b", {"tags": ["ONE"], "favorite": True, "status": "watch"})
    journal.save_entry("c", {"status": "reviewed"})
    journal.delete_entry("c", 1)
    result = journal.stats()
    assert result["entries"] == 2 and result["pinned"] == result["favorites"] == 1
    assert result["statuses"]["reviewed"] == 0 and result["statuses"]["watch"] == 1
    assert result["tags"] == [{"tag": "one", "count": 2}, {"tag": "two", "count": 1}]


def test_history_is_bounded_and_old_restore_does_not_silently_overwrite(journal):
    entry = journal.save_entry("trade-1", {"notes": "0"})
    for n in range(MAX_REVISIONS + 5):
        entry = journal.save_entry("trade-1", {"notes": str(n)}, entry["revision"])
    history = journal.get_history("trade-1")
    assert len(history) == MAX_REVISIONS and history[0]["revision"] == entry["revision"]
    with pytest.raises(ValueError, match="недоступна"):
        journal.restore_entry("trade-1", 1, entry["revision"])
    assert journal.get_entry("trade-1") == entry


def test_clock_rollback_does_not_reorder_an_updated_annotation(journal):
    first = journal.save_entry("a", {"notes": "first"})
    journal.clock["now"] = 900
    second = journal.save_entry("a", {"notes": "second"}, 1)
    assert second["updated_ms"] >= first["updated_ms"]


@pytest.mark.parametrize(
    "patch",
    [
        {"notes": "x" * 4001},
        {"notes": "x\x00y"},
        {"notes": []},
        {"favorite": 1},
        {"tags": ["x"] * 13},
        {"tags": ["bad\ncontrol"]},
        {"status": "execute"},
        {"access_token": "never-stored"},
        {},
    ],
)
def test_invalid_changes_never_create_a_partial_note(journal, patch):
    with pytest.raises(ValueError):
        journal.save_entry("a", patch)
    assert journal.get_entry("a") is None and not journal.get_history("a")
    assert "never-stored" not in journal.path.read_bytes().decode("utf-8", errors="ignore")


@pytest.mark.parametrize(
    "filters",
    [
        {"unknown": 1},
        {"pinned": "false"},
        {"tags": "one"},
        {"tag_mode": []},
        {"search": "x" * 129},
        {"status": {}},
        {"trade_ids": ["../outside"]},
    ],
)
def test_invalid_filters_are_rejected(journal, filters):
    with pytest.raises(ValueError):
        journal.list_entries(filters)


def test_trading_or_unrelated_database_is_refused_without_changing_its_bytes(tmp_path):
    path = tmp_path / "guarded.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE state(id INTEGER PRIMARY KEY,payload TEXT)")
        connection.execute("INSERT INTO state VALUES (1,?)", (json.dumps({"cash": "5"}),))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="ledger"):
        TradeJournal(path)
    assert path.read_bytes() == before
    with sqlite3.connect(path) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert tables == {"state"}


def test_unknown_schema_version_and_corrupt_file_fail_closed(tmp_path):
    path = tmp_path / "journal.sqlite3"
    TradeJournal(path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE journal_meta SET version=2")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Версия"):
        TradeJournal(path)
    assert path.read_bytes() == before
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a sqlite file")
    with pytest.raises(ValueError, match="повреждён"):
        TradeJournal(corrupt)


def test_non_database_path_cannot_be_accidentally_replaced(tmp_path):
    target = tmp_path / "source.py"
    target.write_text("original source")
    with pytest.raises(ValueError):
        TradeJournal(target)
    assert target.read_text() == "original source"


def test_api_returns_copies_and_only_annotation_schema(journal):
    original = journal.save_entry("a", {"notes": "Keep", "tags": ["tag"]})
    original["tags"].append("mutated")
    listing = journal.list_entries()
    listing["items"][0]["tags"].append("another")
    assert journal.get_entry("a")["tags"] == ["tag"]
    assert set(journal.get_entry("a")) == {
        "trade_id",
        "revision",
        "created_ms",
        "updated_ms",
        "notes",
        "tags",
        "favorite",
        "pinned",
        "status",
        "deleted",
    }


def test_storage_failure_rolls_back_the_entire_batch_and_audit_history(journal, monkeypatch):
    journal.save_entry("a", {"notes": "A"})
    journal.save_entry("b", {"notes": "B"})
    original = journal._write

    def second_write_fails(connection, ident, *args, **kwargs):
        if ident == "b":
            raise OSError("simulated disk full")
        return original(connection, ident, *args, **kwargs)

    monkeypatch.setattr(journal, "_write", second_write_fails)
    with pytest.raises(OSError):
        journal.bulk_update(["a", "b"], {"notes": "changed"}, {"a": 1, "b": 1})
    assert journal.get_entry("a")["notes"] == "A"
    assert journal.get_entry("b")["notes"] == "B"
    assert len(journal.get_history("a")) == len(journal.get_history("b")) == 1


def test_optional_empty_tag_does_not_break_all_entries_filter(journal):
    journal.save_entry("a", {"tags": ["tag"]})
    assert journal.list_entries({"tag": ""})["total"] == 1
    assert journal.list_entries({"tags": None})["total"] == 1


def test_capacity_failure_does_not_change_existing_metadata(journal, monkeypatch):
    monkeypatch.setattr("walt_breakout.trade_journal.MAX_ENTRIES", 1)
    first = journal.save_entry("a", {"notes": "A"})
    with pytest.raises(ValueError, match="лимит"):
        journal.save_entry("b", {"notes": "B"})
    assert journal.get_entry("a") == first and journal.get_entry("b") is None
