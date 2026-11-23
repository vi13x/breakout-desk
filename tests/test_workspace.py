"""Personal layouts persist atomically without affecting account configuration."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from walt_breakout.workspace import MAX_WORKSPACES, WorkspaceStore


@pytest.fixture
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspaces.json", ["BTC", "ETH", "SOL", "HYPE", "CRV"])


def active(snapshot):
    return next(row for row in snapshot["workspaces"] if row["id"] == snapshot["active_id"])


def test_defaults_are_read_only_personal_data_not_trading_permissions(store):
    snapshot = store.snapshot()
    assert snapshot["revision"] == 0 and snapshot["active_id"] == "default"
    assert active(snapshot)["selected_symbol"] == "BTC"
    assert active(snapshot)["favorites"] == ["BTC", "ETH", "SOL", "HYPE"]
    assert not store.path.exists()
    assert not {"risk", "mode", "execution", "token", "api_key"} & active(snapshot).keys()


def test_defaults_follow_the_actual_catalog_even_without_core_symbols(tmp_path):
    store = WorkspaceStore(tmp_path / "workspace.json", ["XAU", "CRV"])
    assert active(store.snapshot())["selected_symbol"] == "CRV"
    empty = WorkspaceStore(tmp_path / "empty.json", [])
    assert active(empty.snapshot())["selected_symbol"] is None


def test_save_merges_display_options_and_filters_but_replaces_ordered_lists(store):
    result = store.save(
        "default",
        {
            "name": "Рабочий график",
            "selected_symbol": "CRV",
            "interval": "1m",
            "chart": {"show_ema": False, "focus": True},
            "filters": {"category": "crypto", "search": "cr", "favorites_only": True},
            "favorites": ["CRV", "BTC", "CRV"],
            "watchlists": [{"id": "breakout", "name": "Пробои", "symbols": ["SOL", "SOL", "CRV"]}],
        },
        expected_revision=0,
    )
    row = active(result)
    assert result["revision"] == 1 and row["chart"]["show_volume"] is True
    assert row["chart"]["show_ema"] is False and row["chart"]["focus"] is True
    assert row["filters"] == {
        "category": "crypto",
        "search": "cr",
        "favorites_only": True,
        "sort": "volume",
    }
    assert row["favorites"] == ["CRV", "BTC"]
    assert row["watchlists"][0]["symbols"] == ["SOL", "CRV"]
    restored = WorkspaceStore(store.path, store.allowed_symbols)
    assert restored.snapshot() == result


def test_result_and_input_are_copied_instead_of_retaining_mutable_objects(store):
    patch = {"favorites": ["SOL"]}
    saved = store.save("default", patch)
    patch["favorites"].append("ETH")
    active(saved)["favorites"].append("BTC")
    assert active(store.snapshot())["favorites"] == ["SOL"]


@pytest.mark.parametrize(
    "patch",
    [
        {"risk": {"per_trade_pct": "1"}},
        {"token": "not-allowed"},
        {"chart": {"leverage": 100}},
        {"filters": {"auto_start": True}},
        {"interval": "1s"},
        {"selected_symbol": "UNKNOWN"},
        {"favorites": ["UNKNOWN"]},
        {"chart": {"show_ema": 1}},
        {"filters": {"favorites_only": "true"}},
        {"filters": {"sort": []}},
        {"name": "bad\nname"},
    ],
)
def test_invalid_patch_is_atomic_and_cannot_change_live_settings(store, patch):
    store.save("default", {"name": "До изменения"})
    before = store.path.read_bytes()
    with pytest.raises(ValueError):
        store.save("default", patch, expected_revision=1)
    assert store.path.read_bytes() == before


def test_revision_conflict_does_not_overwrite_another_window(store):
    second = WorkspaceStore(store.path, store.allowed_symbols)
    first_snapshot, second_snapshot = store.snapshot(), second.snapshot()
    store.save("default", {"name": "Из первого окна"}, first_snapshot["revision"])
    with pytest.raises(ValueError, match="другом окне"):
        second.save("default", {"name": "Устаревшее окно"}, second_snapshot["revision"])
    assert active(second.snapshot())["name"] == "Из первого окна"


def test_create_copy_activate_and_remove_preserve_independent_layouts(store):
    store.save("default", {"favorites": ["CRV"], "interval": "15m"})
    new = store.create("Вторая", copy_from="default", expected_revision=1)
    ident = new["active_id"]
    assert ident != "default" and active(new)["interval"] == "15m"
    store.save(ident, {"favorites": ["ETH"]}, new["revision"])
    original = store.activate("default")
    assert active(original)["favorites"] == ["CRV"]
    removed = store.remove("default", original["revision"])
    assert removed["active_id"] == ident and active(removed)["favorites"] == ["ETH"]
    with pytest.raises(ValueError, match="Последнее"):
        store.remove(ident)


def test_workspace_limit_and_unknown_ids_do_not_mutate_store(store):
    for n in range(MAX_WORKSPACES - 1):
        store.create(f"Окно {n}")
    before = store.path.read_bytes()
    for operation in (
        lambda: store.create("Лишнее"),
        lambda: store.create("Копия", copy_from="missing"),
        lambda: store.activate("missing"),
        lambda: store.remove("missing"),
        lambda: store.save("missing", {"interval": "1m"}),
    ):
        with pytest.raises(ValueError):
            operation()
        assert store.path.read_bytes() == before


def test_watchlists_have_bounded_unique_ids_and_symbol_counts(store):
    valid = {"id": "primary", "name": "Наблюдение", "symbols": ["BTC"]}
    for lists in (
        [valid] * 2,
        [{**valid, "symbols": ["BTC"] * 101}],
        [{**valid, "id": str(i)} for i in range(7)],
        [{**valid, "token": "hidden"}],
    ):
        with pytest.raises(ValueError):
            store.save("default", {"watchlists": lists})
    assert not store.path.exists()


def test_export_import_roundtrip_uses_local_revision_and_preserves_no_execution_fields(store):
    store.save("default", {"selected_symbol": "SOL", "chart": {"table_expanded": True}})
    exported = store.export_json()
    document = json.loads(exported)
    document["revision"] = 9999
    restored = store.import_json(json.dumps(document), expected_revision=1)
    assert restored["revision"] == 2 and active(restored)["selected_symbol"] == "SOL"
    assert active(restored)["chart"]["table_expanded"]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d.update(version=999),
        lambda d: d.update(token="forbidden"),
        lambda d: d.update(active_id="missing"),
        lambda d: d.update(workspaces=[]),
        lambda d: d["workspaces"].append(copy.deepcopy(d["workspaces"][0])),
        lambda d: d["workspaces"][0].update(api_secret="forbidden"),
        lambda d: d["workspaces"][0]["filters"].update(risk="forbidden"),
    ],
)
def test_import_rejects_unknown_versions_secrets_and_broken_references(store, mutation):
    store.save("default", {"name": "Сохранённое"})
    before = store.path.read_bytes()
    document = json.loads(store.export_json())
    mutation(document)
    with pytest.raises(ValueError):
        store.import_json(json.dumps(document))
    assert store.path.read_bytes() == before


def test_import_rejects_oversized_and_invalid_json_without_reset(store):
    for source in ("[", "x" * 262_145, None):
        with pytest.raises(ValueError):
            store.import_json(source)
    assert not store.path.exists()


def test_corrupt_saved_file_is_preserved_instead_of_silently_replaced(store):
    store.path.write_text('{"broken":', encoding="utf-8")
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="повреждён"):
        store.snapshot()
    with pytest.raises(ValueError):
        store.create("Новый")
    assert store.path.read_bytes() == before


def test_concurrent_store_instances_cannot_both_commit_the_same_revision(store):
    stores = [WorkspaceStore(store.path, store.allowed_symbols) for _ in range(6)]

    def save(index):
        try:
            stores[index].save("default", {"name": f"Окно {index}"}, expected_revision=0)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=6) as executor:
        result = list(executor.map(save, range(6)))
    assert result.count(True) == 1
    assert store.snapshot()["revision"] == 1
