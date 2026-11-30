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


# ── P1: 文案构造 ─────────────────────────────────────────────────────


def test_build_notify_text_result_ok():
    """result/ok 文案：用户视角委托 + 剥掉 [RESULT] 标记。"""
    from bridge.server import _build_notify_text

    text = _build_notify_text(_item())

    assert text.startswith("小智，Pai 的后台任务完成了")
    assert "分析股价" in text
    assert "涨了 1%" in text
    assert "[RESULT]" not in text


def test_build_notify_text_result_fail():
    """失败结果的文案给出原因。"""
    from bridge.server import _build_notify_text

    text = _build_notify_text(
        _item(output="pi 退出码 1: boom", ok=False)
    )

    assert "失败了" in text
    assert "boom" in text


def test_build_notify_text_decide():
    """decide 文案是一条等待决定的提醒，不含标记。"""
    from bridge.server import _build_notify_text

    text = _build_notify_text(
        _item(type_="decide", output="[DECIDE] 选 SQLite 还是 PostgreSQL？")
    )

    assert "在等我做决定" in text
    assert "SQLite 还是 PostgreSQL" in text
    assert "[DECIDE]" not in text


def test_build_notify_text_permission_and_clarify():
    """permission / clarify 各有对应措辞。"""
    from bridge.server import _build_notify_text

    perm = _build_notify_text(_item(type_="permission", output="[PERMISSION] 需要删文件授权"))
    clar = _build_notify_text(_item(type_="clarify", output="[CLARIFY] 请问定几点？"))

    assert "需要我授权" in perm
    assert "需要我补充信息" in clar
    assert "[PERMISSION]" not in perm
    assert "[CLARIFY]" not in clar


def test_build_notify_text_clips_to_512_bytes():
    """超长输出必须截到 512 字节以内（设备侧 body 上限）。"""
    from bridge.server import _build_notify_text

    text = _build_notify_text(_item(output="[RESULT] " + "长" * 1000))

    assert len(text.encode("utf-8")) <= 512
    # 截断不能把多字节字符切成乱码（decode 应成功且以合法字符结尾）
    assert text.encode("utf-8").decode("utf-8") == text


# ── P2: 投递与重试 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deliver_retries_on_409_then_succeeds(monkeypatch, reset_server_state):
    """设备忙（409）时重试，成功后标记 notified。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)

    item = _item()
    client = FakeClient([FakeResponse(409), FakeResponse(409), FakeResponse(200)])

    ok = await server._deliver_notify(client, item)

    assert ok is True
    assert item["notified"] is True
    assert len(client.requests) == 3
    assert client.requests[0]["url"] == "http://device:8888/notify"
    assert client.requests[0]["headers"]["Content-Type"].startswith("text/plain")


@pytest.mark.asyncio
async def test_deliver_reclips_on_413(monkeypatch, reset_server_state):
    """413 时按 400 字节重截断后重发，第二次成功。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)

    # desc 40 字 + 正文 100 字，拼出的文案 > 400 字节，才能验证二次截断
    item = _item(desc="任" * 40, output="[RESULT] " + "长" * 1000)
    client = FakeClient([FakeResponse(413), FakeResponse(200)])

    ok = await server._deliver_notify(client, item)

    assert ok is True
    assert len(client.requests) == 2
    first, second = client.requests[0]["content"], client.requests[1]["content"]
    assert len(first) <= 512
    assert len(second) <= 400
    assert len(second) < len(first)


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


# ── worker 生命周期 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notify_worker_delivers_and_exits_on_sentinel(monkeypatch, reset_server_state):
    """worker 从队列取任务投递；收到 None 哨兵后退出。"""
    import bridge.server as server

    monkeypatch.setattr(server, "PI_NOTIFY_URL", "http://device:8888/notify")
    monkeypatch.setattr(server, "NOTIFY_RETRY_DELAY_SECS", 0)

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
