from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..models import BalanceSnapshot, NormalizedTx, StatementCycleMeta


@dataclass
class AdapterSyncOutput:
    adapter: str
    transactions: list[NormalizedTx] = field(default_factory=list)
    cycles: Optional[list[StatementCycleMeta]] = None
    balances: Optional[list[BalanceSnapshot]] = None
    notes: str = ""
    warnings: list[str] = field(default_factory=list)


class BaseAdapter(ABC):
    """Abstract interface for all bill/ledger data adapters."""

    name: str = ""
    default_cadence: str = "daily"  # "daily" | "weekly" | "manual"

    def __init__(self, config: dict[str, Any], root_dir: Any = None) -> None:
        self.config = config
        self.root_dir = root_dir

    @abstractmethod
    def sync(self) -> AdapterSyncOutput:
        """Fetch/parse latest records from this data source into NormalizedTx."""
        raise NotImplementedError
