"""One catalog for selectable closed-candle strategies and their rule descriptions."""

from __future__ import annotations

import copy

_CATALOG = (
    {
        "id": "breakout",
        "name": "Подтверждённый пробой",
        "category": "breakout",
        "description": "Два закрытия за границей диапазона с объёмом и старшим трендом.",
        "entry_rules": [
            "Диапазон до решающих свечей",
            "Два направленных закрытия за уровнем",
            "Объём, тело, ATR и закрытый тренд 5м",
        ],
        "exit_rules": ["SL от ATR", "TP по отношению прибыли к риску", "Лимит удержания"],
        "parameters": {"lookback": 20, "volume_multiplier": "1.5", "reward_risk": "2.5"},
    },
    {
        "id": "trend_pullback",
        "name": "Откат по тренду",
        "category": "trend",
        "description": "Возврат к EMA и подтверждённое продолжение направленного движения.",
        "entry_rules": [
            "Предшествующий тренд",
            "Откат к области EMA",
            "Свеча возврата за экстремум отката и тренд 5м",
        ],
        "exit_rules": ["SL за откатом с ATR-буфером", "TP по риску", "Лимит удержания"],
        "parameters": {"ema_fast": 5, "ema_slow": 12, "stop_atr": "1.5"},
    },
    {
        "id": "range_reversal",
        "name": "Возврат от границы",
        "category": "reversal",
        "description": "Отбой от диапазона с экстремальным импульсом и второй свечой возврата.",
        "entry_rules": [
            "Боковой режим на рабочем и 5м",
            "Отбой от границы",
            "Подтверждение следующей закрытой свечой",
        ],
        "exit_rules": [
            "SL за границей",
            "TP ограничен противоположной границей",
            "Лимит удержания",
        ],
        "parameters": {"lookback": 20, "atr_period": 14},
    },
    {
        "id": "adaptive",
        "name": "Адаптивный выбор",
        "category": "adaptive",
        "description": "Дерево правил выбирает пробой, откат или возврат по структуре рынка.",
        "entry_rules": [
            "Режим определён до решающих свечей",
            "В диапазоне возврат или пробой",
            "В тренде пробой или откат; без сценария ожидание",
        ],
        "exit_rules": ["Защита выбранной стратегии", "Общие лимиты риска", "Лимит удержания"],
        "parameters": {"lookback": 20, "ema_fast": 5, "ema_slow": 12},
    },
    {
        "id": "donchian_breakout",
        "name": "Пробой канала Donchian",
        "category": "breakout",
        "description": "Новое закрытие за экстремумом канала с подтверждением старшего тренда.",
        "entry_rules": [
            "Канал максимумов и минимумов прошлых свечей",
            "Первое пересечение границы закрытием с ATR-буфером",
            "Усиленный объём, направленное тело и тренд 5м",
        ],
        "exit_rules": ["SL не ближе ATR и за границей канала", "TP по риску", "Лимит удержания"],
        "parameters": {"lookback": 20, "buffer_atr": "0.1", "volume_multiplier": "1.5"},
    },
    {
        "id": "volatility_squeeze",
        "name": "Выход из сжатия волатильности",
        "category": "breakout",
        "description": "Выход из узких полос Боллинджера, рассчитанных до пробойной свечи.",
        "entry_rules": [
            "Полосы среднего ±2 стандартных отклонения",
            "Узкая ширина в ATR",
            "Закрытие вне полосы и диапазона; объём и тренд 5м",
        ],
        "exit_rules": ["SL на ATR-дистанции", "TP по риску", "Лимит удержания"],
        "parameters": {"lookback": 20, "atr_period": 14, "band_deviations": 2},
    },
    {
        "id": "ema_crossover",
        "name": "Пересечение EMA с подтверждением",
        "category": "trend",
        "description": "Свежее пересечение EMA с телом свечи и старшим движением.",
        "entry_rules": [
            "До решающей свечи EMA ещё не пересекались в эту сторону",
            "Текущее пересечение и закрытие за быстрой EMA",
            "Объём, ATR и направление закрытого 5м",
        ],
        "exit_rules": ["SL от ATR", "TP по риску", "Лимит удержания"],
        "parameters": {"ema_fast": 5, "ema_slow": 12, "min_body_fraction": "0.5"},
    },
    {
        "id": "vwap_reclaim",
        "name": "Возврат за скользящий VWAP",
        "category": "trend",
        "description": "Цена возвращается за среднюю типичную цену, взвешенную объёмом окна.",
        "entry_rules": [
            "VWAP по предыдущим свечам окна, не сессии",
            "Откат через VWAP и направленный возврат",
            "Тренд 5м, объём и ограничение удалённости от средней",
        ],
        "exit_rules": ["SL за откатом и ATR", "TP по риску", "Лимит удержания"],
        "parameters": {"lookback": 20, "buffer_atr": "0.1", "max_extension_atr": "1.5"},
    },
    {
        "id": "momentum_continuation",
        "name": "Импульсное продолжение",
        "category": "trend",
        "description": "Последовательные направленные закрытия с расширением и объёмом.",
        "entry_rules": [
            "Три последовательных повышения или понижения закрытия",
            "Текущая свеча преодолевает экстремум предыдущей",
            "Объём, тренд 5м и контроль чрезмерного удаления от EMA",
        ],
        "exit_rules": ["SL за предыдущей свечой и ATR", "TP по риску", "Лимит удержания"],
        "parameters": {"momentum_bars": 3, "volume_multiplier": "1.5", "stop_atr": "1.5"},
    },
    {
        "id": "failed_breakout",
        "name": "Возврат после ложного пробоя",
        "category": "reversal",
        "description": "Закрытие возвращается внутрь диапазона после направленного выхода.",
        "entry_rules": [
            "Первая свеча вышла из предшествующего диапазона",
            "Следующая закрылась обратно внутри с разворотным телом",
            "Объём и отсутствие сильного встречного тренда 5м",
        ],
        "exit_rules": ["SL за экстремумом ложного пробоя", "TP по риску", "Лимит удержания"],
        "parameters": {"lookback": 20, "buffer_atr": "0.1", "volume_multiplier": "1.5"},
    },
)

_CATALOG = (
    *_CATALOG,
    {
        "id": "auto_adaptive",
        "name": "Адаптивный отбор",
        "category": "adaptive",
        "description": "Исходный сценарий по закрытому режиму рынка; возможен отказ от входа.",
        "entry_rules": [
            "Девять исходных сценариев без изменения их правил",
            "Режим по прошлым свечам, закрытый 5м и контроль всплеска ATR",
            "Один голос от семейства; качество от 65, разрыв противоположных направлений от 10",
        ],
        "exit_rules": [
            "Исходные SL/TP сценария",
            "Общая проверка риска и издержек",
            "Лимит удержания",
        ],
        "parameters": {"min_quality": 65, "minimum_direction_gap": 10, "atr_spike_multiplier": 3},
    },
)
STRATEGY_MODES = tuple(row["id"] for row in _CATALOG)
EXTRA_STRATEGY_MODES = tuple(mode for mode in STRATEGY_MODES[4:] if mode != "auto_adaptive")


def get_strategy_catalog():
    return [
        {
            **copy.deepcopy(row),
            "timeframes": ["1m", "5m"],
            "sides": ["long", "short"],
            "requires_closed_5m": True,
            "auto_supported": True,
            "quality_note": "Оценка условий не является вероятностью прибыли.",
            "warning": "Доходность на реальном рынке не установлена.",
        }
        for row in _CATALOG
    ]


def strategy_description(mode):
    for row in _CATALOG:
        if row["id"] == mode:
            return copy.deepcopy(row)
    raise ValueError("Неизвестная стратегия")
