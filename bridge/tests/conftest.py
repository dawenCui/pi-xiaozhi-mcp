"""Test fixtures for pi-xiaozhi-mcp bridge tests."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture
def mock_pi_process():
    """Mock subprocess for pi command.

    Returns a configured mock process that can be customized per test.
    """
    process = MagicMock()
    process.returncode = 0
    process.communicate = AsyncMock(return_value=(b"test output", b""))
    return process


@pytest.fixture
def mock_subprocess_exec(mock_pi_process):
    """Patch asyncio.create_subprocess_exec to return mock process."""
    with patch("asyncio.create_subprocess_exec") as mock_exec:
        mock_exec.return_value = mock_pi_process
        yield mock_exec


@pytest.fixture
def reset_server_state():
    """Reset server module-level state between tests."""
    import bridge.server as server

    # Clear results deque and reset runtime state
    server._results.clear()
    server._pi_busy = False
    server._current_proc = None
    server._current_task = ""
    server._generation = 0
    server._stop_requested_gen = 0
    server._background_tasks.clear()
    # 推送通道状态：取消遗留 worker，清空队列引用
    worker = getattr(server, "_notify_worker_task", None)
    if worker is not None:
        worker.cancel()
    server._notify_worker_task = None
    server._notify_queue = None
    # 送达确认计数（云端每次调 pi_check_results 递增）
    server._results_check_seq = 0
    # 电台推流状态（通知送达后会主动停推流）
    push = getattr(server, "_push_task", None)
    if push is not None:
        push.cancel()
    server._push_task = None
    server._current_radio_key = None
    server._current_radio_stream_url = None
    server._push_target_url = None
    yield
