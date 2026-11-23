from __future__ import annotations

from typing import Protocol

from ..models import Account, Position, Quote


class ExecutionAdapter(Protocol):
    """Future live implementation must reconcile account state before accepting orders.

    This interface describes application behavior, NOT Walt's undocumented wire API.
    Real implementations also need venue-native protective orders, order IDs,
    ambiguous-fill reconciliation, credentials and a separate live approval flow.
    """

    def open_position(self, account: Account, position: Position) -> dict: ...

    def close_position(
        self, account: Account, symbol: str, quote: Quote, now_ms: int, reason: str
    ) -> dict: ...
