"""Compatibility links from the retired Sniffer pages to the owner console."""

import re

from fastapi import Request, Response
from fastapi.responses import RedirectResponse

from sniffer.dashboard import auth

_PAGE = {
    "/": "sniffer",
    "/database": "sniffer:database",
    "/session": "sniffer:session",
    "/auth/telegram": "sniffer",
    "/logout": "sniffer",
}
_DETAIL = re.compile(r"/(requests|users)/([^/]+)")
_RETRY = re.compile(r"/rejects/[^/]+/retry")
_MAX_ID = 2**63 - 1


def _page(path: str) -> str | None:
    if match := _DETAIL.fullmatch(path):
        kind, raw_id = match.groups()
        if not re.fullmatch(r"0*[0-9]{1,19}", raw_id):
            return "sniffer"
        row_id = int(raw_id.lstrip("0") or "0")
        if not 1 <= row_id <= _MAX_ID:
            return "sniffer"
        return f"sniffer:{kind.removesuffix('s')}:{row_id}"
    return _PAGE.get(path)


def response(request: Request, console_url: str) -> Response | None:
    if not console_url:
        return None

    path = request.url.path.rstrip("/") or "/"
    if request.method in ("GET", "HEAD"):
        if path == "/static/database.js":
            return Response(status_code=410)
        if page := _page(path):
            redirect = RedirectResponse(f"{console_url}#{page}", status_code=302)
            if path == "/logout":
                redirect.delete_cookie(auth.COOKIE_NAME, path="/")
            return redirect
    elif request.method == "POST":
        if path in ("/session/start", "/session/verify"):
            return RedirectResponse(f"{console_url}#sniffer:session", status_code=303)
        if _RETRY.fullmatch(path):
            return RedirectResponse(f"{console_url}#sniffer:database", status_code=303)

    return None
