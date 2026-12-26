"""Bounded, default-dry-run PG-1 board fact normalization; never requeues or creates listings."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from sniffer.db.engine import session_scope
from sniffer.db.repositories.listing_enrichment import ListingEnrichmentRepository
from sniffer.domain.motorbike_models import PG1_MODEL
from sniffer.domain.pg1_facts import SPEC_SOURCE, TEXT_SOURCE, pg1_patch
from sniffer.runtime.exits import class_chain, is_interrupt, reraise_if_not_ours

PAGE = 200
MAX_LIMIT = 10_000


@dataclass(slots=True)
class Report:
    seen: int = 0
    would_change: int = 0
    changed: int = 0
    stale: int = 0
    last_id: int = 0
    dry_run: bool = True
    # Only when inspecting one ID: safe, controlled planned facts, never the seller text.
    target_confirmed: bool | None = None
    planned_model: str | None = None
    planned_engine_cc: int | None = None
    planned_engine_cc_source: str | None = None


def _positive(value: str) -> int:
    number = int(value)
    if number <= 0 or number > 2**63 - 1:
        raise argparse.ArgumentTypeError("positive ID required")
    return number


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--listing-id", type=_positive)
    target.add_argument(
        "--all", action="store_true", help="bounded scan of active board candidates"
    )
    parser.add_argument("--after-id", type=_positive, default=0)
    parser.add_argument("--limit", type=_positive, default=1000)
    parser.add_argument("--apply", action="store_true", help="commit attribute-only CAS patches")
    args = parser.parse_args(list(argv))
    if args.limit > MAX_LIMIT or (args.listing_id is not None and args.after_id):
        parser.error("invalid limit or cursor for a single listing")
    return args


async def run(args: argparse.Namespace) -> Report:
    result = Report(last_id=args.after_id, dry_run=not args.apply)
    remaining = 1 if args.listing_id is not None else args.limit
    while remaining:
        async with session_scope() as session:
            repo = ListingEnrichmentRepository(session)
            rows = await repo.pg1_page(
                after_id=result.last_id, limit=min(PAGE, remaining), listing_id=args.listing_id
            )
            if not rows:
                return result
            for row in rows:
                assert row.id is not None and row.id > result.last_id
                result.last_id = row.id
                result.seen += 1
                patch = pg1_patch(row)
                if args.listing_id is not None:
                    result.target_confirmed = "pg1.not_confirmed" not in patch.outcomes
                    facts = patch.applied_to(row).attributes
                    cc, source = facts.get("engine_cc"), facts.get("engine_cc_source")
                    if result.target_confirmed:
                        result.planned_model = (
                            PG1_MODEL if facts.get("model") == PG1_MODEL else None
                        )
                        result.planned_engine_cc = (
                            cc if type(cc) is int and 1 <= cc <= 10_000 else None
                        )
                        result.planned_engine_cc_source = (
                            source if source in (SPEC_SOURCE, TEXT_SOURCE) else None
                        )
                if patch.is_empty:
                    continue
                result.would_change += 1
                if args.apply:
                    if await repo.apply_pg1(row, patch):
                        result.changed += 1
                    else:
                        result.stale += 1
            if args.apply:
                await session.commit()
            remaining -= len(rows)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parse(sys.argv[1:] if argv is None else argv)
        report = asyncio.run(run(args))
    except BaseException as err:
        reraise_if_not_ours(err)
        # Do not print seller text, SQL parameters or credentials. A failed commit is not success.
        sys.stderr.write(f"normalization not confirmed: {class_chain(err)}\n")
        return 5 if is_interrupt(err) else 1
    sys.stdout.write(json.dumps(asdict(report), sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
