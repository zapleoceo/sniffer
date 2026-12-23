"""ORM-зеркало `infra/sql/001_init.sql`.

Схему создаёт SQL-файл, а не `metadata.create_all`: DDL с расширениями,
GIN-индексами и `vector(1024)` в декларативных моделях выражается хуже, чем
обычным SQL, а два источника правды про схему — гарантированный дрейф. Модели
существуют ради запросов: имя колонки проверяется импортом, а не опечаткой в
строке.

Отсюда правило: изменение здесь идёт вместе с правкой DDL, а
`tests/test_db_models.py` сверяет имена таблиц и колонок прямо с SQL-файлом —
без базы, поэтому дрейф ловится на любой машине.

Разбиение по модулям повторяет разделы самого DDL: источники, разведка чатов,
предложения, клиенты и паспорта, подписки и доставка, очередь.
Разбиение по модулям повторяет разделы самого DDL: источники, предложения,
клиенты и паспорта, подписки и доставка, очередь, наблюдаемость и сессии.
"""

from sniffer.db.models.base import EMBEDDING_DIM, Base, BigIdMixin
from sniffer.db.models.billing import BillingEvent, UserConsent
from sniffer.db.models.catalog import (
    broker_agent_prompts,
    catalog_agent_settings,
    coverage,
    observations,
    publications,
)
from sniffer.db.models.catalog_watches import (
    catalog_watch_credentials,
    catalog_watch_delivered,
    catalog_watch_history,
    catalog_watches,
)
from sniffer.db.models.clients import Passport, PassportEvent, User
from sniffer.db.models.delivery import Notification, Outbox, Payment, Subscription
from sniffer.db.models.discovery import (
    ChatCandidate,
    ChatExclusionEvent,
    ChatJoinEvent,
    ChatReject,
    ChatRejectRetry,
)
from sniffer.db.models.jobs import Job
from sniffer.db.models.listings import Listing, ListingCleanupEvent, ListingMedia
from sniffer.db.models.news import news_processing
from sniffer.db.models.observability import (
    BrokerCall,
    ClientRequest,
    DialogMessage,
    TelegramSession,
)
from sniffer.db.models.proposals import proposals
from sniffer.db.models.quota import OfferView, QuotaPeriod
from sniffer.db.models.sources import Chat, RawMessage, Seller
from sniffer.db.models.tabs import SearchTab

__all__ = [
    "EMBEDDING_DIM",
    "Base",
    "BigIdMixin",
    "BillingEvent",
    "BrokerCall",
    "Chat",
    "ChatCandidate",
    "ChatExclusionEvent",
    "ChatJoinEvent",
    "ChatReject",
    "ChatRejectRetry",
    "ClientRequest",
    "DialogMessage",
    "Job",
    "Listing",
    "ListingCleanupEvent",
    "ListingMedia",
    "Notification",
    "OfferView",
    "Outbox",
    "Passport",
    "PassportEvent",
    "Payment",
    "QuotaPeriod",
    "RawMessage",
    "SearchTab",
    "Seller",
    "Subscription",
    "TelegramSession",
    "User",
    "UserConsent",
    "broker_agent_prompts",
    "catalog_agent_settings",
    "catalog_watch_credentials",
    "catalog_watch_delivered",
    "catalog_watch_history",
    "catalog_watches",
    "coverage",
    "news_processing",
    "observations",
    "proposals",
    "publications",
]
