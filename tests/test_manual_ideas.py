"""Synthetic manual-only suggestions: expiry, isolation and bounded storage."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from walt_breakout.manual_ideas import ManualIdeaBook
from walt_breakout.models import Signal, dec


class Clock:
    def __init__(self, now=1_000_000):
        self.now = now

    def __call__(self):
        return self.now


def signal(clock, *, symbol="ETH", side="long", interval="1m", quality=58, age=0):
    return Signal(
        symbol,
        side,
        interval,
        clock.now - age,
        dec("100"),
        dec("98") if side == "long" else dec("102"),
        dec("106") if side == "long" else dec("94"),
        dec("99"),
        dec("1"),
        strategy="breakout",
        quality=quality,
        manual_only=True,
        explanation=("Ранний пробой", "Второе подтверждение отсутствует"),
    )


def test_only_manual_ideas_enter_book_and_get_private_signal_copy():
    clock = Clock()
    book = ManualIdeaBook(clock_ms=clock)
    original = signal(clock)
    with pytest.raises(ValueError, match="ручным"):
        book.offer(replace(original, manual_only=False))
    with pytest.raises(ValueError):
        book.offer(replace(original, manual_only=1))
    public = book.offer(original)
    assert public["manual_only"] is True
    assert public["reference"] == "100"
    assert public["stop"] == "98" and public["target"] == "106"
    assert public["explanation"] == list(original.explanation)
    restored = book.get(public["id"])
    assert restored == original and restored is not original
    assert restored.manual_only is True
    assert not hasattr(book, "execute") and not hasattr(book, "call")


@pytest.mark.parametrize("side", ["long", "short"])
def test_both_sides_have_valid_brackets_and_positive_prices(side):
    clock = Clock()
    book = ManualIdeaBook(clock)
    item = book.offer(signal(clock, side=side))
    assert book.get(item["id"]).side == side


@pytest.mark.parametrize(
    "change",
    [
        {"reference": "NaN"},
        {"stop": "Infinity"},
        {"target": "-Infinity"},
        {"reference": "0"},
        {"stop": "101"},
        {"target": "99"},
        {"atr": "0"},
        {"level": "-1"},
        {"quality": -1},
        {"quality": 101},
        {"quality": True},
        {"quality": 58.5},
        {"side": "LONG"},
        {"interval": "1s"},
        {"symbol": "ETH <script>"},
        {"strategy": "arbitrary<script>"},
        {"explanation": (object(),)},
        {"explanation": ["x" * 501]},
    ],
)
def test_invalid_signal_is_rejected_without_adding_any_idea(change):
    clock = Clock()
    book = ManualIdeaBook(clock)
    with pytest.raises(ValueError):
        book.offer(replace(signal(clock), **change))
    assert book.list() == []


@pytest.mark.parametrize("age", [-1, -1000, 90_001])
def test_future_and_older_than_ninety_seconds_are_rejected(age):
    clock = Clock()
    book = ManualIdeaBook(clock)
    with pytest.raises(ValueError):
        book.offer(signal(clock, interval="5m", age=age))
    assert book.list() == []


@pytest.mark.parametrize(
    "interval,age,expected_remaining",
    [
        ("1m", 0, 60_000),
        ("1m", 10_000, 50_000),
        ("5m", 0, 60_000),
        ("5m", 10_000, 60_000),
        ("5m", 40_000, 50_000),
    ],
)
def test_ttl_is_limited_by_receipt_and_bar_horizon(interval, age, expected_remaining):
    clock = Clock()
    book = ManualIdeaBook(clock)
    item = book.offer(signal(clock, interval=interval, age=age))
    assert item["expires_ms"] == clock.now + expected_remaining
    clock.now = item["expires_ms"] - 1
    assert book.get(item["id"]).manual_only
    clock.now += 1
    assert book.list() == []
    with pytest.raises(ValueError, match="устарела"):
        book.get(item["id"])


def test_reoffering_same_bar_keeps_opaque_id_and_original_expiry():
    clock = Clock()
    book = ManualIdeaBook(clock)
    original = signal(clock, interval="5m")
    first = book.offer(original)
    clock.now += 20_000
    updated = book.offer(replace(original, quality=74, explanation=("Обновлено пояснение",)))
    assert updated["id"] == first["id"]
    assert updated["expires_ms"] == first["expires_ms"]
    assert updated["quality"] == 74
    assert len(book.list()) == 1
    clock.now = first["expires_ms"] + 1  # Still within90s hard bar age.
    with pytest.raises(ValueError, match="истекла"):
        book.offer(original)
    assert book.list() == []


def test_dismissed_idea_does_not_resurrect_from_duplicate_event():
    clock = Clock()
    book = ManualIdeaBook(clock)
    original = signal(clock, interval="5m")
    item = book.offer(original)
    book.discard(item["id"])
    book.discard("unknown")
    assert book.list() == []
    with pytest.raises(ValueError):
        book.get(item["id"])
    with pytest.raises(ValueError, match="отклонена"):
        book.offer(original)


def test_list_orders_by_quality_then_latest_bar_and_defaults_to_three():
    clock = Clock()
    book = ManualIdeaBook(clock)
    book.offer(signal(clock, symbol="BTC", quality=55, age=2000))
    book.offer(signal(clock, symbol="ETH", quality=80, age=1000))
    book.offer(signal(clock, symbol="SOL", quality=80, age=500))
    book.offer(signal(clock, symbol="HYPE", quality=90, age=3000))
    assert [r["symbol"] for r in book.list()] == ["HYPE", "SOL", "ETH"]
    assert len(book.list(limit=20)) == 4
    assert book.list(limit=0) == []


def test_book_and_expired_cleanup_stay_bounded_without_account_or_file_state():
    clock = Clock()
    book = ManualIdeaBook(clock, max_items=2)
    ids = []
    for i in range(100):
        ids.append(book.offer(signal(clock, symbol=f"SYNTHETIC{i}"))["id"])
    assert len(book._ideas) == len(book._keys) == 2
    assert len(book.list(limit=100)) == 2
    assert ids[-1] != ids[-2] and "SYNTHETIC" not in ids[-1]
    with pytest.raises(ValueError):
        book.get(ids[0])
    clock.now += 90_001
    assert book.list() == []
    assert book._ideas == book._keys == {}


def test_returned_public_values_and_input_list_cannot_mutate_private_idea():
    clock = Clock()
    book = ManualIdeaBook(clock)
    explanation = ["Исходное пояснение"]
    original = replace(signal(clock), explanation=explanation)
    offered = book.offer(original)
    explanation.append("Поздняя мутация")
    offered["stop"] = "0"
    offered["explanation"].append("Мутация ответа")
    public = book.list()[0]
    public["explanation"].clear()
    private = book.get(offered["id"])
    assert private.stop == dec("98")
    assert private.explanation == ("Исходное пояснение",)
    assert book.list()[0]["explanation"] == ["Исходное пояснение"]


def test_concurrent_duplicate_offers_create_one_id_and_no_expiry_extension():
    clock = Clock()
    book = ManualIdeaBook(clock)
    original = signal(clock, interval="5m")
    with ThreadPoolExecutor(max_workers=8) as pool:
        offered = list(
            pool.map(lambda i: book.offer(replace(original, quality=i % 101)), range(100))
        )
    assert len({item["id"] for item in offered}) == 1
    assert len({item["expires_ms"] for item in offered}) == 1
    assert len(book.list()) == 1


def test_clear_forgets_all_handles_and_new_offer_gets_a_new_id():
    clock = Clock()
    book = ManualIdeaBook(clock)
    original = signal(clock)
    first = book.offer(original)
    book.clear()
    assert not book.list() and not book._ideas and not book._keys
    with pytest.raises(ValueError):
        book.get(first["id"])
    assert book.offer(original)["id"] != first["id"]


def test_clock_rollback_removes_now_future_ideas_instead_of_returning_them():
    clock = Clock()
    book = ManualIdeaBook(clock)
    offered = book.offer(signal(clock))
    clock.now -= 1
    assert book.list() == []
    with pytest.raises(ValueError):
        book.get(offered["id"])


@pytest.mark.parametrize(
    "kwargs",
    [{"max_items": 0}, {"max_items": True}, {"ttl_ms": 0}, {"ttl_ms": False}, {"clock_ms": 100}],
)
def test_bad_constructor_arguments_fail_closed(kwargs):
    with pytest.raises(ValueError):
        ManualIdeaBook(**kwargs)
