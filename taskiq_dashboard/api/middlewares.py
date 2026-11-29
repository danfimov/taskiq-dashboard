import hmac
from logging import getLogger
from typing import Final

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from taskiq_dashboard.infrastructure import APISettings, get_settings


logger = getLogger(__name__)

DEFAULT_TOKEN: Final[str] = APISettings.model_fields['token'].default.get_secret_value()
PROTECTED_PREFIX: Final[str] = '/api/'
TOKEN_HEADER: Final[bytes] = b'access-token'


class AccessTokenMiddleware:
    """Require a valid `access-token` header for every request under `/api/`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._warn_about_insecure_token()

    @staticmethod
    def _warn_about_insecure_token() -> None:
        token = get_settings().api.token.get_secret_value()
        if not token:
            logger.warning('API token is empty: all requests to /api/ will be rejected')
        elif token == DEFAULT_TOKEN:
            logger.warning(
                'API token is set to the default value. Anyone can send task events to the dashboard: '
                'set TASKIQ_DASHBOARD__API__TOKEN to a secret value',
            )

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
