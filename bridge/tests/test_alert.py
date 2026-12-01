"""静默提示（/alert、/alert/clear）单测。"""

import pytest

import bridge.server as server


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code


class FakeAsyncClient:
    """替身：记录请求 URL，按脚本返回响应或抛异常。"""

    requests = []
    script = []

    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url):
        FakeAsyncClient.requests.append(url)
        action = FakeAsyncClient.script.pop(0)
        if isinstance(action, Exception):
            raise action
        return action


@pytest.fixture(autouse=True)
def _fake_http(monkeypatch):
    FakeAsyncClient.requests = []
    FakeAsyncClient.script = []
    monkeypatch.setattr(server.httpx, "AsyncClient", FakeAsyncClient)
    yield
    FakeAsyncClient.requests = []
    FakeAsyncClient.script = []


@pytest.mark.asyncio
async def test_post_alert_disabled_without_url(monkeypatch):
    monkeypatch.setattr(server, "PI_ALERT_URL", "")
    ok = await server._post_alert("/alert")
    assert ok is False
    assert FakeAsyncClient.requests == []


@pytest.mark.asyncio
async def test_post_alert_sends_to_base_url(monkeypatch):
    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [FakeResponse(200)]
    ok = await server._post_alert("/alert")
    assert ok is True
    assert FakeAsyncClient.requests == ["http://device:8888/alert"]


@pytest.mark.asyncio
async def test_post_alert_retries_on_network_error(monkeypatch):
    import httpx

    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [httpx.ConnectError("down"), FakeResponse(200)]
    ok = await server._post_alert("/alert")
    assert ok is True
    assert len(FakeAsyncClient.requests) == 2


@pytest.mark.asyncio
async def test_post_alert_gives_up_after_attempts(monkeypatch):
    import httpx

    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [httpx.ConnectError("down")] * server.ALERT_ATTEMPTS
    ok = await server._post_alert("/alert")
    assert ok is False
    assert len(FakeAsyncClient.requests) == server.ALERT_ATTEMPTS


@pytest.mark.asyncio
async def test_post_alert_non_200_not_retried(monkeypatch):
    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [FakeResponse(500)]
    ok = await server._post_alert("/alert")
    assert ok is False
    assert len(FakeAsyncClient.requests) == 1


@pytest.mark.asyncio
async def test_complete_task_spawns_alert(monkeypatch, reset_server_state):
    spawned = []
    monkeypatch.setattr(server, "_spawn_alert", lambda path: spawned.append(path))
    server._complete_task("测试任务", True, "[RESULT] 完成")
    assert spawned == ["/alert"]


@pytest.mark.asyncio
async def test_complete_task_skips_alert_for_user_stopped(monkeypatch, reset_server_state):
    spawned = []
    monkeypatch.setattr(server, "_spawn_alert", lambda path: spawned.append(path))
    server._complete_task("测试任务", False, "任务已被用户终止")
    assert spawned == []


@pytest.mark.asyncio
async def test_check_results_spawns_clear(monkeypatch, reset_server_state):
    spawned = []
    monkeypatch.setattr(server, "_spawn_alert", lambda path: spawned.append(path))
    await server.pi_check_results()
    assert spawned == ["/alert/clear"]
