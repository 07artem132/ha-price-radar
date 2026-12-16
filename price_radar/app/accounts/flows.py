from datetime import datetime
from typing import Any, NamedTuple, Protocol


class LoginNeedsLogout(Exception):
    pass


class LoginResult(NamedTuple):
    secret: dict
    label: str
    expires_at: datetime | None


class LoginPage(Protocol):
    url: str

    async def evaluate(self, js: str) -> Any: ...

    async def cookies(self) -> list[dict]: ...


class LoginFlow(Protocol):
    async def begin(self) -> str: ...

    async def check(self, page: LoginPage) -> LoginResult | None: ...
