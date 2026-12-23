"""Правка накопленных цен, которые оказались чужими суммами.

    python -m sniffer.worker.price_roles            # сухой прогон: числа и примеры
    python -m sniffer.worker.price_roles --apply    # исполнить

По умолчанию НИЧЕГО не пишет. Берутся активные карточки архива Telegram, у которых сам
текст объявления называет лежащую в базе сумму расходом, ценой нового, взносом, прежней
ценой или слагаемым шапки бота и нигде — ценой (`pipeline/correct_price.py`). В колонку
идёт доказанная текстом цена, а если её нет — «неизвестно». Исходный текст не меняется;
прежняя цена и причина — в `listing_cleanup_events` (action `price_role`).

**Старые карточки никому не уходят.** `id` и `posted_at` не меняются. Карточки моложе
срока слежения пропускаются (`too_fresh`): подписка бота могла их ещё не просмотреть, а
старше этого срока она не шлёт (`matching.worth_sending`). Личным рассылкам MCP ссылка
записывается как уже отправленная.

Повтор безопасен: у исправленной карточки править нечего. В отчёте — номера, ссылки и
суммы, без текстов объявлений.

Коды: 0 — сделано (или сухой прогон); 1 — сбой; 2 — аргументы; 5 — прервано.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sniffer.db.engine import session_scope
from sniffer.db.repositories.price_correction import PriceCorrectionRepository
from sniffer.domain.listing_patch import ListingWithText
from sniffer.domain.records import Listing
from sniffer.matching.rules import MONITOR_MAX_AGE
from sniffer.pipeline.correct_price import Correction, correct_price
from sniffer.runtime.exits import class_chain, is_interrupt, reraise_if_not_ours

EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 5
SOURCE = "telegram_archive"
PAGE = 200

Page = Callable[[int], Awaitable[list[ListingWithText]]]
Write = Callable[[Listing, Correction], Awaitable[bool]]


@dataclass(slots=True)
class Report:
    apply: bool = False
    samples: int = 10
    counts: Counter[str] = field(default_factory=Counter)
    roles: Counter[str] = field(default_factory=Counter)
    examples: list[dict[str, Any]] = field(default_factory=list)

    def planned(self, listing: Listing, correction: Correction) -> None:
        (outcome,) = correction.patch.outcomes
        self.counts["to_correct"] += 1
        self.counts[outcome.partition(".")[2]] += 1
        self.roles[correction.role] += 1
        if len(self.examples) < self.samples:
            after = correction.patch.columns["price_amount"]
            self.examples.append(
                {
                    "listing_id": listing.id,
                    "url": listing.tg_link,
                    "role": correction.role,
                    "before": str(listing.price_amount),
                    "after": str(after) if after is not None else None,
                }
            )

    def render(self) -> str:
        body = {
            "mode": "apply" if self.apply else "dry-run",
            "counts": dict(sorted(self.counts.items())),
            "roles": dict(self.roles.most_common()),
            "samples": self.examples,
        }
        return json.dumps(body, ensure_ascii=False, indent=2) + "\n"


async def _page(after_id: int) -> list[ListingWithText]:
    async with session_scope() as session:
        return await PriceCorrectionRepository(session).page(SOURCE, after_id=after_id, limit=PAGE)


async def _write(listing: Listing, correction: Correction) -> bool:
    async with session_scope() as session:
        done = await PriceCorrectionRepository(session).correct(
            listing, correction.patch, correction.role
        )
        await session.commit()
    return done


async def run(
    report: Report, *, now: datetime | None = None, page: Page = _page, write: Write = _write
) -> None:
    """Обойти карточки по возрастанию id; писать — только при `report.apply`."""
    fresh_after = (now or datetime.now(UTC)) - MONITOR_MAX_AGE
    cursor = 0
    while rows := await page(cursor):
        for item in rows:
            await _one(item, report, fresh_after=fresh_after, write=write)
        last = rows[-1].listing.id
        if last is None or last <= cursor:
            raise RuntimeError("страница не сдвинула курсор")
        cursor = last


async def _one(
    item: ListingWithText, report: Report, *, fresh_after: datetime, write: Write
) -> None:
    listing = item.listing
    report.counts["checked"] += 1
    if item.text is None:
        report.counts["no_text"] += 1
        return
    correction = correct_price(listing, item.text)
    if correction is None:
        return
    if listing.posted_at >= fresh_after:
        report.counts["too_fresh"] += 1
        return
    report.planned(listing, correction)
    if report.apply:
        written = await write(listing, correction)
        report.counts["written" if written else "changed_since_read"] += 1


def parse(argv: Sequence[str]) -> argparse.Namespace:
    # Без сокращений: `--app` не должно становиться боевым прогоном.
    parser = argparse.ArgumentParser(prog="price_roles", allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="исполнить (иначе сухой прогон)")
    parser.add_argument("--samples", type=int, default=10, help="примеров в отчёте, 0..1000")
    args = parser.parse_args(list(argv))
    if not 0 <= args.samples <= 1000:
        parser.error("--samples: от 0 до 1000")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    report = Report()
    try:
        args = parse(sys.argv[1:] if argv is None else argv)
        report.apply, report.samples = args.apply, args.samples
        asyncio.run(run(report))
        sys.stdout.write(report.render())
        return EXIT_OK
    except BaseException as err:
        # `SystemExit` argparse несёт код 2 (EXIT_USAGE) сам.
        reraise_if_not_ours(err)
        interrupted = is_interrupt(err)
        what = "прервано" if interrupted else f"сбой: {class_chain(err)}"
        sys.stderr.write(f"{what}; уже записанное остаётся, повтор безопасен\n")
        return EXIT_INTERRUPTED if interrupted else EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
