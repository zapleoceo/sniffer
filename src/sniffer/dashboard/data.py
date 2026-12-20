"""Чтение данных для страниц. Только через репозитории, без единой строки SQL.

Всё в этом модуле — свои данные. В брокер за расходами не ходим: страница,
зависящая от доступности чужого сервиса, покажет пустоту ровно тогда, когда на
неё смотрят из-за инцидента (docs/dashboard.md).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from sniffer.config import get_settings
from sniffer.db.engine import session_scope
from sniffer.db.repositories.broker_calls import BrokerCallRepository
from sniffer.db.repositories.chats import ChatRepository
from sniffer.db.repositories.collection_tasks import (
    CollectionDeliveryState,
    CollectionTaskRepository,
)
from sniffer.db.repositories.dialog import DialogRepository
from sniffer.db.repositories.discovery import (
    CandidateRepository,
    JoinLedgerRepository,
    RejectRepository,
)
from sniffer.db.repositories.raw_messages import RawMessageRepository
from sniffer.db.repositories.reject_retries import RejectRetryRepository
from sniffer.db.repositories.requests import ClientRequestRepository
from sniffer.db.repositories.stats import StatsRepository
from sniffer.db.repositories.telegram_sessions import TelegramSessionRepository
from sniffer.db.repositories.users import UserRepository
from sniffer.domain import reject_reasons
from sniffer.domain.records import (
    BrokerCall,
    CandidateState,
    Chat,
    ClientRequest,
    DialogMessage,
    JoinEvent,
    JoinLimits,
    RawMessage,
    RejectedCandidate,
    SessionState,
    User,
)
from sniffer.domain.reject_reasons import RejectClass
from sniffer.domain.reject_retry import RetryOffer, RetryRecord, RetryResult

# Потолок вступлений и окно — из единственного места, где они записаны
# (правила CLAUDE.md переписаны в `telegram_discover_reference`). Это
# единственное обращение дашборда за пределы `db`, и сделано оно осознанно:
# страница обязана показывать «2 из 10», а свой экземпляр числа 10 здесь
# означал бы, что после смены лимита страница ещё месяц врёт уверенным тоном.
# Модуль чистый — константы и протоколы, ни сети, ни базы (architecture.md, 5).
from sniffer.sources.telegram_discover_reference import (
    JOIN_WINDOW,
    MAX_JOINS_PER_DAY,
    MAX_TRACKED_CHATS,
)

# Сколько строк лога показываем на обзоре. Больше на одну страницу не нужно, а
# «показать всё» на растущей таблице — это способ уронить страницу через год.
RECENT_REQUESTS = 50
DIALOG_TAIL = 60
# Наполнение базы: сколько строк показываем на странице «База». Реестр целиком
# (его потолок и так 50 чатов), очередь целиком, а сырьё и журналы — хвостом:
# они растут без предела, и «показать всё» здесь означает уронить страницу.
INVENTORY_CHATS = 200
INVENTORY_QUEUE = 100
INVENTORY_TAIL = 30
# Временных отказов (кандидатов на повтор) показываем с запасом: их мало, а потерять
# нужный за хвостом «последних 30» нельзя.
INVENTORY_RETRYABLE = 50
INVENTORY_RETRIES = 20
# Потолок строк скрытого блока (на проде 217 на 23.10); число в заголовке — настоящий count.
INVENTORY_HIDDEN_REJECTS = 500


@dataclass(slots=True)
class RequestRow:
    """Строка лога запросов вместе со своими расходами."""

    request: ClientRequest
    tokens: int = 0
    cost_usd: Decimal = Decimal(0)


@dataclass(slots=True)
class Overview:
    stats: dict[str, int] = field(default_factory=dict)
    request_totals: dict[str, int] = field(default_factory=dict)
    cost_totals: dict[str, object] = field(default_factory=dict)
    users: list[User] = field(default_factory=list)
    requests_by_user: dict[int, int] = field(default_factory=dict)
    requests: list[RequestRow] = field(default_factory=list)
    session: SessionState | None = None


@dataclass(slots=True)
class ChatRow:
    """Чат реестра вместе с тем, сколько сырья он уже принёс."""

    chat: Chat
    harvested: int = 0


@dataclass(slots=True)
class Inventory:
    """Что накоплено в базе — снимок для страницы «База».

    Одна структура на всю страницу, а не запрос на секцию: смысл страницы в
    том, чтобы увидеть наполнение целиком и одним моментом времени. Числа из
    разных снимков («чатов 3, сырья 0») отвечали бы на вопрос неправильно.
    """

    stats: dict[str, int] = field(default_factory=dict)
    chats: list[ChatRow] = field(default_factory=list)
    candidates: list[CandidateState] = field(default_factory=list)
    candidate_counts: dict[str, int] = field(default_factory=dict)
    joins: list[JoinEvent] = field(default_factory=list)
    limits: JoinLimits | None = None
    join_ceiling: int = MAX_JOINS_PER_DAY
    rejects: list[RejectedCandidate] = field(default_factory=list)
    # Настоящий счёт по причинам. `rejects` — лишь хвост в INVENTORY_TAIL строк,
    # и по его длине считать нельзя: карточка «отклонено» годами показывала 30
    # при полутора тысячах строк в таблице.
    reject_counts: dict[str, int] = field(default_factory=dict)
    # Старые `unresolved` (до reject_reasons.HIDDEN_UNRESOLVED_BEFORE): скрыты под
    # свёрнутым блоком, не удалены. `rejects` их уже не содержит; `reject_counts` — содержит.
    hidden_rejects: list[RejectedCandidate] = field(default_factory=list)
    hidden_rejects_count: int = 0
    # Повтор отказа (docs/dashboard.md, «Повтор отказа»): временные отказы целиком, а не
    # только те, что попали в хвост; решение правила на каждый; журнал попыток.
    temporary_rejects: list[RejectedCandidate] = field(default_factory=list)
    retry_offers: dict[str, RetryOffer] = field(default_factory=dict)
    retries: list[RetryRecord] = field(default_factory=list)
    retries_today: int = 0
    # Сколько чатов отслеживается и где потолок: предупреждение берётся отсюда, а не
    # из зашитых чисел (потолок уже менялся с 50 до 200).
    tracked_chats: int = 0
    chat_cap: int = MAX_TRACKED_CHATS
    raw: list[RawMessage] = field(default_factory=list)
    collection_deliveries: list[CollectionDeliveryState] = field(default_factory=list)


@dataclass(slots=True)
class RequestDetail:
    row: RequestRow
    user: User | None
    dialog: list[DialogMessage] = field(default_factory=list)
    calls: list[BrokerCall] = field(default_factory=list)


@dataclass(slots=True)
class UserDetail:
    user: User
    dialog: list[DialogMessage] = field(default_factory=list)


async def overview(*, bounded_raw_count: bool = False) -> Overview:
    """Всё, что показывает главная. Одна сессия — один снимок состояния."""
    async with session_scope() as session:
        requests = await ClientRequestRepository(session).recent(limit=RECENT_REQUESTS)
        costs = await BrokerCallRepository(session).cost_by_request(
            [request.id for request in requests]
        )
        snapshot = Overview(
            stats=await StatsRepository(session).summary(include_raw=not bounded_raw_count),
            request_totals=await ClientRequestRepository(session).totals(),
            cost_totals=await BrokerCallRepository(session).totals(),
            users=await UserRepository(session).recent(),
            requests_by_user=await ClientRequestRepository(session).counts_by_user(),
            requests=[_row(request, costs) for request in requests],
            session=await TelegramSessionRepository(session).active_state(),
        )
    if bounded_raw_count:
        # Under I/O pressure an exact count can take longer than all the other
        # overview queries together. Keep its timeout outside the main snapshot.
        try:
            async with asyncio.timeout(2), session_scope() as session:
                snapshot.stats["raw_messages"] = await StatsRepository(session).raw_total()
        except TimeoutError:
            pass
    return snapshot


async def inventory(*, now: datetime | None = None) -> Inventory:
    """Наполнение базы одним снимком: реестр, очередь, журналы, сырьё."""
    moment = now or datetime.now(UTC)
    async with session_scope() as session:
        harvested = await RawMessageRepository(session).counts_by_chat()
        chats = await ChatRepository(session).list_all(limit=INVENTORY_CHATS)
        limits = await JoinLedgerRepository(session).state(moment, window=JOIN_WINDOW)
        temporary = await RejectRepository(session).by_reasons(
            reject_reasons.reasons_of(RejectClass.TEMPORARY), limit=INVENTORY_RETRYABLE
        )
        retries = RejectRetryRepository(session)
        return Inventory(
            stats=await StatsRepository(session).summary(raw_total=sum(harvested.values())),
            chats=[ChatRow(chat=chat, harvested=harvested.get(chat.tg_id, 0)) for chat in chats],
            candidates=await CandidateRepository(session).snapshot(
                limit=INVENTORY_QUEUE, policy=get_settings().join_priority
            ),
            candidate_counts=await CandidateRepository(session).counts_by_status(),
            joins=await JoinLedgerRepository(session).recent_events(limit=INVENTORY_TAIL),
            limits=limits,
            temporary_rejects=temporary,
            retry_offers=await retries.offers(
                [(item.key, item.reason) for item in temporary], moment, limits.blocked_until
            ),
            retries=await retries.recent(limit=INVENTORY_RETRIES),
            retries_today=await retries.used_in_window(moment),
            tracked_chats=await ChatRepository(session).count(),
            rejects=await RejectRepository(session).recent(
                limit=INVENTORY_TAIL, hide_unresolved_before=reject_reasons.HIDDEN_UNRESOLVED_BEFORE
            ),
            hidden_rejects=await RejectRepository(session).old_unresolved(
                reject_reasons.HIDDEN_UNRESOLVED_BEFORE, limit=INVENTORY_HIDDEN_REJECTS
            ),
            hidden_rejects_count=await RejectRepository(session).count_old_unresolved(
                reject_reasons.HIDDEN_UNRESOLVED_BEFORE
            ),
            reject_counts=await RejectRepository(session).counts_by_reason(),
            raw=await RawMessageRepository(session).recent(limit=INVENTORY_TAIL),
            collection_deliveries=await CollectionTaskRepository(session).recent_deliveries(
                limit=INVENTORY_TAIL
            ),
        )


async def request_retry(
    key: str, *, idempotency_key: str, requested_by: int, now: datetime | None = None
) -> RetryResult:
    """Повтор одного отказа. Правила и замок — в репозитории; здесь граница транзакции.

    Коммит и при отказе: «закрыть завершённые попытки» внутри запроса — настоящая
    запись, а откат от исключения делает `session_scope`.
    """
    moment = now or datetime.now(UTC)
    async with session_scope() as session:
        result = await RejectRetryRepository(session).request(
            key, idempotency_key=idempotency_key, requested_by=requested_by, now=moment
        )
        await session.commit()
        return result


async def request_detail(request_id: int) -> RequestDetail | None:
    async with session_scope() as session:
        request = await ClientRequestRepository(session).get(request_id)
        if request is None:
            return None
        costs = await BrokerCallRepository(session).cost_by_request([request_id])
        return RequestDetail(
            row=_row(request, costs),
            user=await UserRepository(session).get(request.user_id),
            dialog=await DialogRepository(session).by_request(request_id),
            calls=await BrokerCallRepository(session).by_request(request_id),
        )


async def user_detail(user_id: int) -> UserDetail | None:
    async with session_scope() as session:
        user = await UserRepository(session).get(user_id)
        if user is None:
            return None
        return UserDetail(
            user=user,
            dialog=await DialogRepository(session).by_user(user_id, limit=DIALOG_TAIL),
        )


async def session_states() -> list[SessionState]:
    async with session_scope() as session:
        return await TelegramSessionRepository(session).states()


async def save_session(phone: str, session_string: str) -> None:
    async with session_scope() as session:
        await TelegramSessionRepository(session).save(phone, session_string)
        await session.commit()


def _row(request: ClientRequest, costs: dict[int, tuple[int, Decimal]]) -> RequestRow:
    tokens, cost = costs.get(request.id, (0, Decimal(0)))
    return RequestRow(request=request, tokens=tokens, cost_usd=cost)
