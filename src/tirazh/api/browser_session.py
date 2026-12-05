import re
from hashlib import sha256
from secrets import token_urlsafe
from typing import overload

from fastapi import HTTPException, Request, Response

from ..storage.conversations import get_conversation_owner


COOKIE = "tirazh_browser"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
MAX_AGE = 180 * 24 * 60 * 60


@overload
def browser_key(request: Request, response: None = None) -> str | None: ...


@overload
def browser_key(request: Request, response: Response) -> str: ...


def browser_key(request: Request, response: Response | None = None) -> str | None:
    token = request.cookies.get(COOKIE, "")
    if not TOKEN.fullmatch(token):
        if response is None:
            return None
        token = token_urlsafe(32)
        response.set_cookie(
            COOKIE, token, max_age=MAX_AGE, httponly=True, secure=request.url.scheme == "https", samesite="lax",
        )
    return sha256(token.encode("ascii")).hexdigest()


def require_order_access(session_id: str, request: Request) -> None:
    owner = get_conversation_owner(session_id)
    if owner is not None and owner != browser_key(request):
        raise HTTPException(404, "Заказ недоступен в этом браузере.")
