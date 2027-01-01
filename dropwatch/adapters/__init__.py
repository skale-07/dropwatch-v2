"""Adapter registry.

Adding a repository is a configuration change plus, when its format is new,
one small adapter registered here.
"""

from __future__ import annotations

from ..config import SourceConfig
from .applyguy import ApplyGuyAdapter
from .base import Adapter, AdapterError, ParseResult
from .faang_tracker import FaangTrackerAdapter
from .simplify import SimplifyAdapter, apply_enrichment
from .speedyapply import SpeedyApplyAdapter
from .tables import DreamworkAdapter, HeadcountAdapter, StartupsAdapter, SuryaAdapter
from .vansh import VanshAdapter
from .zshah import ZshahAdapter

ADAPTERS: dict[str, type[Adapter]] = {
    cls.key: cls
    for cls in (
        SimplifyAdapter,
        VanshAdapter,
        SpeedyApplyAdapter,
        FaangTrackerAdapter,
        ZshahAdapter,
        ApplyGuyAdapter,
        DreamworkAdapter,
        HeadcountAdapter,
        SuryaAdapter,
        StartupsAdapter,
    )
}


def get_adapter(source: SourceConfig) -> Adapter:
    """Instantiate the adapter a source configuration names."""
    try:
        cls = ADAPTERS[source.adapter]
    except KeyError:
        raise AdapterError(
            f"source {source.id!r}: unknown adapter {source.adapter!r}; "
            f"known adapters: {', '.join(sorted(ADAPTERS))}"
        ) from None
    return cls(source)


__all__ = [
    "ADAPTERS",
    "Adapter",
    "AdapterError",
    "ParseResult",
    "apply_enrichment",
    "get_adapter",
]
