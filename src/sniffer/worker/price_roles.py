"""Правка накопленных цен, которые оказались чужими суммами.

    python -m sniffer.worker.price_roles                          # сухой прогон
    python -m sniffer.worker.price_roles --apply --ids 17:ab…,…   # исполнить одобренное

Сухой прогон ничего не пишет: он печатает КАЖДУЮ карточку, чью лежащую цену сам текст
называет расходом, ценой нового, взносом или слагаемым шапки бота, и каждую карточку продажи
без цены или с невозможной ценой, если текст называет настоящую
(`pipeline/correct_price.py`), — было, станет, причина и строка `approve`.

**Пишется только названное.** `--apply` требует `--ids` — строки `approve` из сухого
прогона, просмотренные человеком. В строке отпечаток правки: сменились цена, текст,
время публикации или сам вывод — карточка пропускается и видна в отчёте (`changed`). То же
сверяет сама запись: перепост между чтением и UPDATE правку отменяет. Повтор пишет ноль строк.

**Старые карточки никому не уходят.** `id` и `posted_at` не меняются. Карточки моложе
срока слежения пропускаются (`too_fresh`): подписка бота могла их ещё не просмотреть, а
старше этого срока она не шлёт (`matching.worth_sending`). Мониторы MCP пропускают
карточку по отметке в `listing_cleanup_events` — там же прежняя цена и причина.

В отчёте номера, ссылки, суммы и запись цены с парой слов вокруг (`evidence`), без контактов.

Коды: 0 — сделано (или сухой прогон); 1 — сбой; 2 — аргументы; 5 — прервано.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sniffer.db.engine import session_scope
from sniffer.db.repositories.price_correction import PriceCorrectionRepository
from sniffer.domain import price_roles as roles
from sniffer.domain.listing_patch import ListingWithText
from sniffer.matching.rules import MONITOR_MAX_AGE
from sniffer.pipeline.correct_price import (
    MISSING,
    OUT_OF_BOUNDS,
    Correction,
    approval,
    correct_price,
)
from sniffer.runtime.exits import class_chain, is_interrupt, reraise_if_not_ours

EXIT_OK, EXIT_FAILURE, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 5
SOURCE = "telegram_archive"
PAGE = 200
REASONS = {
    roles.SPEND: "потрачено на ремонт и обслуживание",
    roles.NEW_PRICE: "цена нового или покупки",
    roles.OLD_PRICE: "прежняя цена",
    roles.DISCOUNT: "размер скидки",
    roles.INSTALMENT: "взнос рассрочки",
    roles.ACCESSORY: "цена вещи к предмету",
    roles.INCOME: "доход от сдачи",
    roles.BOT_SUM: "слагаемое шапки бота",
    roles.BOT_ECHO: "шапка бота повторила чужую сумму",
    roles.BOT_AREA: "площадь, принятая ботом за деньги",
    roles.BOT_ODD: "шапка бота назвала не ту сумму, что текст",
    MISSING: "цены не было, а в тексте она есть",
    OUT_OF_BOUNDS: "за такую сумму это не продают",
}
_APPROVAL_RE = re.compile(r"([1-9]\d{0,17}):[0-9a-f]{12}")

Page = Callable[[int], Awaitable[list[ListingWithText]]]
One = Callable[[int], Awaitable[ListingWithText | None]]
Write = Callable[[ListingWithText, Correction], Awaitable[bool]]


@dataclass(slots=True)
class Report:
    mode: str = "dry-run"
    counts: Counter[str] = field(default_factory=Counter)
    rows: list[dict[str, Any]] = field(default_factory=list)

    def add(self, status: str, **facts: Any) -> None:
        self.counts[status] += 1
        self.rows.append({"status": status, **facts})

    def render(self) -> str:
        """Одна карточка — одна строка: список читают глазами перед `--apply`."""
        head = {"mode": self.mode, "counts": dict(sorted(self.counts.items()))}
        lines = [json.dumps(row, ensure_ascii=False) for row in (head, *self.rows)]
        return "\n".join(lines) + "\n"


def _facts(item: ListingWithText, text: str, correction: Correction) -> dict[str, Any]:
    before, after = item.listing.price_amount, correction.patch.columns["price_amount"]
    return {
        "listing_id": item.listing.id,
        "url": item.listing.tg_link,
        "category": item.listing.category,
        "before": f"{before:.0f}" if before is not None else "неизвестно",
        "after": f"{after:.0f}" if after is not None else "неизвестно",
        "evidence": correction.evidence[:160],
        "reason": REASONS[correction.role],
        "approve": approval(item.listing, text, correction),
    }


async def _page(after_id: int) -> list[ListingWithText]:
    async with session_scope() as session:
        return await PriceCorrectionRepository(session).page(SOURCE, after_id=after_id, limit=PAGE)


async def _one(listing_id: int) -> ListingWithText | None:
    async with session_scope() as session:
        return await PriceCorrectionRepository(session).one(SOURCE, listing_id)


async def _write(item: ListingWithText, correction: Correction) -> bool:
    async with session_scope() as session:
        done = await PriceCorrectionRepository(session).correct(
            item, correction.patch, correction.role, min_age=MONITOR_MAX_AGE
        )
        await session.commit()
    return done


async def dry_run(report: Report, *, now: datetime | None = None, page: Page = _page) -> None:
    """Обойти все карточки по возрастанию id и описать каждую правку."""
    fresh_after = (now or datetime.now(UTC)) - MONITOR_MAX_AGE
    cursor = 0
    while rows := await page(cursor):
        for item in rows:
            report.counts["checked"] += 1
            if item.text is None:
                report.counts["no_text"] += 1
                continue
            correction = correct_price(item.listing, item.text)
            if correction is None:
                continue
            fresh = item.listing.posted_at >= fresh_after
            status = "too_fresh" if fresh else "to_correct"
            report.add(status, **_facts(item, item.text, correction))
        last = rows[-1].listing.id
        if last is None or last <= cursor:
            raise RuntimeError("страница не сдвинула курсор")
        cursor = last


async def apply(
    report: Report,
    approved: Sequence[str],
    *,
    now: datetime | None = None,
    one: One = _one,
    write: Write = _write,
) -> None:
    """Записать только одобренные правки; каждая получает строку в отчёте."""
    fresh_after = (now or datetime.now(UTC)) - MONITOR_MAX_AGE
    for approve in approved:
        listing_id = int(approve.partition(":")[0])
        item = await one(listing_id)
        if item is None or item.text is None:
            report.add("not_found", listing_id=listing_id)
            continue
        correction = correct_price(item.listing, item.text)
        if correction is None:
            price = item.listing.price_amount
            now_is = f"{price:.0f}" if price is not None else "неизвестно"
            report.add("nothing_to_correct", listing_id=listing_id, price=now_is)
            continue
        facts = _facts(item, item.text, correction)
        if facts["approve"] != approve:
            report.add("changed", **facts)
        elif item.listing.posted_at >= fresh_after:
            report.add("too_fresh", **facts)
        else:
            report.add("written" if await write(item, correction) else "changed", **facts)


def _approvals(raw: str) -> list[str]:
    """Список `approve`; кривая строка или повтор id — ошибка, а не пропуск."""
    items = [item.strip() for item in raw.split(",") if item.strip()]
    ids = [match.group(1) for item in items if (match := _APPROVAL_RE.fullmatch(item))]
    if not items or len(ids) != len(items) or len(set(ids)) != len(ids):
        raise argparse.ArgumentTypeError("нужны <id>:<отпечаток> через запятую, без повторов")
    return items


def parse(argv: Sequence[str]) -> argparse.Namespace:
    # Без сокращений: `--app` не должно становиться боевым прогоном.
    parser = argparse.ArgumentParser(prog="price_roles", allow_abbrev=False)
    parser.add_argument("--apply", action="store_true", help="записать одобренное (нужен --ids)")
    parser.add_argument("--ids", type=_approvals, help="строки approve сухого прогона")
    args = parser.parse_args(list(argv))
    if args.apply != (args.ids is not None):
        parser.error("--apply и --ids указываются только вместе")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    report = Report()
    try:
        args = parse(sys.argv[1:] if argv is None else argv)
        report.mode = "apply" if args.apply else "dry-run"
        asyncio.run(apply(report, args.ids) if args.apply else dry_run(report))
        sys.stdout.write(report.render())
        return EXIT_OK
    except BaseException as err:
        # `SystemExit` argparse несёт код 2 (EXIT_USAGE) сам.
        reraise_if_not_ours(err)
        interrupted = is_interrupt(err)
        what = "прервано" if interrupted else f"сбой: {class_chain(err)}"
        # Что уже записано, видно и при сбое: без отчёта пришлось бы искать по базе.
        sys.stderr.write(f"{report.render()}{what}; записанное остаётся, повтор безопасен\n")
        return EXIT_INTERRUPTED if interrupted else EXIT_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
