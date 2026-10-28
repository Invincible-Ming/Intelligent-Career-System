"""知识库元信息缓存：成功与失败都复用，状态接口不再每次等远端。"""
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services.ima_service import ImaService, ImaUnavailable


def service_with(name: str = "Career") -> ImaService:
    service = ImaService()
    service._library_id = lambda: "kb"
    service._post = AsyncMock(return_value={"infos": {"kb": {"name": name}}})
    return service


@pytest.mark.anyio
async def test_library_info_reuses_cached_result():
    service = service_with()
    first = await service.library_info()
    second = await service.library_info()
    assert first == {"name": "Career", "description": ""}
    assert second == first
    assert service._post.await_count == 1


@pytest.mark.anyio
async def test_cached_result_is_a_copy():
    service = service_with()
    first = await service.library_info()
    first["name"] = "被调用方改坏"
    assert (await service.library_info())["name"] == "Career"


@pytest.mark.anyio
async def test_failure_is_cached_too():
    service = ImaService()
    service._library_id = lambda: "kb"
    service._post = AsyncMock(side_effect=ImaUnavailable("ima 服务暂时不可用，请稍后重试"))
    for _ in range(2):
        with pytest.raises(ImaUnavailable, match="暂时不可用"):
            await service.library_info()
    assert service._post.await_count == 1


@pytest.mark.anyio
async def test_refresh_bypasses_cache():
    service = service_with()
    await service.library_info()
    await service.library_info(refresh=True)
    assert service._post.await_count == 2


@pytest.mark.anyio
async def test_zero_ttl_disables_cache(monkeypatch):
    monkeypatch.setattr(settings, "IMA_LIBRARY_CACHE_TTL", 0)
    service = service_with()
    await service.library_info()
    await service.library_info()
    assert service._post.await_count == 2
