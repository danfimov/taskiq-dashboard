import hmac
from typing import Final

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from taskiq_dashboard.infrastructure import get_settings


PROTECTED_PREFIX: Final[str] = '/api/'
TOKEN_HEADER: Final[bytes] = b'access-token'


class AccessTokenMiddleware:
    """Require a valid `access-token` header for every request under `/api/`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _route_path(scope: Scope) -> str:
        """Return the path the router will match against."""
        path: str = scope['path']
        root_path: str = scope.get('root_path', '')
        if root_path and path.startswith(root_path):
            if path == root_path:
                return ''
            if path[len(root_path)] == '/':
                return path[len(root_path) :]
        return path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or not self._route_path(scope).startswith(PROTECTED_PREFIX):
            await self.app(scope, receive, send)
            return

        token = next((value for name, value in scope['headers'] if name == TOKEN_HEADER), None)
        expected = get_settings().api.token.get_secret_value().encode()
        if not token or not expected or not hmac.compare_digest(token, expected):
            response = JSONResponse({'detail': 'Invalid access token'}, status_code=401)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
