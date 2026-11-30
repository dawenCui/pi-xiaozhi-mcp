"""Tests for the /notify push channel (Pi -> StackChan device)."""
import asyncio

import httpx
import pytest


class FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code


class FakeClient:
    """Stands in for httpx.AsyncClient: records requests, replays responses."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    async def post(self, url, content=None, headers=None):
        self.requests.append({"url": url, "content": content, "headers": headers})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeAsyncClient:
    """Async context manager wrapper for FakeClient."""

    def __init__(self, client):
        self._client = client

    async def __aenter__(self):
        return self._client

    async def __aexit__(self, *exc_info):
        return False


def _item(type_="result", desc="分析股价", output="[RESULT] 涨了 1%", ok=True):
    return {
        "type": type_,
        "desc": desc,
        "output": output,
        "ok": ok,
        "processed": False,
        "notified": False,
    }


def _auto_confirm(monkeypatch, server):
    """把送达确认直接置为 True：这些用例只关心 HTTP 重试预算。"""

    async def _confirmed(after_seq, timeout):
        return True

    monkeypatch.setattr(server, "_wait_for_results_check", _confirmed)


# ── P1: 文案构造 ─────────────────────────────────────────────────────


def test_build_notify_text_short_triggers():
    """各类型只发短触发语。

    云端 detect 通道把文本当唤醒词校验：31 字节的短句能通过，
    103 字节的长文被拒（"Detect is only for wake words"）。正文由云端
    调 pi_check_results 取回后自己播报，因此这里不能夹带结果内容。
    """
    import bridge.server as server
    from bridge.server import _build_notify_text

    cases = [
        (_item(), "小智，Pai 的后台任务完成了"),
        (_item(ok=False), "小智，Pai 的后台任务失败了"),
        (_item(type_="decide"), "小智，Pai 在等我做决定"),
        (_item(type_="permission"), "小智，Pai 需要我授权"),
        (_item(type_="clarify"), "小智，Pai 需要我补充信息"),
    ]
    for item, expected in cases:
        text = _build_notify_text(item)
        assert text == expected
        assert len(text.encode("utf-8")) <= server.NOTIFY_TRIGGER_MAX_BYTES

    # 触发语不得夹带任务描述/正文，避免超长被云端拒绝
    text = _build_notify_text(_item(desc="任务" * 40, output="[RESULT] " + "长" * 1000))
    assert "任务任务" not in text
    assert "长" not in text


# ── P2: 投递与重试 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deliver_retries_on_409_then_succeeds(monkeypatch, reset_server_state):
    """设备忙（409）时重试，成功后标记 notified。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)
    _auto_confirm(monkeypatch, server)

    item = _item()
    client = FakeClient([FakeResponse(409), FakeResponse(409), FakeResponse(200)])

    ok = await server._deliver_notify(client, item)

    assert ok is True
    assert item["notified"] is True
    assert len(client.requests) == 3
    assert client.requests[0]["url"] == "http://device:8888/notify"
    assert client.requests[0]["headers"]["Content-Type"].startswith("text/plain")


@pytest.mark.asyncio
async def test_deliver_drops_on_413(monkeypatch, reset_server_state):
    """413（body 超设备上限）不重试：短触发语不可能超限，视为协议异常。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)
    _auto_confirm(monkeypatch, server)

    item = _item()
    client = FakeClient([FakeResponse(413)])

    ok = await server._deliver_notify(client, item)

    assert ok is False
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_deliver_gives_up_after_retries(monkeypatch, reset_server_state):
    """网络错误重试耗尽后放弃，notified 保持 False。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)

    item = _item()
    client = FakeClient([httpx.ConnectError("down")] * server.NOTIFY_MAX_ATTEMPTS)

    ok = await server._deliver_notify(client, item)

    assert ok is False
    assert item["notified"] is False
    assert len(client.requests) == server.NOTIFY_MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_deliver_drops_on_400(monkeypatch, reset_server_state):
    """400（空 body 等客户端错误）不重试，直接放弃。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)

    item = _item()
    client = FakeClient([FakeResponse(400)])

    ok = await server._deliver_notify(client, item)

    assert ok is False
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_deliver_409_budget_beyond_network_budget(monkeypatch, reset_server_state):
    """409 有独立长预算：超过网络错误次数后仍继续等待设备空闲（电台场景）。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)
    _auto_confirm(monkeypatch, server)

    item = _item()
    # 6 次 409 已超过 NOTIFY_MAX_ATTEMPTS(5)：共用预算时会在第 5 次后放弃
    client = FakeClient([FakeResponse(409)] * 6 + [FakeResponse(200)])

    ok = await server._deliver_notify(client, item)

    assert ok is True
    assert item["notified"] is True
    assert len(client.requests) == 7


@pytest.mark.asyncio
async def test_deliver_409_gives_up_after_busy_budget(monkeypatch, reset_server_state):
    """设备持续忙到预算用尽后放弃，不无限重试。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)
    monkeypatch.setattr(server, "NOTIFY_BUSY_MAX_ATTEMPTS", 3)

    item = _item()
    client = FakeClient([FakeResponse(409)] * 10)

    ok = await server._deliver_notify(client, item)

    assert ok is False
    assert item["notified"] is False
    assert len(client.requests) == 3


# ── 送达确认：云端调用 pi_check_results 才算真送达 ───────────────────


@pytest.mark.asyncio
async def test_deliver_confirms_via_pi_check_results(monkeypatch, reset_server_state):
    """200 后云端调用 pi_check_results（序号前进）才算送达，只发一次。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_CONFIRM_TIMEOUT_SECS", 1.0)
    server._results_check_seq = 0

    async def bump():
        await asyncio.sleep(0.05)
        server._results_check_seq += 1

    task = asyncio.create_task(bump())
    item = _item()
    client = FakeClient([FakeResponse(200)])

    ok = await server._deliver_notify(client, item)
    await task

    assert ok is True
    assert item["notified"] is True
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_deliver_resends_trigger_when_unconfirmed(monkeypatch, reset_server_state):
    """设备收了（200）但云端没触发工具调用：重发触发语，确认后成功。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_CONFIRM_TIMEOUT_SECS", 0.1)
    server._results_check_seq = 0

    async def bump_later():
        await asyncio.sleep(0.25)  # 第二轮触发之后才确认
        server._results_check_seq += 1

    task = asyncio.create_task(bump_later())
    item = _item()
    client = FakeClient([FakeResponse(200), FakeResponse(200)])

    ok = await server._deliver_notify(client, item)
    await task

    assert ok is True
    assert item["notified"] is True
    assert len(client.requests) == server.NOTIFY_CONFIRM_ATTEMPTS


@pytest.mark.asyncio
async def test_deliver_gives_up_without_confirmation(monkeypatch, reset_server_state):
    """重发次数用尽仍未确认：notified 保持 False，结果可事后查询。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_CONFIRM_TIMEOUT_SECS", 0.02)
    server._results_check_seq = 0

    item = _item()
    client = FakeClient([FakeResponse(200)] * server.NOTIFY_CONFIRM_ATTEMPTS)

    ok = await server._deliver_notify(client, item)

    assert ok is False
    assert item["notified"] is False
    assert len(client.requests) == server.NOTIFY_CONFIRM_ATTEMPTS


@pytest.mark.asyncio
async def test_deliver_stops_radio_when_accepted(monkeypatch, reset_server_state):
    """设备 200 接收后停掉电台推流：否则推流任务 2 秒后自动重连，
    把刚被通知打断的电台重新抢回来，盖掉云端播报。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)
    _auto_confirm(monkeypatch, server)

    async def fake_push():
        await asyncio.sleep(3600)

    killed = []
    monkeypatch.setattr(server, "_kill_current_ffmpeg", lambda: killed.append(True))

    task = asyncio.create_task(fake_push())
    server._push_task = task
    server._current_radio_key = "cgtn"
    server._current_radio_stream_url = "http://example/stream"
    server._push_target_url = "http://device:8888/audio"

    item = _item()
    client = FakeClient([FakeResponse(200)])

    ok = await server._deliver_notify(client, item)

    assert ok is True
    assert killed
    assert server._push_task is None
    assert server._current_radio_key is None
    assert server._push_target_url is None


# ── worker 生命周期 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notify_worker_delivers_and_exits_on_sentinel(monkeypatch, reset_server_state):
    """worker 从队列取任务投递；收到 None 哨兵后退出。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)
    _auto_confirm(monkeypatch, server)

    fake = FakeClient([FakeResponse(200)])
    monkeypatch.setattr(
        server.httpx, "AsyncClient", lambda timeout=None: FakeAsyncClient(fake)
    )

    item = _item()
    queue = asyncio.Queue()
    queue.put_nowait(item)
    queue.put_nowait(None)

    await asyncio.wait_for(server._notify_worker(queue), timeout=1)

    assert item["notified"] is True
    assert len(fake.requests) == 1


# ── 触发规则 ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_complete_task_enqueues_notify(monkeypatch, reset_server_state):
    """后台任务完成时入队一条推送，item 带 notified 字段。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "_ensure_notify_worker", lambda: None)

    server._complete_task("task1", True, "[RESULT] done")

    assert server._notify_queue is not None
    item = server._notify_queue.get_nowait()
    assert item["desc"] == "task1"
    assert item["notified"] is False


@pytest.mark.asyncio
async def test_complete_task_skips_notify_when_disabled(monkeypatch, reset_server_state):
    """PI_NOTIFY_URL 未配置时不入队。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "")

    server._complete_task("task1", True, "done")

    assert server._notify_queue is None or server._notify_queue.empty()


@pytest.mark.asyncio
async def test_complete_task_skips_user_stopped_task(monkeypatch, reset_server_state):
    """用户 pi_stop 终止的任务不推送（用户自己停的，不打扰）。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "_ensure_notify_worker", lambda: None)

    server._complete_task("task1", False, "任务已被用户终止")

    assert server._notify_queue is None or server._notify_queue.empty()


# ── 工具描述闭环指令 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tool_descriptions_guide_answer_loop():
    """pi_check_results / pi_ask 的描述必须引导 LLM 把用户回答带回 Pi。"""
    from bridge.server import mcp

    tools = {tool.name: tool for tool in await mcp.list_tools()}

    check_desc = tools["pi_check_results"].description or ""
    ask_desc = tools["pi_ask"].description or ""

    assert "[DECIDE]" in check_desc
    assert "pi_ask" in check_desc
    assert "原任务" in ask_desc
