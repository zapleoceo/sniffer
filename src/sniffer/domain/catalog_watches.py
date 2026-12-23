"""Personal watch filters: the public contract, narrowed to confirmed original links."""

from __future__ import annotations

from typing import Literal

from sniffer.domain.public_catalog import Filters


class WatchFilters(Filters):
    source_reference_only: Literal[True] = True
