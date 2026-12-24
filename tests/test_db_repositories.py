"""Репозитории на живом Postgres.

Пропускаются, пока не задан `TEST_DATABASE_URL` (см. `conftest.py`): проверять
`ON CONFLICT DO NOTHING`, `FOR UPDATE SKIP LOCKED` и `TEXT[]` не на Postgres
бессмысленно — именно эти места и ломаются, а на подделке они зелёные всегда.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from sniffer.bot.store import Client, PassportStore
from sniffer.dashboard import data
from sniffer.db import models
from sniffer.db.repositories import (
    CandidateRepository,
    ChatRepository,
    JobRepository,
    JoinLedgerRepository,
    ListingRepository,
    PassportRepository,
    RawMessageRepository,
    RejectRepository,
    UserRepository,
)
from sniffer.db.repositories.collection_sources import CollectionSourceRepository
from sniffer.db.repositories.delivery import DeliveryRepository
from sniffer.db.repositories.monitors import MonitorRepository
from sniffer.domain.passport import Budget, Category, Currency, Intent, Passport
from sniffer.domain.records import (
    Chat,
    DiscoveryCandidate,
    Listing,
    RawMessage,
    SubscriptionState,
)
from sniffer.domain.threads import MAX_LIVE_THREADS
from sniffer.pipeline.gate import GateResult
from tests.subscription_support import grant

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL не задан: живого Postgres нет",
)

# Настоящее «сейчас», а не зашитая дата. Базе нельзя подставить своё время:
# окно архива, срок подписки и свежесть сверяются с её `now()`. Зашитое
# 31.08.2026 с `until=NOW + 30 суток` истекло само 30.09.2026, и два теста
# покраснели без единой правки кода (CI молчал: пушей в те дни не было).
# Смещения от NOW остаются прежними, остальные тесты разницы не замечают.
NOW = datetime.now(UTC).replace(microsecond=0)


def _raw(msg_id: int, chat_tg_id: int = -100123) -> RawMessage:
    return RawMessage(
        chat_tg_id=chat_tg_id,
        msg_id=msg_id,
        text=f"Продам Honda Vision, 7 триеу, сообщение {msg_id}",
        text_hash=f"hash-{msg_id}",
        posted_at=NOW,
    )


# ── чаты ────────────────────────────────────────────────────────────────────


async def test_chat_add_and_read_back(db_session: AsyncSession) -> None:
    repo = ChatRepository(db_session)
    stored = await repo.add(
        Chat(tg_id=-100123, title="Нячанг байки", city="nha_trang", categories=["motorbike"])
    )
    await db_session.commit()

    assert stored.id is not None
    found = await repo.get_by_tg_id(-100123)
    assert found is not None
    assert found.categories == ["motorbike"], "TEXT[] должен вернуться списком, а не строкой"


async def test_active_chats_come_by_rank(db_session: AsyncSession) -> None:
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=1, title="плотный", city="nha_trang", search_rank=10))
    await repo.add(Chat(tg_id=2, title="редкий", city="nha_trang", search_rank=90))
    await repo.add(Chat(tg_id=3, title="выключен", city="nha_trang", is_active=False))
    await db_session.commit()

    assert [chat.tg_id for chat in await repo.list_active()] == [1, 2]


# ── безопасная очередь вступления ──────────────────────────────────────────


async def test_candidate_queue_reserves_in_priority_order_and_counts_unknown_attempts(
    db_session: AsyncSession,
) -> None:
    repo = CandidateRepository(db_session)
    await repo.push(DiscoveryCandidate(key="@later", username="later", priority=20))
    await repo.push(DiscoveryCandidate(key="@first", username="first", priority=10))
    await db_session.commit()

    first = await repo.reserve()
    await db_session.commit()
    assert first is not None and first.key == "@first"
    assert await repo.release(first.key) == 1
    await db_session.commit()

    # Освобождённый кандидат остаётся первым, но попытка хранится в БД.
    again = await repo.reserve()
    assert again is not None and again.key == "@first"
    await db_session.commit()


async def test_join_ledger_never_claims_an_eleventh_slot_in_a_rolling_day(
    db_session: AsyncSession,
) -> None:
    repo = JoinLedgerRepository(db_session)
    moments = [NOW + timedelta(hours=hour) for hour in range(0, 20, 2)]
    for moment in moments:
        assert (
            await repo.claim_slot(
                moment,
                window=timedelta(hours=24),
                maximum=10,
                next_allowed_at=moment + timedelta(hours=1),
            )
            is not None
        )
        await db_session.commit()

    assert (
        await repo.claim_slot(
            NOW + timedelta(hours=20),
            window=timedelta(hours=24),
            maximum=10,
            next_allowed_at=NOW + timedelta(hours=21),
        )
        is None
    )


async def test_sync_cursor_only_moves_forward(db_session: AsyncSession) -> None:
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=-100123, title="чат", city="nha_trang"))
    await repo.mark_synced(-100123, 500)
    await repo.mark_synced(-100123, 300)
    await db_session.commit()

    chat = await repo.get_by_tg_id(-100123)
    assert chat is not None
    assert chat.last_msg_id == 500
    assert chat.last_synced_at is not None


# ── сырьё ───────────────────────────────────────────────────────────────────


async def test_batch_insert_skips_already_seen(db_session: AsyncSession) -> None:
    """Коллектор перечитывает историю после простоя — повтор обязан быть дешёвым."""
    repo = RawMessageRepository(db_session)
    first = await repo.add_many([_raw(1), _raw(2)])
    await db_session.commit()

    again = await repo.add_many([_raw(1), _raw(2), _raw(3)])
    await db_session.commit()

    assert len(first) == 2
    assert len(again) == 1, "новым было только третье сообщение"


async def test_batch_insert_of_nothing_is_not_a_query(db_session: AsyncSession) -> None:
    assert await RawMessageRepository(db_session).add_many([]) == []


async def test_raw_message_read_by_key(db_session: AsyncSession) -> None:
    repo = RawMessageRepository(db_session)
    await repo.add_many([_raw(1)])
    await db_session.commit()

    found = await repo.get_by_key(-100123, 1)
    assert found is not None
    assert found.stage == "pending"
    assert found.gate_signals == {}
    assert await repo.get_by_key(-100123, 42) is None


async def test_stage_moves_the_message_along_the_funnel(db_session: AsyncSession) -> None:
    repo = RawMessageRepository(db_session)
    ids = await repo.add_many([_raw(1), _raw(2)])
    await repo.set_stage(ids[:1], "gated")
    await db_session.commit()

    assert len(await repo.list_by_stage("pending")) == 1
    assert len(await repo.list_by_stage("gated")) == 1


# ── карточки ────────────────────────────────────────────────────────────────


async def test_listing_survives_the_round_trip(db_session: AsyncSession) -> None:
    raw_ids = await RawMessageRepository(db_session).add_many([_raw(1)])
    stored = await ListingRepository(db_session).add(
        Listing(
            raw_message_id=raw_ids[0],
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda Vision 2021",
            summary="Автомат, документы есть",
            tg_link="https://t.me/c/100123/1",
            posted_at=NOW,
            price_amount=Decimal("7000000.00"),
            price_currency="VND",
            price_period="once",
            price_usd_month=Decimal("280.00"),
            attributes={"transmission": "auto", "year": 2021},
            confidence=0.9,
        )
    )
    await db_session.commit()

    repo = ListingRepository(db_session)
    assert stored.id is not None
    by_id = await repo.get(stored.id)
    assert by_id is not None
    assert by_id.price_amount == Decimal("7000000.00")
    assert by_id.attributes == {"transmission": "auto", "year": 2021}

    by_raw = await repo.get_by_raw_message(raw_ids[0])
    assert by_raw is not None and by_raw.id == stored.id
    assert await repo.get_by_raw_message(raw_ids[0] + 999) is None


# ── клиенты и паспорта ──────────────────────────────────────────────────────


async def test_user_is_created_once(db_session: AsyncSession) -> None:
    repo = UserRepository(db_session)
    first = await repo.get_or_create(42, username="dima")
    await db_session.commit()
    again = await repo.get_or_create(42, username="dima")
    await db_session.commit()

    assert first.id == again.id
    assert await repo.get_by_tg_id(43) is None


def _passport(budget_max: float) -> Passport:
    return Passport(
        intent=Intent.RENT,
        category=Category.APARTMENT,
        city="nha_trang",
        districts=["Vinh Hai"],
        budget=Budget(max=budget_max, currency=Currency.USD),
        raw_query="студия у моря",
    )


async def test_passport_revision_keeps_history(db_session: AsyncSession) -> None:
    """«Дорого» создаёт версию, а не переписывает прежнюю."""
    user = await UserRepository(db_session).get_or_create(42)
    assert user.id is not None

    repo = PassportRepository(db_session)
    first = await repo.save_new(user.id, _passport(400))
    second = await repo.save_revision(first, _passport(300))
    await db_session.commit()

    assert (first.version, second.version) == (1, 2)
    assert second.root == first.id, "новая версия остаётся в цепочке первой"

    kept = await repo.get(first.id)
    assert kept is not None
    assert kept.is_current is False
    assert kept.passport.budget.max == 400

    current = await repo.get_current(user.id)
    assert current is not None
    assert current.id == second.id
    assert current.passport.budget.max == 300
    assert current.passport.districts == ["Vinh Hai"]


async def test_two_parallel_revisions_do_not_share_a_version(db_engine: AsyncEngine) -> None:
    """Двойной тап по кнопке не должен дать две версии с одним номером.

    `Barrier` здесь обязателен: без него воркеры уходят в базу по очереди,
    гонка не наступает вовсе, и тест зеленеет на сломанном коде. С ним оба
    запроса стартуют одновременно — и без блокировки корня цепочки каждый
    считает следующий номер от одной и той же прежней версии, а `is_current`
    остаётся у обоих: дальше подписка и аналитика видят два «сейчас».
    """
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as setup:
        user = await UserRepository(setup).get_or_create(42)
        assert user.id is not None
        first = await PassportRepository(setup).save_new(user.id, _passport(400))
        await setup.commit()

    gate = asyncio.Barrier(2)

    async def revise(budget_max: float) -> None:
        async with sessions() as session:
            await gate.wait()
            await PassportRepository(session).save_revision(first, _passport(budget_max))
            await session.commit()

    await asyncio.gather(revise(300), revise(200))

    async with sessions() as check:
        chain = await PassportRepository(check).list_versions(first.id)

    assert [row.version for row in chain] == [1, 2, 3], "номера версий не повторяются"
    assert [row.is_current for row in chain] == [False, False, True], "актуальная — ровно одна"


async def test_events_of_the_whole_chain_come_in_order(db_session: AsyncSession) -> None:
    """Ответ клиента меняет версию — счётчик заданных вопросов продолжается."""
    user = await UserRepository(db_session).get_or_create(42)
    assert user.id is not None

    repo = PassportRepository(db_session)
    first = await repo.save_new(user.id, _passport(400))
    await repo.add_event(first.id, "question_asked", {"field": "budget.max"})
    second = await repo.save_revision(first, _passport(300))
    await repo.add_event(second.id, "user_message", {"field": "budget.max", "text": "до 300"})
    await db_session.commit()

    events = await repo.list_events(first.id)
    assert [(event.kind, event.payload.get("field")) for event in events] == [
        ("question_asked", "budget.max"),
        ("user_message", "budget.max"),
    ]


async def test_dialogue_state_is_read_back_after_a_restart(db_engine: AsyncEngine) -> None:
    """Начатый разговор переживает перезапуск процесса.

    Второй `PassportStore` со своей сессией — это и есть перезапуск бота:
    общего с первым у них только содержимое таблиц.
    """
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)

    def scope() -> AsyncSession:
        return sessions()

    client = Client(tg_user_id=42, username="dima")
    before = PassportStore(scope)
    dialogue = await before.load(client)
    dialogue = await before.start(dialogue, _passport(400))
    await before.note(dialogue, kind="question_asked", payload={"field": "budget.max"})
    assert dialogue.passport is not None

    resumed = await PassportStore(scope).load(client)

    assert resumed.passport is not None
    assert resumed.passport.id == dialogue.passport.id
    assert resumed.state.pending == "budget.max"
    assert resumed.state.asked == ("budget.max",)


async def test_active_query_is_explicit_not_whichever_was_edited_last(
    db_session: AsyncSession,
) -> None:
    user = await UserRepository(db_session).get_or_create(43)
    assert user.id is not None
    repo = PassportRepository(db_session)
    first = await repo.save_new(user.id, _passport(400))
    second = await repo.save_new(user.id, _passport(300))
    assert await repo.select(user.id, first.root)
    await repo.save_revision(second, _passport(250))
    assert await repo.select(user.id, first.root)
    await db_session.commit()

    current = await repo.get_current(user.id)
    queries = await repo.list_queries(user.id)

    assert current is not None and current.root == first.root
    assert len(queries) == 2
    assert [row.root for row in queries if row.is_active] == [first.root]


async def test_the_live_thread_list_is_capped_but_loses_nothing(
    db_session: AsyncSession,
) -> None:
    """Предел стоит в запросе. Вытесненная ветка остаётся выбираемой.

    Проверять это надо на живой базе: предел — это `LIMIT` в SQL, и обрезка
    списка в питоне прошла бы такой тест, не обрезав выборку. А «не потеряна»
    доказывается именно тем, что `select` на вытесненный корень по-прежнему
    отвечает «да»: если бы предел что-то удалял, он отвечал бы «нет».
    """
    user = await UserRepository(db_session).get_or_create(46)
    assert user.id is not None
    repo = PassportRepository(db_session)
    chains = [await repo.save_new(user.id, _passport(400 + step)) for step in range(6)]
    await db_session.commit()

    live = await repo.list_queries(user.id)

    assert len(live) == MAX_LIVE_THREADS, "в работе не больше предела"
    assert chains[0].root not in {row.root for row in live}, "вытеснена самая старая"
    assert await repo.select(user.id, chains[0].root), "вытесненная ветка выбирается"


async def test_an_awaited_new_request_survives_a_restart_and_is_spent_by_a_choice(
    db_session: AsyncSession,
) -> None:
    """`/new` живёт в базе, а выбор ветки его снимает.

    Снятие проверяется здесь, а не в диалоге, потому что делает его `select` —
    через него проходят ВСЕ переключения контекста, включая создание ветки.
    """
    user = await UserRepository(db_session).get_or_create(47)
    assert user.id is not None
    repo = PassportRepository(db_session)
    chain = await repo.save_new(user.id, _passport(400))
    await repo.await_new_request(user.id)
    await db_session.commit()

    armed = await UserRepository(db_session).get(user.id)
    assert armed is not None and armed.awaiting_new_request, "флаг прочитан из базы"

    assert await repo.select(user.id, chain.root)
    await db_session.commit()
    disarmed = await UserRepository(db_session).get(user.id)
    assert disarmed is not None and not disarmed.awaiting_new_request


async def test_cannot_select_another_users_query(db_session: AsyncSession) -> None:
    mine = await UserRepository(db_session).get_or_create(44)
    stranger = await UserRepository(db_session).get_or_create(45)
    assert mine.id is not None and stranger.id is not None
    foreign = await PassportRepository(db_session).save_new(stranger.id, _passport(400))

    assert not await PassportRepository(db_session).select(mine.id, foreign.root)


# ── очередь ─────────────────────────────────────────────────────────────────


async def test_taken_job_counts_the_attempt(db_session: AsyncSession) -> None:
    repo = JobRepository(db_session)
    await repo.enqueue("extract", {"raw_id": 1})
    await db_session.commit()

    job = await repo.take()
    await db_session.commit()
    assert job is not None
    assert (job.kind, job.payload, job.attempts) == ("extract", {"raw_id": 1}, 1)

    assert await repo.take() is None, "взятая задача не выдаётся второй раз"


async def test_job_from_the_future_waits(db_session: AsyncSession) -> None:
    repo = JobRepository(db_session)
    await repo.enqueue("later", run_after=datetime.now(UTC) + timedelta(hours=1))
    await db_session.commit()

    assert await repo.take() is None


async def test_take_filters_by_kind(db_session: AsyncSession) -> None:
    repo = JobRepository(db_session)
    await repo.enqueue("extract")
    await repo.enqueue("notify")
    await db_session.commit()

    job = await repo.take(kinds=["notify"])
    assert job is not None and job.kind == "notify"


async def test_failed_job_returns_to_the_queue_later(db_session: AsyncSession) -> None:
    repo = JobRepository(db_session)
    job_id = await repo.enqueue("extract")
    await db_session.commit()

    await repo.take()
    await repo.fail(job_id, "брокер не ответил", retry_in=timedelta(minutes=5))
    await db_session.commit()
    assert await repo.take() is None, "повтор назначен на потом"

    await repo.fail(job_id, "и во второй раз", retry_in=None)
    await db_session.commit()
    assert await repo.take() is None, "похороненная задача не воскресает"


async def test_finished_job_leaves_the_queue(db_session: AsyncSession) -> None:
    repo = JobRepository(db_session)
    job_id = await repo.enqueue("extract")
    await db_session.commit()

    await repo.take()
    await repo.finish(job_id)
    await db_session.commit()

    assert await repo.take() is None


async def test_two_workers_take_different_jobs(db_engine: AsyncEngine) -> None:
    """Ради этого очередь и живёт в Postgres (architecture.md, раздел 3).

    Второй воркер не ждёт освобождения строки, а пропускает её и берёт
    следующую — иначе четыре процесса выстроились бы в очередь за одной
    задачей.
    """
    sessions = async_sessionmaker(db_engine, expire_on_commit=False)
    async with sessions() as setup:
        await JobRepository(setup).enqueue("extract", {"n": 1})
        await JobRepository(setup).enqueue("extract", {"n": 2})
        await setup.commit()

    # Транзакция первого воркера намеренно не закрыта, пока второй берёт своё.
    async with sessions() as first, sessions() as second:
        taken_first = await JobRepository(first).take()
        taken_second = await JobRepository(second).take()
        await first.commit()
        await second.commit()

    assert taken_first is not None and taken_second is not None
    assert taken_first.id != taken_second.id


# ── снимок наполнения для страницы «База» ───────────────────────────────────


async def test_registry_snapshot_shows_disabled_chats_too(db_session: AsyncSession) -> None:
    """`list_all` отвечает «что накоплено», а не «где искать сейчас».

    Выключенный чат из `list_active` исчезает по делу — искать в нём незачем.
    Но на странице наполнения его отсутствие читалось бы как «мы туда не
    вступали», то есть ровно наоборот.
    """
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=-100901, title="живой", city="nha_trang"))
    await repo.add(Chat(tg_id=-100902, title="выключенный", city="nha_trang", is_active=False))
    await db_session.commit()

    everything = {chat.tg_id for chat in await repo.list_all()}

    assert everything == {-100901, -100902}
    assert {chat.tg_id for chat in await repo.list_active()} == {-100901}


async def test_harvest_counts_are_one_query_per_page_not_per_chat(
    db_session: AsyncSession,
) -> None:
    """Сколько сырья принёс каждый чат — счётчик, по которому видно молчащий чат."""
    await RawMessageRepository(db_session).add_many(
        [_raw(1, -100901), _raw(2, -100901), _raw(3, -100902)]
    )
    await db_session.commit()

    counts = await RawMessageRepository(db_session).counts_by_chat()

    assert counts == {-100901: 2, -100902: 1}


async def test_inventory_reports_raw_counts_for_displayed_chats_and_global_total(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await ChatRepository(db_session).add(Chat(tg_id=-100901, title="listed", city="nha_trang"))
    await RawMessageRepository(db_session).add_many(
        [_raw(1, -100901), _raw(2, -100901), _raw(3, -100902)]
    )
    await db_session.commit()
    monkeypatch.setattr(data, "session_scope", lambda: _borrowed(db_session))

    view = await data.inventory()

    assert [(row.chat.tg_id, row.harvested) for row in view.chats] == [(-100901, 2)]
    assert view.stats["raw_messages"] == 3


async def test_recent_raw_comes_by_publication_not_by_insert(db_session: AsyncSession) -> None:
    """Догон истории приходит вразнобой: порядок вставки показал бы старое."""
    old = RawMessage(
        chat_tg_id=-100901,
        msg_id=10,
        text="старое",
        text_hash="hash-old",
        posted_at=NOW - timedelta(days=3),
    )
    fresh = RawMessage(
        chat_tg_id=-100901, msg_id=11, text="свежее", text_hash="hash-new", posted_at=NOW
    )
    # Вставляем старое ПОСЛЕ свежего — как и бывает при догоне.
    await RawMessageRepository(db_session).add_many([fresh])
    await RawMessageRepository(db_session).add_many([old])
    await db_session.commit()

    assert [message.text for message in await RawMessageRepository(db_session).recent()] == [
        "свежее",
        "старое",
    ]


async def test_queue_snapshot_keeps_the_order_reserve_uses(db_session: AsyncSession) -> None:
    """Порядок снимка обязан совпадать с порядком разбора.

    Иначе страница показывает «следующий — этот», а `reserve()` берёт другого,
    и застрявшего кандидата ищут не там, где он стоит.
    """
    repo = CandidateRepository(db_session)
    for key, priority in (("@third", 30), ("@first", 10), ("@second", 20)):
        await repo.push(DiscoveryCandidate(key=key, username=key.lstrip("@"), priority=priority))
    await db_session.commit()
    await repo.release("@first")  # неизвестный исход: попытка засчитана
    await db_session.commit()

    snapshot = await repo.snapshot()

    assert [item.key for item in snapshot] == ["@first", "@second", "@third"]
    assert snapshot[0].attempts == 1, "застрявший кандидат виден только по попыткам"
    assert await repo.counts_by_status() == {"queued": 3}


async def test_a_claimed_slot_without_an_outcome_stays_in_the_journal(
    db_session: AsyncSession,
) -> None:
    """Строка `claimed` без чата — потраченный впустую слот, и прятать её нельзя.

    Живой отказ 01.09.2026 выглядел именно так: два `claimed` без `tg_id`,
    реестр пуст. Если журнал показывает только удачные вступления, этот отказ
    на странице неотличим от «ещё не пробовали».
    """
    ledger = JoinLedgerRepository(db_session)
    event_id = await ledger.claim_slot(
        NOW, window=timedelta(hours=24), maximum=10, next_allowed_at=NOW + timedelta(hours=1)
    )
    assert event_id is not None
    await ledger.confirm_join(event_id=event_id, tg_id=-100903, username="joined_one")
    await ledger.claim_slot(
        NOW + timedelta(hours=2),
        window=timedelta(hours=24),
        maximum=10,
        next_allowed_at=NOW + timedelta(hours=3),
    )
    await db_session.commit()

    events = await ledger.recent_events()

    assert [event.kind for event in events] == ["claimed", "joined"]
    assert events[0].tg_id is None, "исхода нет — и это ровно то, что надо увидеть"


async def test_rejections_are_readable_with_their_reason(db_session: AsyncSession) -> None:
    repo = RejectRepository(db_session)
    await repo.reject("@danang001", "foreign_city")
    await db_session.commit()

    assert [(item.key, item.reason) for item in await repo.recent()] == [
        ("@danang001", "foreign_city")
    ]


async def test_reject_counts_cover_every_row_not_just_the_tail(db_session: AsyncSession) -> None:
    repo = RejectRepository(db_session)
    for index in range(35):
        await repo.reject(f"@u{index}", "user")
    await repo.reject("@x", "unresolved")
    await db_session.commit()

    assert len(await repo.recent(limit=30)) == 30
    assert await repo.counts_by_reason() == {"user": 35, "unresolved": 1}


async def test_hiding_old_unresolved_is_a_view_and_deletes_nothing(
    db_session: AsyncSession,
) -> None:
    cutoff = datetime(2026, 10, 19, 17, 0, tzinfo=UTC)
    repo = RejectRepository(db_session)
    for key, reason, moment in [
        ("@old", "unresolved", cutoff - timedelta(seconds=1)),
        ("@edge", "unresolved", cutoff),
        ("@old_user", "user", cutoff - timedelta(days=5)),
    ]:
        await repo.reject(key, reason)
        await db_session.execute(
            update(models.ChatReject).where(models.ChatReject.key == key).values(rejected_at=moment)
        )
    await db_session.commit()

    visible = await repo.recent(hide_unresolved_before=cutoff)
    hidden = await repo.old_unresolved(cutoff)

    assert {item.key for item in visible} == {"@edge", "@old_user"}
    assert [item.key for item in hidden] == ["@old"]
    assert await repo.count_old_unresolved(cutoff) == 1
    assert await repo.counts_by_reason() == {"unresolved": 2, "user": 1}, "строки целы"
    assert {item.key for item in await repo.recent()} == {"@old", "@edge", "@old_user"}


# ── уборка сырья по сроку хранения ──────────────────────────────────────────


async def _age(session: AsyncSession, raw_id: int, *, days: int) -> None:
    """Состарить строку: `ingested_at` ставит база, вставкой его не задать."""
    await session.execute(
        update(models.RawMessage)
        .where(models.RawMessage.id == raw_id)
        .values(ingested_at=NOW - timedelta(days=days))
    )


async def test_retention_never_takes_a_listing_down_with_the_raw_message(
    db_session: AsyncSession,
) -> None:
    """Главная мина уборки: у `listings.raw_message_id` стоит ON DELETE CASCADE.

    Удаление сырья по возрасту унесло бы живую карточку, показанную клиенту,
    вместе с текстом, по которому verifier её сверяет. Тест на подделке этого
    не поймал бы: каскад существует только в настоящей схеме.
    """
    repo = RawMessageRepository(db_session)
    with_card, orphan = await repo.add_many([_raw(1), _raw(2)])
    await ListingRepository(db_session).add(
        Listing(
            raw_message_id=with_card,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda Vision 2021",
            summary="Автомат",
            tg_link="https://t.me/c/100123/1",
            posted_at=NOW,
        )
    )
    for raw_id in (with_card, orphan):
        await _age(db_session, raw_id, days=200)
    await db_session.commit()

    deleted = await repo.delete_expired(older_than=NOW - timedelta(days=90), limit=100)
    await db_session.commit()

    assert deleted == 1, "удалить полагалось ровно сироту"
    assert await repo.get_by_key(-100123, 1) is not None, "сырьё под карточкой обязано остаться"
    assert await repo.get_by_key(-100123, 2) is None
    assert await ListingRepository(db_session).get_by_raw_message(with_card) is not None


async def test_retention_counts_from_ingested_not_posted(db_session: AsyncSession) -> None:
    """Догон истории приносит посты двухлетней давности — и они не мусор.

    По `posted_at` уборка стирала бы архив ровно с той скоростью, с какой
    коллектор его дочитывает, и глубокий добор не имел бы смысла вовсе.
    """
    ancient = RawMessage(
        chat_tg_id=-100123,
        msg_id=42,
        text="Продам байк, объявление двухлетней давности",
        text_hash="hash-ancient",
        posted_at=NOW - timedelta(days=700),
    )
    repo = RawMessageRepository(db_session)
    await repo.add_many([ancient])
    await db_session.commit()

    deleted = await repo.delete_expired(older_than=NOW - timedelta(days=90), limit=100)
    await db_session.commit()

    assert deleted == 0, "скачано сегодня — значит хранится, каким бы старым ни был пост"
    assert await repo.get_by_key(-100123, 42) is not None


async def test_retention_deletes_in_batches(db_session: AsyncSession) -> None:
    """Первая уборка накопленного не должна быть одной длинной транзакцией."""
    repo = RawMessageRepository(db_session)
    ids = await repo.add_many([_raw(number) for number in range(1, 8)])
    for raw_id in ids:
        await _age(db_session, raw_id, days=120)
    await db_session.commit()

    assert await repo.delete_expired(older_than=NOW - timedelta(days=90), limit=3) == 3
    await db_session.commit()
    assert await repo.delete_expired(older_than=NOW - timedelta(days=90), limit=3) == 3
    await db_session.commit()
    assert await repo.delete_expired(older_than=NOW - timedelta(days=90), limit=3) == 1
    await db_session.commit()
    assert await repo.delete_expired(older_than=NOW - timedelta(days=90), limit=3) == 0


# ── курсор архива ───────────────────────────────────────────────────────────


async def test_the_archive_cursor_moves_down_not_up(db_session: AsyncSession) -> None:
    """Зеркало `mark_synced`, и сторона тут решает всё.

    `least` вместо `greatest`: перепутать значит либо застрять на месте, либо
    перескочить непрочитанное — второе тише и потому хуже. Ноль означает «ещё
    не начинали», поэтому в сравнение он попадать не должен вовсе.
    """
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=-100777, title="Барахолка", city="nha_trang"))
    await db_session.commit()

    await repo.mark_backfilled(-100777, oldest_msg_id=5000, done=False)
    await db_session.commit()
    first = await repo.get_by_tg_id(-100777)
    assert first is not None and first.backfill_msg_id == 5000, "нуль не должен выиграть у 5000"

    await repo.mark_backfilled(-100777, oldest_msg_id=4000, done=False)
    await db_session.commit()
    lower = await repo.get_by_tg_id(-100777)
    assert lower is not None and lower.backfill_msg_id == 4000

    await repo.mark_backfilled(-100777, oldest_msg_id=9000, done=False)
    await db_session.commit()
    back = await repo.get_by_tg_id(-100777)
    assert back is not None and back.backfill_msg_id == 4000, "курсор назад вверх не отпрыгивает"


async def test_a_finished_archive_is_never_offered_again(db_session: AsyncSession) -> None:
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=-100777, title="Дочитанная", city="nha_trang"))
    await repo.add(Chat(tg_id=-100888, title="Недочитанная", city="nha_trang"))
    await db_session.commit()
    await repo.mark_backfilled(-100777, oldest_msg_id=1, done=True)
    await db_session.commit()

    picked = await repo.next_backfill()

    assert picked is not None and picked.tg_id == -100888


async def test_an_untouched_chat_gets_the_archive_before_a_started_one(
    db_session: AsyncSession,
) -> None:
    """Чат без архива бесполезнее, чем чат с половиной архива."""
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=-100777, title="Начатая", city="nha_trang"))
    await repo.add(Chat(tg_id=-100888, title="Нетронутая", city="nha_trang"))
    await db_session.commit()
    await repo.mark_backfilled(-100777, oldest_msg_id=500, done=False)
    await db_session.commit()

    picked = await repo.next_backfill()

    assert picked is not None and picked.tg_id == -100888
    assert picked.backfill_msg_id == 0


async def test_a_disabled_chat_is_not_backfilled(db_session: AsyncSession) -> None:
    repo = ChatRepository(db_session)
    await repo.add(Chat(tg_id=-100777, title="Выключенная", city="nha_trang", is_active=False))
    await db_session.commit()

    assert await repo.next_backfill() is None


# ── дедуп кросспостов ───────────────────────────────────────────────────────


async def test_a_crosspost_is_recognised_by_its_fingerprint(db_session: AsyncSession) -> None:
    """Одно объявление в двух группах — две строки сырья и ОДНА карточка.

    Уникальность `(chat_tg_id, msg_id)` тут бесполезна: сообщения разные.
    Ловит только совпадение отпечатка, и проверять это надо на живой базе —
    вопрос в join между `listings` и `raw_messages`.
    """
    repo = RawMessageRepository(db_session)
    first, second = await repo.add_many(
        [
            RawMessage(
                chat_tg_id=-100111,
                msg_id=1,
                text="Продам Honda Vision 2021",
                text_hash="одинаковый-отпечаток",
                posted_at=NOW,
            ),
            RawMessage(
                chat_tg_id=-100222,
                msg_id=1,
                text="Продам Honda Vision 2021",
                text_hash="одинаковый-отпечаток",
                posted_at=NOW,
            ),
        ]
    )
    await db_session.commit()

    # Пока карточки нет ни у кого, дубликатом никто не считается.
    assert await repo.has_listing_for("одинаковый-отпечаток", besides=second) is False

    await ListingRepository(db_session).add(
        Listing(
            raw_message_id=first,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda Vision 2021",
            summary="Автомат",
            tg_link="https://t.me/c/100111/1",
            posted_at=NOW,
        )
    )
    await db_session.commit()

    assert await repo.has_listing_for("одинаковый-отпечаток", besides=second) is True
    assert await repo.has_listing_for("одинаковый-отпечаток", besides=first) is False, (
        "сообщение не может быть дубликатом самого себя"
    )
    assert await repo.has_listing_for("другой-отпечаток", besides=second) is False


async def test_the_stage_pass_can_refresh_a_stale_fingerprint(db_session: AsyncSession) -> None:
    """Схема отпечатка сменилась — старые строки чинятся тем же проходом воронки."""
    repo = RawMessageRepository(db_session)
    (raw_id,) = await repo.add_many([_raw(1)])
    await db_session.commit()

    await repo.set_stage([raw_id], "extracted", text_hash="свежий-отпечаток")
    await db_session.commit()

    stored = await repo.get_by_key(-100123, 1)
    assert stored is not None
    assert (stored.stage, stored.text_hash) == ("extracted", "свежий-отпечаток")


async def test_a_fresh_rental_repost_replaces_a_misclassified_sale(
    db_session: AsyncSession,
) -> None:
    """A duplicate must repair old facts instead of preserving a known lie."""
    from sniffer.domain.fingerprint import fingerprint
    from sniffer.worker.archive import ArchivePipeline

    chat = Chat(tg_id=-100123, title="Байки", city="nha_trang", username="bikes")
    await ChatRepository(db_session).add(chat)
    text = "D1 MOTO — АРЕНДА БАЙКОВ в Нячанге, цена от 100.000 VND в день"
    old_id, fresh_id = await RawMessageRepository(db_session).add_many(
        [
            RawMessage(
                chat_tg_id=chat.tg_id,
                msg_id=1,
                text=text,
                text_hash=fingerprint(text),
                posted_at=NOW,
            ),
            RawMessage(
                chat_tg_id=chat.tg_id,
                msg_id=2,
                text=text,
                text_hash="legacy-byte-hash",
                posted_at=NOW + timedelta(days=1),
            ),
        ]
    )
    old = await ListingRepository(db_session).add(
        Listing(
            raw_message_id=old_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="D1 MOTO",
            summary=text,
            tg_link="https://t.me/bikes/1",
            posted_at=NOW,
        )
    )
    await db_session.commit()
    fresh = await RawMessageRepository(db_session).get_by_key(chat.tg_id, 2)
    assert fresh is not None

    assert await ArchivePipeline()._one(fresh, db_session) == 1
    await db_session.commit()

    stale = await ListingRepository(db_session).get(old.id or 0)
    repaired = await ListingRepository(db_session).get_by_raw_message(fresh_id)
    stored_raw = await RawMessageRepository(db_session).get_by_key(chat.tg_id, 2)
    assert stale is not None and stale.is_active is False
    assert repaired is not None and repaired.deal_type == "rent_out"
    assert repaired.tg_link == "https://t.me/bikes/2"
    assert stored_raw is not None and stored_raw.stage == "extracted"


async def test_archive_source_recovers_rental_hidden_behind_a_sale_card(
    db_session: AsyncSession,
) -> None:
    """The repair path must work before another Telegram repost arrives."""
    chat = Chat(tg_id=-100123, title="Байки", city="nha_trang", username="bikes_nha")
    await ChatRepository(db_session).add(chat)
    text = "АРЕНДА БАЙКОВ в Нячанге, Honda PCX от 150.000 VND в день"
    raw_id, sale_id = await RawMessageRepository(db_session).add_many(
        [
            RawMessage(
                chat_tg_id=chat.tg_id,
                msg_id=7,
                text=text,
                text_hash="rental-fingerprint",
                posted_at=NOW,
            ),
            RawMessage(
                chat_tg_id=chat.tg_id,
                msg_id=8,
                text="Продам Honda PCX, отличный способ прокатиться по Нячангу, 20 млн VND",
                text_hash="sale-fingerprint",
                posted_at=NOW + timedelta(hours=1),
            ),
        ]
    )
    await RawMessageRepository(db_session).set_stage(
        [raw_id],
        "duplicate",
        gate_signals={
            "has_price": True,
            "is_offer": True,
            "is_demand": False,
            "categories": ["motorbike"],
            "reason": "ok",
        },
    )
    await RawMessageRepository(db_session).set_stage(
        [sale_id],
        "extracted",
        gate_signals={
            "has_price": True,
            "is_offer": True,
            "is_demand": False,
            "categories": ["motorbike"],
            "reason": "ok",
        },
    )
    await ListingRepository(db_session).add(
        Listing(
            raw_message_id=raw_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="АРЕНДА БАЙКОВ",
            summary=text,
            tg_link="https://t.me/bikes_nha/7",
            posted_at=NOW,
        )
    )
    await ListingRepository(db_session).add(
        Listing(
            raw_message_id=sale_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Продам Honda PCX",
            summary="Отличный способ прокатиться по Нячангу",
            tg_link="https://t.me/bikes_nha/8",
            posted_at=NOW + timedelta(hours=1),
        )
    )
    await db_session.commit()

    rows = await CollectionSourceRepository(db_session).archive(
        {
            "city": "nha_trang",
            "category": "motorbike",
            "deal_type": "rent_out",
            "criteria": {"key": "a" * 64},
        },
        limit=6,
    )

    assert [row["msg_id"] for row in rows] == [7]


async def test_reprocessing_a_new_row_rewrites_minimal_signals_to_full(
    db_session: AsyncSession,
) -> None:
    """Строка в `pending` с минимальными сигналами после воронки несёт полный набор."""
    from sniffer.worker.archive import ArchivePipeline

    chat = Chat(tg_id=-100123, title="Байки", city="nha_trang", username="bikes_nha")
    await ChatRepository(db_session).add(chat)
    await RawMessageRepository(db_session).add_many(
        [
            RawMessage(
                chat_tg_id=chat.tg_id,
                msg_id=1,
                text="Продам Honda Vision 2021, цена 15.000.000 VND, документы есть",
                text_hash="regate",
                posted_at=NOW,
                gate_signals={"reason": "unknown_chat"},
            )
        ]
    )
    await db_session.commit()
    row = await RawMessageRepository(db_session).get_by_key(chat.tg_id, 1)
    assert row is not None and row.stage == "pending"
    assert row.gate_signals == {"reason": "unknown_chat"}

    assert await ArchivePipeline()._one(row, db_session) == 1
    await db_session.commit()

    done = await RawMessageRepository(db_session).get_by_key(chat.tg_id, 1)
    assert done is not None and done.stage == "extracted"
    assert set(done.gate_signals) == {"has_price", "is_offer", "is_demand", "categories", "reason"}
    assert done.gate_signals["reason"] == "ok"
    assert "motorbike" in done.gate_signals["categories"]


async def test_archive_source_never_returns_rejected_rows(db_session: AsyncSession) -> None:
    """Отклонённые (минимальные и полные сигналы) не выбираются; extracted — выбирается."""
    chat = Chat(tg_id=-100123, title="Байки", city="nha_trang", username="bikes_nha")
    await ChatRepository(db_session).add(chat)
    text = "АРЕНДА БАЙКОВ в Нячанге, Honda PCX от 150.000 VND в день"
    minimal, full, extracted = await RawMessageRepository(db_session).add_many(
        [
            RawMessage(
                chat_tg_id=chat.tg_id, msg_id=msg_id, text=text, text_hash=digest, posted_at=NOW
            )
            for msg_id, digest in ((1, "rej-min"), (2, "rej-full"), (3, "ok-row"))
        ]
    )
    repo = RawMessageRepository(db_session)
    await repo.set_stage([minimal], "rejected", gate_signals={"reason": "no_category_hint"})
    await repo.set_stage(
        [full],
        "rejected",
        gate_signals={
            "has_price": True,
            "is_offer": True,
            "is_demand": False,
            "categories": ["motorbike"],
            "reason": "unknown_chat",
        },
    )
    await repo.set_stage(
        [extracted],
        "extracted",
        gate_signals={
            "has_price": True,
            "is_offer": True,
            "is_demand": False,
            "categories": ["motorbike"],
            "reason": "ok",
        },
    )
    await db_session.commit()

    rows = await CollectionSourceRepository(db_session).archive(
        {
            "city": "nha_trang",
            "category": "motorbike",
            "deal_type": "rent_out",
            "criteria": {"key": "a" * 64},
        },
        limit=6,
    )

    assert [row["msg_id"] for row in rows] == [3]


# ── подписки и доставка ─────────────────────────────────────────────────────


async def _live(session: AsyncSession, *, now: datetime | None = None) -> list[SubscriptionState]:
    """Живые подписки на момент `now` — так, как их выбирает монитор."""
    claimed = await MonitorRepository(session).claim_due(limit=200, now=now or datetime.now(UTC))
    return claimed.ready


async def _screen_all(session: AsyncSession) -> None:
    """Карточки уже проверены: тест отбора слота не должен ждать вердикта ИИ-проверки."""
    await session.execute(update(models.Listing).values(screened_at=NOW))


async def _subscriber(session: AsyncSession, passport: Passport) -> tuple[int, int]:
    """Клиент с подпиской на текущую версию паспорта. Возврат: (user_id, sub_id)."""
    user = await UserRepository(session).get_or_create(555, username="подписчик")
    assert user.id is not None
    stored = await PassportRepository(session).save_new(user.id, passport)
    await session.flush()
    row = models.Subscription(user_id=user.id, passport_root=stored.id)
    session.add(row)
    await session.flush()
    assert row.id is not None
    return user.id, row.id


async def test_a_subscription_follows_the_passport_it_was_made_for(
    db_session: AsyncSession,
) -> None:
    """Клиент правит запрос — подписка обязана следовать за правкой.

    Подписка хранит корень цепочки, а не версию. Проверять это надо на живой
    базе: всё держится на join по `COALESCE(root_id, id)` и частичном индексе
    `is_current`, а на подделке они не существуют.
    """
    passport = Passport(
        intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang", raw_query="ищу скутер"
    )
    user_id, sub_id = await _subscriber(db_session, passport)
    await db_session.commit()

    repo = PassportRepository(db_session)
    current = await repo.get_current(user_id)
    assert current is not None
    revised = passport.model_copy(update={"budget": Budget(max=400, currency=Currency.USD)})
    await repo.save_revision(current, revised)
    await db_session.commit()

    live = await _live(db_session)

    assert [item.id for item in live] == [sub_id]
    assert live[0].passport.passport.budget.max == 400, "подписка застыла на старой версии"


async def test_the_same_listing_is_never_queued_twice(db_session: AsyncSession) -> None:
    """Воркер идёт пачками и встретит карточку снова — дважды слать нельзя."""
    passport = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    user_id, sub_id = await _subscriber(db_session, passport)
    (raw_id,) = await RawMessageRepository(db_session).add_many([_raw(1)])
    card = await ListingRepository(db_session).add(
        Listing(
            raw_message_id=raw_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda Vision",
            summary="Автомат",
            tg_link="https://t.me/c/1/1",
            posted_at=NOW,
        )
    )
    await db_session.commit()
    assert card.id is not None

    repo = DeliveryRepository(db_session)
    first = await repo.enqueue(
        subscription_id=sub_id, user_id=user_id, listing_id=card.id, score=0.9, payload={"a": 1}
    )
    second = await repo.enqueue(
        subscription_id=sub_id, user_id=user_id, listing_id=card.id, score=0.9, payload={"a": 1}
    )
    await db_session.commit()

    assert (first, second) == (True, False)
    assert len(await repo.take_pending()) == 1, "в очереди обязана быть одна строка"
    assert await repo.sent_since(sub_id, since=NOW) == 0
    assert await repo.used_since(sub_id, since=NOW) == 1
    (pending,) = await repo.take_pending()
    assert pending.recipient_id == 555
    await repo.mark_sent(pending.id, now=NOW + timedelta(minutes=1))
    await db_session.commit()
    assert await repo.sent_since(sub_id, since=NOW) == 1


async def test_a_message_scheduled_for_later_is_not_taken_now(db_session: AsyncSession) -> None:
    """Повтор после неудачи ждёт своего часа, а не крутится в цикле."""
    passport = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    user_id, _ = await _subscriber(db_session, passport)
    # Время ставим явно: у колонок стоит server_default now(), и тест, который
    # на него полагается, проверяет не запрос, а показания часов машины.
    db_session.add(models.Outbox(user_id=user_id, payload={"a": 1}, scheduled_at=NOW))
    await db_session.commit()

    repo = DeliveryRepository(db_session)
    (message,) = await repo.take_pending(now=NOW)
    await repo.mark_failed(message.id, retry_at=NOW + timedelta(minutes=15))
    await db_session.commit()

    assert await repo.take_pending(now=NOW) == []
    assert len(await repo.take_pending(now=NOW + timedelta(minutes=16))) == 1


async def test_a_new_listing_reaches_the_subscriber_queue(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Замыкающее звено контура: карточка → подписка → очередь доставки.

    Проверяется на живой базе целиком, потому что весь смысл здесь в join между
    подпиской, паспортом и карточками — на подделке он зелёный при любой
    ошибке. До этой ветки звена не существовало: `listings` копились, а
    `outbox` не наполнял никто.
    """
    from sniffer.worker import monitor as module

    passport = Passport(
        intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang", raw_query="ищу скутер"
    )
    user_id, sub_id = await _subscriber(db_session, passport)
    (raw_id,) = await RawMessageRepository(db_session).add_many([_raw(1)])
    await ListingRepository(db_session).add(
        Listing(
            raw_message_id=raw_id,
            deal_type="sell",
            category="motorbike",
            city="nha_trang",
            title="Honda Vision 2021",
            summary="Автомат, документы есть",
            tg_link="https://t.me/c/1/1",
            posted_at=NOW,
        )
    )
    await _screen_all(db_session)
    await db_session.commit()

    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))
    queued = await module.MonitorAgent().tick(now=NOW)

    assert queued == 1
    repo = DeliveryRepository(db_session)
    (message,) = await repo.take_pending(now=NOW)
    assert message.user_id == user_id
    assert message.recipient_id == 555
    assert message.payload["title"] == "Honda Vision 2021"
    assert await repo.sent_since(sub_id, since=NOW.replace(hour=0)) == 0
    assert await repo.used_since(sub_id, since=NOW.replace(hour=0)) == 1

    # Второй проход не шлёт то же самое второй раз.
    assert await module.MonitorAgent().tick(now=NOW) == 0


async def test_a_listing_from_another_city_is_not_sent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Дананговская карточка нячангскому подписчику — это спам, а не находка."""
    from sniffer.worker import monitor as module

    passport = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    await _subscriber(db_session, passport)
    (raw_id,) = await RawMessageRepository(db_session).add_many([_raw(1)])
    await ListingRepository(db_session).add(
        Listing(
            raw_message_id=raw_id,
            deal_type="sell",
            category="motorbike",
            city="da_nang",
            title="Honda Vision",
            summary="Автомат",
            tg_link="https://t.me/c/1/1",
            posted_at=NOW,
        )
    )
    await _screen_all(db_session)
    await db_session.commit()

    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))

    assert await module.MonitorAgent().tick(now=NOW) == 0


async def test_matcher_advances_past_a_rejected_page(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Неподходящая первая страница не должна навсегда закрывать следующую."""
    from sniffer.worker import monitor as module
    from sniffer.worker import monitor_scope

    passport = Passport(
        intent=Intent.BUY,
        category=Category.MOTORBIKE,
        city="nha_trang",
        attributes={"brand": "honda"},
    )
    _user_id, sub_id = await _subscriber(db_session, passport)
    await db_session.execute(
        update(models.Subscription).where(models.Subscription.id == sub_id).values(max_per_day=100)
    )
    raw_ids = await RawMessageRepository(db_session).add_many([_raw(1), _raw(2)])
    # Первая карточка проходит отбор в базе (марка та же), но старше суток: слежение её
    # не пошлёт (`worth_sending`), и страница из одной такой карточки не должна закрыть вторую.
    for raw_id, posted in zip(raw_ids, (NOW - timedelta(days=3), NOW), strict=True):
        await ListingRepository(db_session).add(
            Listing(
                raw_message_id=raw_id,
                deal_type="sell",
                category="motorbike",
                city="nha_trang",
                title="honda bike",
                summary="fresh",
                tg_link=f"https://t.me/c/1/{raw_id}",
                attributes={"brand": "honda"},
                posted_at=posted,
            )
        )
    await _screen_all(db_session)
    await db_session.commit()

    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))
    monkeypatch.setattr(monitor_scope, "LISTINGS_PER_SUBSCRIPTION", 1)

    assert await module.MonitorAgent().tick(now=NOW) == 0
    state = (await _live(db_session, now=NOW))[0]
    assert state.scan_listing_id > state.since_listing_id
    await db_session.commit()
    assert await module.MonitorAgent().tick(now=NOW) == 1


async def test_live_listing_is_idempotent_and_searchable_from_the_catalog(
    db_session: AsyncSession,
) -> None:
    listing = Listing(
        raw_message_id=None,
        source="chotot",
        external_id="external-42",
        deal_type="sell",
        category="motorbike",
        city="nha_trang",
        title="Honda Lead",
        summary="verified live result",
        tg_link="https://example.test/42",
        posted_at=NOW,
    )
    repo = ListingRepository(db_session)
    assert await repo.upsert_external(listing)
    assert not await repo.upsert_external(listing)
    await db_session.commit()

    from sniffer.domain.records import MatchFilter

    rows = await repo.search_catalog(
        MatchFilter(city="nha_trang", category="motorbike", deal_type="sell")
    )
    assert [(row.source, row.external_id) for row in rows] == [("chotot", "external-42")]


@asynccontextmanager
async def _borrowed(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Сессия теста вместо своей: проверяем запросы, а не сборку соединения."""
    yield session


async def test_one_broken_message_does_not_stop_the_whole_batch(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Единая точка отказа с чужим текстом на входе — это не надёжность.

    Живой отказ 01.09.2026: одно объявление с невставляемой ценой уронило пачку,
    воркер ушёл в цикл перезапуска, и вся воронка встала навсегда. Проверять
    надо на живой базе: падает именно вставка, и на подделке её нет.
    """
    from sniffer.pipeline import archive as pipeline
    from sniffer.worker import archive as module

    chat = Chat(tg_id=-100123, title="Барахолка", city="nha_trang", username="flea")
    await ChatRepository(db_session).add(chat)
    good, bad = await RawMessageRepository(db_session).add_many(
        [
            RawMessage(
                chat_tg_id=-100123,
                msg_id=1,
                text="Продам Honda Vision 2021, цена 15.000.000 VND, документы есть",
                text_hash="хороший",
                posted_at=NOW,
            ),
            RawMessage(
                chat_tg_id=-100123,
                msg_id=2,
                text="Продам Yamaha NVX, цена 20.000.000 VND, срочно",
                text_hash="сломанный",
                posted_at=NOW,
            ),
        ]
    )
    await db_session.commit()

    # Ломаем ровно одно сообщение — так, как это сделала неправдоподобная цена.
    real_listing = pipeline.listing_from

    def explode(
        raw: RawMessage,
        chat_row: Chat,
        result: GateResult,
        **options: object,
    ) -> Listing:
        if raw.id == bad:
            raise ValueError("цена не влезла в колонку")
        return real_listing(raw, chat_row, result, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(module, "listing_from", explode)
    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))

    handled = await module.ArchivePipeline().tick()

    assert handled == 2, "оба сообщения обязаны быть разобраны, а не одно"
    listings = ListingRepository(db_session)
    assert await listings.get_by_raw_message(good) is not None, "здоровое стало карточкой"
    assert await listings.get_by_raw_message(bad) is None
    broken = await RawMessageRepository(db_session).get_by_key(-100123, 2)
    assert broken is not None and broken.stage == "rejected"
    assert broken.gate_signals.get("reason") == "pipeline_error"


# ── деньги: подписка за звёзды ──────────────────────────────────────────────


async def test_an_expired_subscription_stops_receiving_cards(db_session: AsyncSession) -> None:
    """Кончились деньги — кончилась рассылка, и без всякого сторожа.

    Срок проверяется прямо в запросе активных подписок: пропущенный проход
    отдельного сторожа означал бы бесплатную рассылку, а пропущенное условие в
    запросе не означает ничего — его просто нет.
    """
    passport = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    user = await UserRepository(db_session).get_or_create(779)
    assert user.id is not None
    stored = await PassportRepository(db_session).save_new(user.id, passport)
    await db_session.commit()

    await grant(db_session, user.id, stored.id, until=NOW)
    await db_session.commit()

    assert await _live(db_session, now=NOW - timedelta(days=1)) != []
    assert await _live(db_session, now=NOW + timedelta(seconds=1)) == []


async def test_paid_monitor_can_be_paused_and_resumed(db_session: AsyncSession) -> None:
    user = await UserRepository(db_session).get_or_create(7791)
    assert user.id is not None
    stored = await PassportRepository(db_session).save_new(user.id, _passport(400))
    repo = DeliveryRepository(db_session)
    await grant(db_session, user.id, stored.root, until=datetime.now(UTC) + timedelta(days=30))

    assert await repo.set_active(user_id=user.id, passport_root=stored.root, active=False)
    assert await _live(db_session) == []
    assert await repo.set_active(user_id=user.id, passport_root=stored.root, active=True)
    assert len(await _live(db_session)) == 1


async def test_a_forged_payload_cannot_subscribe_to_someone_elses_request(
    db_session: AsyncSession,
) -> None:
    """`payload` формируем мы, но приходит он от Telegram и доверенным не является."""
    passport = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    mine = await UserRepository(db_session).get_or_create(780)
    stranger = await UserRepository(db_session).get_or_create(781)
    assert mine.id is not None and stranger.id is not None
    stored = await PassportRepository(db_session).save_new(mine.id, passport)
    await db_session.commit()

    repo = DeliveryRepository(db_session)

    assert await repo.owns_chain(user_id=mine.id, passport_root=stored.id) is True
    assert await repo.owns_chain(user_id=stranger.id, passport_root=stored.id) is False
    assert await repo.owns_chain(user_id=mine.id, passport_root=stored.id + 999) is False


async def test_a_subscription_only_gets_listings_newer_than_itself(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Подписка обещает НОВЫЕ посты, а не пересказ выдачи, из которой не выбрали.

    Без точки отсчёта свежая подписка вываливает клиенту весь двухнедельный
    запас разом — включая ровно те объявления, за отсутствие интереса к которым
    он и заплатил.
    """
    from sniffer.worker import monitor as module

    passport = Passport(intent=Intent.BUY, category=Category.MOTORBIKE, city="nha_trang")
    user = await UserRepository(db_session).get_or_create(782)
    assert user.id is not None
    stored = await PassportRepository(db_session).save_new(user.id, passport)
    old_raw, new_raw = await RawMessageRepository(db_session).add_many([_raw(1), _raw(2)])
    listings = ListingRepository(db_session)
    seen = await listings.add(_card(old_raw, "Показывали до подписки"))
    await db_session.commit()
    assert seen.id is not None

    await grant(
        db_session, user.id, stored.id, until=NOW + timedelta(days=30), since_listing_id=seen.id
    )
    fresh = await listings.add(_card(new_raw, "Появилось после подписки"))
    await _screen_all(db_session)
    await db_session.commit()
    assert fresh.id is not None

    monkeypatch.setattr(module, "session_scope", lambda: _borrowed(db_session))
    assert await module.MonitorAgent().tick(now=NOW) == 1

    (message,) = await DeliveryRepository(db_session).take_pending(now=NOW)
    assert message.payload["title"] == "Появилось после подписки"


def _card(raw_message_id: int, title: str) -> Listing:
    return Listing(
        raw_message_id=raw_message_id,
        deal_type="sell",
        category="motorbike",
        city="nha_trang",
        title=title,
        summary="Автомат",
        tg_link="https://t.me/c/1/1",
        posted_at=NOW,
    )


def _catalog_card(external_id: str, **overrides: object) -> Listing:
    values: dict[str, object] = {
        "raw_message_id": None,
        "source": "telegram_archive",
        "external_id": external_id,
        "deal_type": "sell",
        "category": "motorbike",
        "city": "nha_trang",
        "title": f"Байк {external_id}",
        "summary": "продам, документы",
        "tg_link": f"https://t.me/c/1/{external_id}",
        "posted_at": NOW,
        "attributes": {},
    }
    values.update(overrides)
    return Listing(**values)  # type: ignore[arg-type]


async def test_catalog_search_filters_by_known_attributes_and_keeps_the_unknown(
    db_session: AsyncSession,
) -> None:
    """Известное ≠ несовпадение: марка не извлечена — карточка остаётся; марка
    другая — уходит. Модель требует положительного совпадения, объём —
    границ, свежесть — окна `since`."""
    from sniffer.domain.records import MatchFilter

    repo = ListingRepository(db_session)
    cards = [
        _catalog_card("honda-lead", attributes={"brand": "honda", "model": "lead"}),
        _catalog_card(
            "lead-in-text",
            title="Продам Хонда Лид 2019",
            summary="Honda Lead 125, автомат",
            attributes={},
        ),
        _catalog_card("yamaha", attributes={"brand": "yamaha", "model": "nvx"}),
        _catalog_card("unlabeled", attributes={}),
        _catalog_card("small-cc", attributes={"brand": "honda", "engine_cc": 110}),
        _catalog_card("big-cc", attributes={"brand": "honda", "engine_cc": 300}),
        _catalog_card("odd-cc", attributes={"brand": "honda", "engine_cc": "много"}),
        _catalog_card("old", attributes={"brand": "honda"}, posted_at=NOW - timedelta(days=90)),
    ]
    for card in cards:
        assert await repo.upsert_external(card)
    await db_session.commit()

    def ids(rows: list[Listing]) -> set[str]:
        return {str(row.external_id) for row in rows}

    base = MatchFilter(city="nha_trang", category="motorbike", deal_type="sell")

    honda = await repo.search_catalog(replace(base, attributes={"brand": "honda"}))
    assert "yamaha" not in ids(honda)
    assert {"honda-lead", "unlabeled", "lead-in-text"} <= ids(honda)

    lead = await repo.search_catalog(replace(base, model="lead"))
    assert ids(lead) == {"honda-lead", "lead-in-text"}

    at_least_250 = await repo.search_catalog(replace(base, engine_cc_min=250))
    assert "small-cc" not in ids(at_least_250)
    assert {"big-cc", "odd-cc", "unlabeled"} <= ids(at_least_250)

    around_125 = await repo.search_catalog(replace(base, engine_cc_min=93, engine_cc_max=156))
    assert "big-cc" not in ids(around_125)
    assert "small-cc" in ids(around_125)

    fresh = await repo.search_catalog(replace(base, since=NOW - timedelta(days=60)))
    assert "old" not in ids(fresh)
    assert "honda-lead" in ids(fresh)


async def test_catalog_search_model_spellings_pg1_and_airblade(
    db_session: AsyncSession,
) -> None:
    """PG1 / PG-1 / PG 1 — одна модель в SQL-префильтре (листинг 435947); слитное
    написание прочих моделей («Airblade») не потеряно; PG10 и PG2 не подмешиваются."""
    from sniffer.domain.records import MatchFilter

    repo = ListingRepository(db_session)
    cards = [
        _catalog_card("pg-attr", title="Yamaha 2024", attributes={"model": "pg-1"}),
        _catalog_card("pg-text-dash", title="Yamaha PG-1 2024", attributes={}),
        _catalog_card("pg-text-space", title="Yamaha PG 1", attributes={}),
        _catalog_card("pg-text-solid", title="Yamaha PG1", attributes={}),
        _catalog_card("pg10", title="Yamaha PG10", attributes={"model": "pg10"}),
        _catalog_card("pg2", title="Yamaha PG2", attributes={"model": "pg2"}),
        _catalog_card("airblade-text", title="Honda Airblade", attributes={}),
        _catalog_card("airblade-attr", title="Honda", attributes={"model": "air_blade"}),
        _catalog_card("other", title="Honda Vision", attributes={"model": "vision"}),
    ]
    for card in cards:
        assert await repo.upsert_external(card)
    await db_session.commit()

    def ids(rows: list[Listing]) -> set[str]:
        return {str(row.external_id) for row in rows}

    base = MatchFilter(city="nha_trang", category="motorbike", deal_type="sell")
    for wanted in ("pg1", "PG-1", "PG 1"):
        found = ids(await repo.search_catalog(replace(base, model=wanted)))
        assert {"pg-attr", "pg-text-dash", "pg-text-space", "pg-text-solid"} <= found
        assert "pg2" not in found and "other" not in found

    airblade = ids(await repo.search_catalog(replace(base, model="air_blade")))
    assert {"airblade-text", "airblade-attr"} <= airblade
    assert "other" not in airblade


async def test_catalog_expiry_retirement_and_liveness_refs(db_session: AsyncSession) -> None:
    """Каталог хранит актуальное: старое гаснет, снятое с доски гаснет, а
    живость перечитывает только свежие карточки своего чата."""
    repo = ListingRepository(db_session)
    await repo.upsert_external(_catalog_card("-100:1", posted_at=NOW))
    await repo.upsert_external(_catalog_card("-100:2", posted_at=NOW - timedelta(days=40)))
    await repo.upsert_external(_catalog_card("-200:3", posted_at=NOW))
    for ext in ("c-live", "c-gone"):
        await repo.upsert_external(_catalog_card(ext, source="chotot"))
    await db_session.commit()

    refs = await repo.live_archive_refs(-100, since=NOW - timedelta(days=30), limit=50)
    assert [msg for _, msg in refs] == [1]

    assert await repo.expire(older_than=NOW - timedelta(days=30), limit=100) == 1
    assert (
        await repo.retire_unseen(
            "chotot",
            city="nha_trang",
            category="motorbike",
            seen={"c-live"},
            reason="chotot_unseen",
        )
        == 1
    )
    await db_session.commit()

    from sniffer.domain.records import MatchFilter

    active = await repo.search_catalog(MatchFilter(city="nha_trang", category="motorbike"))
    assert {row.external_id for row in active} == {"-100:1", "-200:3", "c-live"}


async def test_retire_unseen_with_an_empty_seen_retires_nothing(
    db_session: AsyncSession,
) -> None:
    """Пустой полный обход не должен снять весь город и категорию."""
    repo = ListingRepository(db_session)
    for ext in ("c-1", "c-2"):
        await repo.upsert_external(_catalog_card(ext, source="chotot"))
    await db_session.commit()

    assert (
        await repo.retire_unseen(
            "chotot", city="nha_trang", category="motorbike", seen=set(), reason="chotot_unseen"
        )
        == 0
    )
    await db_session.commit()

    from sniffer.domain.records import MatchFilter

    active = await repo.search_catalog(MatchFilter(city="nha_trang", category="motorbike"))
    assert {row.external_id for row in active} == {"c-1", "c-2"}


async def test_screening_reads_fresh_first_and_applies_the_verdict(
    db_session: AsyncSession,
) -> None:
    """ИИ-проверка: свежие первыми, мусор гаснет, у товара — поля и период цены;
    прочитанное не возвращается в очередь и не переписывается словарём."""
    from sniffer.domain.records import MatchFilter

    repo = ListingRepository(db_session)
    for ext, age in (("-100:1", 2), ("-100:2", 1), ("-100:3", 3)):
        await repo.upsert_external(
            _catalog_card(ext, posted_at=NOW - timedelta(days=age), price_amount=9_000_000)
        )
    await db_session.commit()

    queue = await repo.unscreened("telegram_archive", limit=10)
    assert [row.external_id for row in queue] == ["-100:2", "-100:1", "-100:3"]
    junk, bike = queue[0], queue[1]
    assert junk.id is not None and bike.id is not None
    await repo.apply_screen(junk.id, keep=False, note="junk/other: обмен")
    await repo.apply_screen(
        bike.id,
        keep=True,
        note="offer/motorbike",
        category="motorbike",
        deal_type="rent_out",
        attributes={"power": "electric"},
    )
    await db_session.commit()

    left = await repo.unscreened("telegram_archive", limit=10)
    assert [row.external_id for row in left] == ["-100:3"]
    fixed = await repo.get(bike.id)
    assert fixed is not None
    assert (fixed.deal_type, fixed.price_period) == ("rent_out", "month")
    assert fixed.attributes == {"power": "electric"}
    page = await repo.active_page("telegram_archive", after_id=0, limit=10)
    assert [row.external_id for row in page] == ["-100:3"], "прочитанное словарём не трогаем"
    electric = await repo.search_catalog(
        MatchFilter(city="nha_trang", category="motorbike", attributes={"power": "fuel"})
    )
    assert {row.external_id for row in electric} == {"-100:3"}, "мусор погас, электро не бензин"

    await repo.refresh(bike.id, fixed)
    await db_session.commit()
    again = await repo.unscreened("telegram_archive", limit=10)
    assert bike.id in {row.id for row in again}, "новый текст — новая проверка"


async def test_a_rejected_board_card_is_not_brought_back_by_the_next_sweep(
    db_session: AsyncSession,
) -> None:
    """Обход доски приносит то же объявление каждые полчаса: вердикт держится."""
    repo = ListingRepository(db_session)
    for ext, age in (("c-old", 2), ("c-new", 1)):
        await repo.upsert_external(
            _catalog_card(ext, source="chotot", posted_at=NOW - timedelta(days=age))
        )
    await repo.upsert_external(_catalog_card("-100:1", posted_at=NOW))
    await db_session.commit()

    queue = await repo.unscreened("chotot", limit=10)
    assert [row.external_id for row in queue] == ["c-new", "c-old"], "свежие первыми, без Telegram"
    rejected = queue[0]
    assert rejected.id is not None
    await repo.apply_screen(rejected.id, keep=False, note="junk/other: запчасти")
    await db_session.commit()

    again = _catalog_card("c-new", source="chotot", posted_at=NOW)
    assert await repo.upsert_external(again) is False
    await db_session.commit()

    after = await repo.get(rejected.id)
    assert after is not None and after.is_active is False
    assert [row.external_id for row in await repo.unscreened("chotot", limit=10)] == ["c-old"]


async def test_liveness_refs_follow_the_cursor_and_the_cursor_is_stored(
    db_session: AsyncSession,
) -> None:
    """Пачка — следующие по id после курсора; курсор лежит в строке чата (021)."""
    chats = ChatRepository(db_session)
    await chats.add(Chat(tg_id=-100, title="чат", city="nha_trang"))
    repo = ListingRepository(db_session)
    for n in range(1, 6):
        await repo.upsert_external(_catalog_card(f"-100:{n}", posted_at=NOW))
    await db_session.commit()
    since = NOW - timedelta(days=30)

    first = await repo.live_archive_refs(-100, since=since, limit=2)
    assert [msg for _, msg in first] == [1, 2]
    after = max(listing_id for listing_id, _ in first)
    second = await repo.live_archive_refs(-100, since=since, limit=2, after_id=after)
    assert [msg for _, msg in second] == [3, 4]

    assert await chats.liveness_cursor(-100) == 0
    await chats.set_liveness_cursor(-100, after)
    await db_session.commit()
    assert await chats.liveness_cursor(-100) == after


async def test_liveness_queue_takes_the_longest_unchecked_active_chat(
    db_session: AsyncSession,
) -> None:
    """NULL первым, затем самый давний, при равенстве tg_id; исключённый не берётся (024)."""
    chats = ChatRepository(db_session)
    for tg_id in (-300, -200, -100):
        await chats.add(Chat(tg_id=tg_id, title=f"чат {tg_id}", city="nha_trang"))
    await db_session.commit()

    first = await chats.next_for_liveness()
    assert first is not None and first.tg_id == -300, "NULL равны - по tg_id"
    await chats.mark_liveness_checked(-300)
    await chats.mark_liveness_checked(-200)
    await db_session.commit()
    third = await chats.next_for_liveness()
    assert third is not None and third.tg_id == -100, "не проверявшийся раньше проверенных"
    await chats.mark_liveness_checked(-100)
    await db_session.commit()
    oldest = await chats.next_for_liveness()
    assert oldest is not None and oldest.tg_id == -300, "дальше самый давний"


async def test_every_deactivation_path_records_reason_and_time(db_session: AsyncSession) -> None:
    """Все пути снятия на живой базе пишут причину и время; нетронутая остаётся NULL (022)."""
    from sqlalchemy import select

    from sniffer.db import models

    repo = ListingRepository(db_session)
    for ext in ("old", "screen", "gone", "closed", "unseen", "replaced", "untouched"):
        posted = NOW - timedelta(days=40) if ext == "old" else NOW
        source = "chotot" if ext == "unseen" else "telegram_archive"
        await repo.upsert_external(_catalog_card(ext, source=source, posted_at=posted))
    await db_session.commit()

    found = await db_session.execute(select(models.Listing.external_id, models.Listing.id))
    by_ext = {str(ext): int(listing_id) for ext, listing_id in found}
    assert await repo.expire(older_than=NOW - timedelta(days=30), limit=10) == 1
    await repo.apply_screen(by_ext["screen"], keep=False, note="мусор")
    await repo.deactivate_many([by_ext["gone"]], reason="liveness_deleted")
    await repo.deactivate_many([by_ext["closed"]], reason="liveness_closed")
    await repo.retire_unseen(
        "chotot", city="nha_trang", category="motorbike", seen={"other"}, reason="chotot_unseen"
    )
    await repo.deactivate(by_ext["replaced"])
    await db_session.commit()

    rows = {row.external_id: row for row in (await db_session.scalars(select(models.Listing)))}
    reasons = {ext: row.deactivated_reason for ext, row in rows.items()}
    assert reasons == {
        "old": "expired",
        "screen": "screen",
        "gone": "liveness_deleted",
        "closed": "liveness_closed",
        "unseen": "chotot_unseen",
        "replaced": "superseded",
        "untouched": None,
    }
    assert all(rows[ext].deactivated_at is not None for ext, why in reasons.items() if why)
    assert rows["untouched"].is_active and rows["untouched"].deactivated_at is None
