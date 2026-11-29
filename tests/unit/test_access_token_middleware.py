import logging
import pathlib
import uuid
from collections.abc import AsyncGenerator

import fastapi
import pytest
import zapros
from dishka import make_async_container
from pydantic import SecretStr
from starlette._utils import get_route_path

from taskiq_dashboard import dependencies
from taskiq_dashboard.api.application import get_application
from taskiq_dashboard.api.middlewares import DEFAULT_TOKEN, AccessTokenMiddleware
from taskiq_dashboard.domain.repositories import AbstractTaskRepository
from taskiq_dashboard.domain.services import AbstractSchemaService
from taskiq_dashboard.infrastructure import get_settings


TOKEN = 'test-token'  # noqa: S105


@pytest.fixture(
    params=[('', ''), ('/prefix', ''), ('/prefix', '/prefix')],
    ids=['no-root', 'root-direct', 'root-proxied'],
)
def app_path(request: pytest.FixtureRequest) -> tuple[str, str]:
    """(root_path configured on the app, prefix the client puts in front of the URL)."""
    return request.param


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch, app_path: tuple[str, str]) -> AsyncGenerator[zapros.AsyncClient]:
    monkeypatch.setattr(get_settings().api, 'token', SecretStr(TOKEN))

    app = fastapi.FastAPI(root_path=app_path[0])

    @app.post('/api/tasks/{task_id}/queued')
    async def event(task_id: str, body: dict) -> dict:
        return {'ok': True}

    @app.get('/')
    async def index() -> dict:
        return {'ok': True}

    app.add_middleware(AccessTokenMiddleware)
    async with zapros.AsyncClient(handler=zapros.AsgiHandler(app=app), base_url='http://test') as client:
        yield client


@pytest.mark.parametrize(
    ('headers', 'expected_status'),
    [
        pytest.param({}, 401, id='missing'),
        pytest.param({'access-token': ''}, 401, id='empty'),
        pytest.param({'access-token': 'bad-token'}, 401, id='invalid'),
        pytest.param({'access-token': TOKEN}, 200, id='valid'),
    ],
)
async def test_api_requires_valid_token(
    client: zapros.AsyncClient,
    app_path: tuple[str, str],
    headers: dict[str, str],
    expected_status: int,
) -> None:
    response = await client.post(f'{app_path[1]}/api/tasks/1/queued', headers=headers, json={})

    assert response.status == expected_status


async def test_token_checked_before_body_is_parsed(client: zapros.AsyncClient, app_path: tuple[str, str]) -> None:
    response = await client.post(
        f'{app_path[1]}/api/tasks/1/queued',
        headers={'content-type': 'application/json'},
        body=b'{not json',
    )

    assert response.status == 401


async def test_unknown_api_path_requires_token(client: zapros.AsyncClient, app_path: tuple[str, str]) -> None:
    response = await client.get(f'{app_path[1]}/api/does-not-exist')

    assert response.status == 401


async def test_non_api_path_is_public(client: zapros.AsyncClient, app_path: tuple[str, str]) -> None:
    response = await client.get(f'{app_path[1]}/')

    assert response.status == 200


@pytest.mark.parametrize('headers', [{}, {'access-token': ''}, {'access-token': 'any'}])
async def test_empty_configured_token_rejects_everything(
    client: zapros.AsyncClient,
    app_path: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    monkeypatch.setattr(get_settings().api, 'token', SecretStr(''))

    response = await client.post(f'{app_path[1]}/api/tasks/1/queued', headers=headers, json={})

    assert response.status == 401


@pytest.fixture
async def real_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    app_path: tuple[str, str],
) -> AsyncGenerator[zapros.AsyncClient]:
    settings = get_settings()
    monkeypatch.setattr(settings.api, 'token', SecretStr(TOKEN))
    monkeypatch.setattr(settings, 'storage_type', 'sqlite')
    monkeypatch.setattr(settings.sqlite, 'file_path', str(tmp_path / 'tasks.db'))
    container = make_async_container(dependencies.TaskiqDashboardProvider())
    monkeypatch.setattr(dependencies, 'container', container)
    await (await container.get(AbstractSchemaService)).create_schema()

    app = get_application(root_path=app_path[0])
    app.state.broker = None
    app.state.scheduler = None
    async with zapros.AsyncClient(handler=zapros.AsgiHandler(app=app), base_url='http://test') as client:
        yield client
    await container.close()


@pytest.mark.parametrize(
    ('headers', 'expected_status'),
    [
        pytest.param({}, 401, id='missing'),
        pytest.param({'access-token': 'bad-token'}, 401, id='invalid'),
        pytest.param({'access-token': TOKEN}, 204, id='valid'),
    ],
)
async def test_real_app_event_endpoint_requires_token(
    real_app: zapros.AsyncClient,
    app_path: tuple[str, str],
    headers: dict[str, str],
    expected_status: int,
) -> None:
    task_id = uuid.uuid4()

    response = await real_app.post(
        f'{app_path[1]}/api/tasks/{task_id}/queued',
        headers=headers,
        json={'taskName': 'security-test', 'worker': 'test-worker', 'queuedAt': '2026-10-01T12:00:00Z'},
    )

    assert response.status == expected_status
    repository = await dependencies.container.get(AbstractTaskRepository)
    task = await repository.get_task_by_id(task_id)
    assert (task is not None) == (expected_status == 204)


@pytest.mark.parametrize('path', ['/', '/liveness', '/readiness'])
async def test_real_app_ui_and_health_checks_are_public(
    real_app: zapros.AsyncClient,
    app_path: tuple[str, str],
    path: str,
) -> None:
    response = await real_app.get(f'{app_path[1]}{path}')

    assert response.status == 200


@pytest.mark.parametrize(
    ('path', 'root_path'),
    [
        ('/api/x', ''),
        ('/prefix/api/x', '/prefix'),
        ('/prefix', '/prefix'),
        ('/prefixapi/x', '/prefix'),
        ('/other/api/x', '/prefix'),
    ],
)
def test_route_path_matches_starlette(path: str, root_path: str) -> None:
    scope = {'path': path, 'root_path': root_path}

    assert AccessTokenMiddleware._route_path(scope) == get_route_path(scope)


@pytest.mark.parametrize(
    ('token', 'expected_message'),
    [
        pytest.param(DEFAULT_TOKEN, 'default value', id='default'),
        pytest.param('', 'empty', id='empty'),
        pytest.param(TOKEN, None, id='custom'),
    ],
)
def test_insecure_token_is_reported_on_startup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    token: str,
    expected_message: str | None,
) -> None:
    monkeypatch.setattr(get_settings().api, 'token', SecretStr(token))

    with caplog.at_level(logging.WARNING, logger='taskiq_dashboard.api.middlewares'):
        AccessTokenMiddleware(app=fastapi.FastAPI())

    if expected_message is None:
        assert not caplog.records
    else:
        assert len(caplog.records) == 1
        assert expected_message in caplog.records[0].message
