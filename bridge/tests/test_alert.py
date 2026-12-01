"""静默提示（/alert、/alert/clear）单测。"""

import asyncio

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


# ── 电台播放期间抑制 alert ─────────────────────────────────────────

async def _flush_tasks() -> None:
    """让 _spawn_alert 派发的后台任务跑完。"""
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_spawn_alert_suppressed_while_radio_active(monkeypatch, reset_server_state):
    """/alert 在电台推流期间被抑制，不发 HTTP 请求。"""
    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [FakeResponse(200)]
    radio_task = asyncio.create_task(asyncio.sleep(60))
    server._push_task = radio_task
    try:
        server._spawn_alert("/alert")
        await _flush_tasks()
        assert FakeAsyncClient.requests == []
    finally:
        radio_task.cancel()
        try:
            await radio_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_spawn_alert_clear_suppressed_while_radio_active(monkeypatch, reset_server_state):
    """/alert/clear 在电台推流期间同样被抑制。"""
    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [FakeResponse(200)]
    radio_task = asyncio.create_task(asyncio.sleep(60))
    server._push_task = radio_task
    try:
        server._spawn_alert("/alert/clear")
        await _flush_tasks()
        assert FakeAsyncClient.requests == []
    finally:
        radio_task.cancel()
        try:
            await radio_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_spawn_alert_resumes_after_radio_stops(monkeypatch, reset_server_state):
    """电台推流任务结束后 alert 恢复发送。"""
    monkeypatch.setattr(server, "PI_ALERT_URL", "http://device:8888")
    FakeAsyncClient.script = [FakeResponse(200)]
    radio_task = asyncio.create_task(asyncio.sleep(0))
    await radio_task  # 已完成（模拟推流结束）
    server._push_task = radio_task
    server._spawn_alert("/alert")
    await _flush_tasks()
    assert FakeAsyncClient.requests == ["http://device:8888/alert"]
