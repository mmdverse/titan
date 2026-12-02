from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

import pandas as pd


@dataclass(frozen=True, slots=True)
class StrategyMetadata:
    name: str
    version: str
    description: str
    compatible_regimes: tuple[str, ...]
    default_parameters: dict[str, Any]
    source_reference: str | None = None
    research_only: bool = False


@dataclass(frozen=True, slots=True)
class SignalIntent:
    direction: str
    strength: float
    reference_price: float
    stop_distance: float
    target_r_multiples: tuple[float, ...]
    invalidation: str
    reasons: dict[str, Any] = field(default_factory=dict)
    valid_for_bars: int = 1


class Strategy(ABC):
    metadata: ClassVar[StrategyMetadata]

    def __init__(self, parameters: dict[str, Any] | None = None):
        self.parameters = {**self.metadata.default_parameters, **(parameters or {})}

    @abstractmethod
    def prepare(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Add causal features to a copy of the input frame."""

    @abstractmethod
    def generate(
        self,
        frame: pd.DataFrame,
        index: int,
        direction: str,
        context: dict[str, Any] | None = None,
    ) -> SignalIntent | None:
        """Generate an intent at bar close. ``index`` is the signal bar, not the entry bar."""

    def validate_parameters(self) -> None:
        return None


_REGISTRY: dict[str, type[Strategy]] = {}


def register_strategy(strategy_class: type[Strategy]) -> type[Strategy]:
    name = strategy_class.metadata.name
    if name in _REGISTRY:
        raise ValueError(f"strategy already registered: {name}")
    _REGISTRY[name] = strategy_class
    return strategy_class


def get_strategy(name: str, parameters: dict[str, Any] | None = None) -> Strategy:
    if name not in _REGISTRY:
        raise KeyError(f"unknown strategy: {name}")
    return _REGISTRY[name](parameters)


def list_strategies(*, include_research_only: bool = True) -> list[StrategyMetadata]:
    values = [item.metadata for item in _REGISTRY.values()]
    if not include_research_only:
        values = [item for item in values if not item.research_only]
    return sorted(values, key=lambda item: item.name)


def strategy_catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": item.name,
            "version": item.version,
            "description": item.description,
            "compatible_regimes": list(item.compatible_regimes),
            "default_parameters": item.default_parameters,
            "source_reference": item.source_reference,
            "research_only": item.research_only,
        }
        for item in list_strategies()
    ]


__all__ = [
    "SignalIntent",
    "Strategy",
    "StrategyMetadata",
    "get_strategy",
    "list_strategies",
    "register_strategy",
    "strategy_catalog",
]
