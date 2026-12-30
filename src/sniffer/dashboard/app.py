"""Веб-интерфейс владельца: маршруты и границы доступа.

Каждый маршрут с данными начинается с `_require_owner`. Это не декоратор и не
зависимость FastAPI намеренно: явный первый вызов в теле функции видно глазами
при чтении диффа, а забытая зависимость в списке параметров — нет.

Ошибки наружу отдаются обобщёнными: подробности уходят в лог. Страница
показывает переписку клиентов, и текст исключения на ней — это подсказка о
внутреннем устройстве тому, кто её увидеть не должен.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import Cookie, FastAPI, Form, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from sniffer.catalog_mcp.address import HOSTS, MOUNT, OWNER_PATH, PERSONAL_PATH, PUBLIC_HOST
from sniffer.catalog_mcp.server import make_server
from sniffer.catalog_mcp.watch_tools import bearer_token
from sniffer.config import get_settings
from sniffer.dashboard import auth, data, inventory, legacy_redirect, owner_mcp, reauth, views
from sniffer.dashboard.html import error_page, esc, login_page
from sniffer.db.engine import session_scope
from sniffer.db.repositories.catalog_watches import CatalogWatchRepository
from sniffer.domain.reject_retry import RetryCode, RetryResult, RetryStatus

log = structlog.get_logger(__name__)

OwnerCookie = Annotated[str | None, Cookie(alias=auth.COOKIE_NAME)]
CallNext = Callable[[Request], Awaitable[Response]]

# Второй рубеж после экранирования. Экранирование — основной механизм, но оно
# отменяется одной забытой строкой, а CSP не отменяется ничем: даже прошедший
# скрипт не сможет ни выполниться, ни отправить переписку клиентов наружу.
#
# Что откуда: скрипт виджета — с telegram.org, кнопка виджета — iframe с
# oauth.telegram.org, аватарки — с t.me. Больше внешних источников на странице
# нет. `frame-ancestors 'none'` запрещает встраивать НАС; `form-action 'self'` —
# отправлять наши формы на чужой домен.
CSP = "; ".join(
    (
        "default-src 'self'",
        # Не весь telegram.org, а ровно файл виджета: разрешённый origin — это
        # разрешение на любой скрипт, который там когда-нибудь окажется. Путь
        # без `?22` намеренно: CSP сверяет путь, query-строку игнорируя.
        "script-src 'self' https://telegram.org/js/telegram-widget.js",
        # 'unsafe-inline' только для стилей: они лежат в <style> самой страницы.
        # Для скриптов inline не разрешён — там он и опасен.
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: https://t.me https://telegram.org",
        "frame-src https://oauth.telegram.org",
        "connect-src 'self'",
        "form-action 'self'",
        "base-uri 'none'",
        "object-src 'none'",
        "frame-ancestors 'none'",
    )
)

SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # Ссылки в карточках ведут на чужие сайты; адрес страницы владельца им
    # знать незачем.
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    # Страница с перепиской клиентов не должна лежать в кэше прокси или
    # оставаться в истории браузера после выхода.
    "Cache-Control": "no-store",
}


# Что сказать после успешного POST повтора. Ключи — закрытый набор: значение из
# query-строки в страницу не попадает, только выбор из этих двух текстов.
RETRY_NOTES = {
    RetryStatus.CREATED.value: "Поставлено в очередь. Ничего не отправлено в Telegram: "
    "вступит joiner по своим лимитам.",
    RetryStatus.REPLAYED.value: "Эта форма уже была принята — вторая попытка не заведена.",
}

# Код отказа правила → статус ответа. Всё, чего здесь нет, — 409: «понятно, но нельзя».
REFUSAL_STATUS = {
    RetryCode.DAILY_LIMIT: 429,
    RetryCode.NOT_FOUND: 404,
    RetryCode.BAD_KEY: 400,
}


STATIC_DIR = Path(__file__).parent / "static"


def _wants_json(request: Request) -> bool:
    """Скрипт страницы просит JSON; обычная форма без JS получает редирект и HTML."""
    return "application/json" in request.headers.get("accept", "")


def _json(status: int, payload: dict[str, str], headers: dict[str, str] | None = None) -> Response:
    return JSONResponse(
        payload, status_code=status, headers={**SECURITY_HEADERS, **(headers or {})}
    )


class Unauthorized(Exception):
    """Cookie нет или она недействительна — показываем только вход."""


def _require_owner(cookie: str | None) -> None:
    if not auth.is_owner_session(cookie):
        raise Unauthorized


def _html(body: str, status: int = 200) -> HTMLResponse:
    """Единственный конструктор HTML-ответа — и он же ставит заголовки.

    Одного middleware не хватает: обработчик неожиданных исключений живёт в
    `ServerErrorMiddleware`, а она в Starlette стоит СНАРУЖИ пользовательских
    middleware, и её ответ через них не проходит. Проверено: страница 500
    приезжала с одним `content-type`. Поэтому заголовки ставятся здесь, а
    middleware остаётся для редиректов и JSON.
    """
    return HTMLResponse(body, status_code=status, headers=dict(SECURITY_HEADERS))


def create_app() -> FastAPI:
    # Документацию OpenAPI выключаем: описывать наружу нечего, а /docs — это
    # ещё одна страница, которая обязана быть закрытой, и однажды не будет.
    catalog = make_server()
    personal = make_server(personal=True)
    owner = owner_mcp.make_server()
    catalog_http = catalog.streamable_http_app()
    catalog_http.router.routes.extend(personal.streamable_http_app().router.routes)
    catalog_http.router.routes.extend(owner.streamable_http_app().router.routes)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with (
            catalog.session_manager.run(),
            personal.session_manager.run(),
            owner.session_manager.run(),
        ):
            yield

    app = FastAPI(
        title="SnifferBot dashboard",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.mount(MOUNT, catalog_http)
    auth_slots = asyncio.Semaphore(2)

    @app.middleware("http")
    async def _headers(request: Request, call_next: CallNext) -> Response:
        """Заголовки на КАЖДЫЙ ответ, включая страницы ошибок и редиректы.

        Middleware, а не установка в каждом хендлере: забытый хендлер — это
        страница без CSP, и заметить это по диффу невозможно.
        """
        if request.url.path.rstrip("/") == MOUNT + OWNER_PATH:
            if request.url.hostname not in HOSTS:
                return _json(421, {"error": "Invalid Host header."})
            if not owner_mcp.authorized(bearer_token(request)):
                return _json(
                    401, {"error": "Owner MCP key required."}, {"WWW-Authenticate": "Bearer"}
                )
        if request.url.path == MOUNT + PERSONAL_PATH:
            if request.url.hostname not in HOSTS:
                return _json(421, {"error": "Invalid Host header."})
            if (origin := request.headers.get("origin")) and origin != f"https://{PUBLIC_HOST}":
                return _json(403, {"error": "Invalid Origin header."})
            token = bearer_token(request)
            if not token:
                return _json(
                    401, {"error": "Personal MCP key required."}, {"WWW-Authenticate": "Bearer"}
                )
            try:
                async with asyncio.timeout(2), auth_slots, session_scope() as session:
                    chat = await CatalogWatchRepository(session).authenticate(token)
            except Exception:
                return _json(503, {"error": "Watch management temporarily unavailable."})
            if chat is None:
                return _json(
                    401, {"error": "Invalid personal MCP key."}, {"WWW-Authenticate": "Bearer"}
                )
        response = legacy_redirect.response(request, get_settings().dashboard_vera_console_url)
        if response is None:
            response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(Unauthorized)
    async def _unauthorized(request: Request, _exc: Unauthorized) -> Response:
        # 401 с страницей входа: неавторизованный не видит ни строки данных.
        if _wants_json(request):
            return _json(
                401, {"status": "error", "message": "сессия истекла — откройте страницу заново"}
            )
        return _html(login_page(get_settings().bot_username), status=401)

    @app.exception_handler(auth.AuthError)
    async def _auth_failed(request: Request, exc: auth.AuthError) -> Response:
        log.warning("dashboard.auth_failed", status=exc.status, reason=exc.message)
        if _wants_json(request):
            return _json(exc.status, {"status": "error", "message": exc.message})
        return _html(error_page(exc.status, exc.message), status=exc.status)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> HTMLResponse:
        log.exception("dashboard.failed", path=request.url.path, kind=type(exc).__name__)
        return _html(error_page(500, "Внутренняя ошибка. Подробности в логе сервиса."), status=500)

    @app.get("/healthz")
    async def healthz() -> dict[str, object]:
        """Проверка деплоем по HTTP. Без данных и без авторизации.

        Отвечает только «процесс жив и настроен»: чего не хватает — именами из
        `.env`. Ни базы, ни секретов здесь не видно.
        """
        return {"status": "ok", "missing": auth.missing_settings()}

    @app.get("/static/database.js")
    async def database_script() -> Response:
        """Скрипт страницы «База»: секретов нет, поэтому без входа."""
        return Response(
            (STATIC_DIR / "database.js").read_text(encoding="utf-8"),
            media_type="text/javascript; charset=utf-8",
            headers=dict(SECURITY_HEADERS),
        )

    @app.get("/", response_class=HTMLResponse)
    async def overview(sniffer_owner: OwnerCookie = None) -> HTMLResponse:
        _require_owner(sniffer_owner)
        return _html(views.overview_page(await data.overview()))

    @app.get("/database", response_class=HTMLResponse)
    async def database(
        retry: Annotated[str, Query()] = "", sniffer_owner: OwnerCookie = None
    ) -> HTMLResponse:
        """Что накоплено в базе. Тот же страж владельца, что и у остальных."""
        _require_owner(sniffer_owner)
        text = RETRY_NOTES.get(retry)
        note = f"<p class='good'>{esc(text)}</p>" if text else ""
        return _html(
            inventory.inventory_page(await data.inventory(), csrf=auth.issue_csrf(), note=note)
        )

    @app.post("/rejects/{key}/retry", response_class=HTMLResponse)
    async def reject_retry(
        request: Request,
        key: str,
        csrf: Annotated[str, Form()] = "",
        request_id: Annotated[str, Form()] = "",
        sniffer_owner: OwnerCookie = None,
    ) -> Response:
        """Повтор ОДНОГО временного отказа. Массового маршрута нет и не будет.

        Порядок: сессия (401) → CSRF (403) → правила под замком в репозитории
        (404/409/429). Каждое действие, в том числе отказанное, оставляет строку в логе.
        """
        _require_owner(sniffer_owner)
        try:
            _require_csrf(csrf)
        except auth.AuthError:
            log.warning("dashboard.reject_retry_denied", key=key, reason="csrf")
            raise
        result = await data.request_retry(
            key, idempotency_key=request_id, requested_by=auth.owner_id()
        )
        log.info(
            "dashboard.reject_retry",
            key=key,
            status=result.status.value,
            code=result.decision.code.value,
            attempt=result.record.id if result.record else None,
        )
        return _retry_response(result, as_json=_wants_json(request))

    @app.get("/auth/telegram", response_class=HTMLResponse)
    async def telegram_login(request: Request) -> Response:
        """Возврат от Telegram Login Widget. Подпись обязательна.

        Cookie ставится только после того, как подпись проверена И id совпал с
        владельцем: чужой аккаунт получает 403, а не пустую страницу.
        """
        auth.authorize_widget(dict(request.query_params))
        token, ttl = auth.issue_session()
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            auth.COOKIE_NAME,
            token,
            max_age=ttl,
            httponly=True,
            # Secure: снаружи сюда ходят только через HTTPS (Cloudflare → nginx).
            secure=True,
            # Lax, а не None: cookie не уезжает с кросс-сайтовым POST, и это
            # уже само по себе половина защиты от CSRF на форме сессии.
            samesite="lax",
            path="/",
        )
        log.info("dashboard.owner_logged_in")
        return response

    @app.get("/logout")
    async def logout() -> Response:
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(auth.COOKIE_NAME, path="/")
        return response

    @app.get("/requests/{request_id}", response_class=HTMLResponse)
    async def request_detail(request_id: int, sniffer_owner: OwnerCookie = None) -> HTMLResponse:
        _require_owner(sniffer_owner)
        detail = await data.request_detail(request_id)
        if detail is None:
            return _html(error_page(404, "Такого запроса нет."), status=404)
        return _html(views.request_page(detail))

    @app.get("/users/{user_id}", response_class=HTMLResponse)
    async def user_detail(user_id: int, sniffer_owner: OwnerCookie = None) -> HTMLResponse:
        _require_owner(sniffer_owner)
        detail = await data.user_detail(user_id)
        if detail is None:
            return _html(error_page(404, "Такого клиента нет."), status=404)
        return _html(views.user_page(detail))

    @app.get("/session", response_class=HTMLResponse)
    async def session_view(sniffer_owner: OwnerCookie = None) -> HTMLResponse:
        _require_owner(sniffer_owner)
        return _html(await _session_page())

    @app.post("/session/start", response_class=HTMLResponse)
    async def session_start(
        phone: Annotated[str, Form()] = "",
        csrf: Annotated[str, Form()] = "",
        sniffer_owner: OwnerCookie = None,
    ) -> HTMLResponse:
        _require_owner(sniffer_owner)
        _require_csrf(csrf)
        try:
            flow_id = await reauth.start(phone)
        except reauth.ReauthError as exc:
            return _html(await _session_page(note=_bad(str(exc))), status=400)
        return _html(views.code_form(flow_id, csrf=auth.issue_csrf()))

    @app.post("/session/verify", response_class=HTMLResponse)
    async def session_verify(
        flow_id: Annotated[str, Form()] = "",
        code: Annotated[str, Form()] = "",
        password: Annotated[str, Form()] = "",
        csrf: Annotated[str, Form()] = "",
        sniffer_owner: OwnerCookie = None,
    ) -> HTMLResponse:
        """Код и пароль живут только внутри этого вызова: ни лога, ни ответа."""
        _require_owner(sniffer_owner)
        _require_csrf(csrf)
        try:
            phone = await reauth.verify(flow_id, code=code, password=password)
        except reauth.NeedsPassword:
            return _html(
                views.code_form(
                    flow_id,
                    csrf=auth.issue_csrf(),
                    password=True,
                    note="<p class='mute'>У аккаунта включён облачный пароль.</p>",
                )
            )
        except reauth.ReauthError as exc:
            return _html(
                views.code_form(
                    flow_id,
                    csrf=auth.issue_csrf(),
                    password=reauth.needs_password(flow_id),
                    note=_bad(str(exc)),
                ),
                status=400,
            )
        return _html(
            await _session_page(
                note=f"<p class='good'>Сессия сохранена для {esc(phone)}. "
                "Коллектор подхватит её сам на ближайшем перезапуске.</p>"
            )
        )

    return app


def _retry_response(result: RetryResult, *, as_json: bool = False) -> Response:
    if result.status is not RetryStatus.REFUSED:
        if as_json:
            note = RETRY_NOTES.get(result.status.value, "Принято.")
            return _json(200, {"status": result.status.value, "message": note})
        return RedirectResponse(f"/database?retry={result.status.value}", status_code=303)
    status = REFUSAL_STATUS.get(result.decision.code, 409)
    message = result.decision.message
    headers = dict(SECURITY_HEADERS)
    until = result.decision.available_at
    if until is not None:
        message += f" Доступно с {until:%Y-%m-%d %H:%M} UTC."
        if status == 429:
            wait = int((until - datetime.now(UTC)).total_seconds())
            headers["Retry-After"] = str(max(wait, 1))
    if as_json:
        return _json(
            status,
            {"status": "refused", "message": message},
            {"Retry-After": headers["Retry-After"]} if "Retry-After" in headers else None,
        )
    return HTMLResponse(error_page(status, message), status_code=status, headers=headers)


def _require_csrf(token: str) -> None:
    if not auth.is_valid_csrf(token):
        raise auth.AuthError(403, "форма устарела — откройте страницу заново")


async def _session_page(note: str = "") -> str:
    return views.session_page(
        await data.session_states(),
        csrf=auth.issue_csrf(),
        phone=get_settings().tg_phone,
        note=note,
    )


def _bad(message: str) -> str:
    return f"<p class='bad'>{esc(message)}</p>"
