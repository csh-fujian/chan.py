"""接口层测试夹具：ASGI 客户端与「已登录用户」依赖覆盖。

- ``client``：httpx.AsyncClient + ASGITransport（不触发 lifespan，避免真实调度）。
- ``login``：覆盖 ``auth.get_current_user``，返回可自定义的用户字典；测试通过
  ``login(is_admin=False, perms=["menu:alerts"])`` 模拟不同角色。
- ``user_header`` / ``viewer_header``：两种常用身份（管理员 / 无权限只读用户）。
"""

from __future__ import annotations

import httpx
import pytest

from WebAPI import auth
from WebAPI.app import app


def _user(**overrides) -> dict:
    user = {
        "id": 1,
        "username": "admin",
        "nickname": "Admin",
        "role": "admin",
        "status": "active",
        "perms": [],
        "is_admin": True,
    }
    user.update(overrides)
    return user


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


@pytest.fixture
def login():
    """把当前请求用户替换为给定字典；返回可直接使用的认证头。"""
    overrides = app.dependency_overrides

    def _login(**overrides_kw):
        overrides[auth.get_current_user] = lambda: _user(**overrides_kw)
        return {"Authorization": "Bearer test-token"}

    yield _login
    overrides.pop(auth.get_current_user, None)


@pytest.fixture
def user_header(login):
    """管理员：全部权限放行。"""
    return login()


@pytest.fixture
def viewer_header(login):
    """只读用户：无任何权限码，用于 403 断言。"""
    return login(is_admin=False, role="viewer", perms=[])
