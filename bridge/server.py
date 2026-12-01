"""Pi Agent MCP Server.

把本地 pi agent 包装成 MCP 工具，暴露给小智云 LLM（DeepSeek/Qwen）。
当用户语音指令被 LLM 判定需要 pi 处理时，LLM 通过 WSS MCP endpoint 调用本工具，
本工具 spawn `pi --print` 执行任务，把结果回流给 LLM 让 TTS 朗读。

工具清单:
  pi_ask(task)        — 同步优先，超时自动转异步；统一入口
  pi_check_results()  — FIFO 取下一个已完成结果
  pi_status()         — Pi 可用性 + 任务队列状态
  pi_stop()           — 终止当前任务并释放锁，让 Pi 回到空闲

环境变量:
  PI_BIN         — pi 命令路径（默认 pi）
  PI_WORKDIR     — pi 工作目录（默认 ~）
  PI_EXTRA_ARGS  — pi 额外参数（如 --model deepseek/deepseek-v4-pro）
  PI_SYNC_TIMEOUT — 同步等待秒数（默认 4）
  PI_NOTIFY_URL  — 后台任务完成推送到设备的 URL（默认空 = 关闭）
"""
# 让所有类型注解（如 list[str]、X | None）都按"字符串"处理，不急着求值；
# 这样可以在类/函数定义之前引用还未定义的名称，也能用新语法。
from __future__ import annotations

# asyncio：提供事件循环、子进程、超时控制、Task 等异步能力。
import asyncio
# collections.deque：FIFO 队列，存后台任务结果。
import collections
# logging：写日志到 stderr，便于 launchd 收集 / 排障。
import logging
# os：读环境变量、展开路径、复制环境变量给子进程。
import os
# shlex：按 shell 规则拆分 PI_EXTRA_ARGS，支持引号和转义。
import shlex
# sys：日志输出到 stderr。
import sys

# 从 mcp 库导入 MCPServer，用来注册 pi_* 这几个工具。
from mcp.server.mcpserver import MCPServer

# httpx：把后台任务完成通知推送到 StackChan 设备（POST /notify）。
import httpx

# FastAPI：用于电台推流等 HTTP 端点。
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

# ── 配置 ─────────────────────────────────────────────────────────────
# pi 可执行文件路径：优先取环境变量 PI_BIN，没配就用 PATH 里的 "pi"。
PI_BIN = os.environ.get("PI_BIN", "pi")

# pi 的工作目录：默认是用户主目录，让 pi 在固定上下文里运行。
PI_WORKDIR = os.environ.get("PI_WORKDIR", os.path.expanduser("~"))


def _parse_extra_args(raw: str) -> list[str]:
    """解析 PI_EXTRA_ARGS：用 shlex 支持引号与转义。

    为什么用 shlex.split 而不是 str.split：
    str.split 会把 "--model \"deepseek v4\"" 拆成 4 段，破坏带空格的参数；
    shlex.split 按 shell 规则拆，能正确处理引号。
    """
    # 空字符串直接返回空列表；非空则用 shlex 拆成参数列表。
    return shlex.split(raw) if raw else []


def _env_int(name: str, default: int, minimum: int) -> int:
    """读取整数环境变量，非法值回退默认，并保证不小于 minimum。

    为什么需要它：PI_SYNC_TIMEOUT 必须是正整数；用户可能配成 0、负数或
    非数字，直接 int() 会在 import 时崩溃。这里统一兜底，避免启动失败。
    """
    # 读原始字符串；没配就返回默认值。
    raw = os.environ.get(name, "")
    if not raw:
        return default
    # 尝试转 int；失败（比如配了 "abc"）就回退默认值。
    try:
        value = int(raw)
    except ValueError:
        return default
    # 保证不低于下限（例如超时时间至少 1 秒）。
    return max(minimum, value)


# 把 PI_EXTRA_ARGS 解析成列表，供后面拼子进程命令时展开。
PI_EXTRA_ARGS = _parse_extra_args(os.environ.get("PI_EXTRA_ARGS", ""))

# 同步等待秒数：4 秒内出结果直接返回，超时转后台。
# 下限 1 秒，避免配成 0/负数导致行为异常。
PI_SYNC_TIMEOUT = _env_int("PI_SYNC_TIMEOUT", 4, 1)

# 同步超时转后台后，后台最多再等这么久；再超时就杀掉，防止孤儿进程长期占锁。
ASYNC_TIMEOUT_SECS = 300

# 任务完成推送通道：后台任务结束后 POST 到设备，由设备转交小智云出声。
# 为空表示关闭（默认）；配成完整 URL（如 http://192.168.3.163:8888/notify）才启用。
PI_NOTIFY_URL = os.environ.get("PI_NOTIFY_URL", "")

NOTIFY_TIMEOUT_SECS = 5        # 单次推送的 HTTP 超时
NOTIFY_TRIGGER_MAX_BYTES = 40  # 触发语字节上限：云端 detect 通道只接受短唤醒语（103 字节即被拒）
NOTIFY_MAX_ATTEMPTS = 5        # 网络错误的最大尝试次数
NOTIFY_BUSY_MAX_ATTEMPTS = 9   # 409 单独预算：20s × 9 ≈ 3 分钟（Speaking 窗口短；电台会被固件打断，不再长期 409）
NOTIFY_RETRY_DELAY_SECS = 20   # 重试间隔
NOTIFY_CONFIRM_TIMEOUT_SECS = 90  # 等云端调 pi_check_results 的确认窗口（实测云端延迟可达 66s）
NOTIFY_CONFIRM_ATTEMPTS = 2    # 触发语最多发送次数：未确认就重发一次

# 静默提示：任务完成点亮设备铃铛+琥珀灯。填设备基础 URL
# （如 http://192.168.3.163:8888），代码自行拼 /alert 与 /alert/clear；空=关闭。
PI_ALERT_URL = os.environ.get("PI_ALERT_URL", "")
ALERT_TIMEOUT_SECS = 3   # 单次请求超时
ALERT_ATTEMPTS = 2       # 网络错误最多尝试次数（尽力而为，不做长重试）

# 输出截断阈值：避免 TTS 朗读过长内容。
MAX_ASK_OUTPUT_CHARS = 500    # pi_ask 直接返回时的上限（超过就截断）
ASK_OUTPUT_TRUNCATED = 400    # 超限后保留的字符数
MAX_RESULT_CHARS = 800        # pi_check_results 返回文本的上限
RESULT_TRUNCATED = 600        # 超限后保留的字符数
VERSION_CHECK_TIMEOUT_SECS = 5  # pi_status 探测 --version 的超时
MAX_LOG_PROMPT_CHARS = 200    # 日志里 prompt 预览的长度（完整内容只进 DEBUG）

# ── 日志 ─────────────────────────────────────────────────────────────
# 配置日志：INFO 级别，写到 stderr（mcp_bridge 会把子进程 stderr 收进日志文件）。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
# 用统一的名字 "pi-mcp" 取 logger，方便按模块过滤日志。
logger = logging.getLogger("pi-mcp")

# ── MCP server 与运行状态 ────────────────────────────────────────────
# 创建 MCP server 实例，名字只是标识。
mcp = MCPServer("pi-xiaozhi-mcp")

# Pi 是有状态的（session + 历史），同一时间只能跑一个。
# `_pi_busy` 是唯一互斥标志，覆盖「同步等待 + 后台等待」整个进程生命周期；
# 检查与置位之间没有 await，因此在单线程事件循环内是原子的。
_pi_busy = False

# 当前正在执行的子进程及其任务描述，供 pi_stop 杀死；无任务时为 None / ""。
_current_proc: asyncio.subprocess.Process | None = None
_current_task = ""

# 任务代际：每启动一个新任务自增。用于防止「已停止/过期」任务的后台收尾
# 覆盖掉新任务的状态（busy 标志、当前进程引用等）。
_generation = 0

# 被 pi_stop 请求终止的任务代际；0 表示没有终止请求。
# 用代际而非全局 bool，避免旧任务读到新任务的终止状态。
_stop_requested_gen = 0

# 保存后台任务引用，避免 create_task 返回的 task 被 GC 导致收尾丢失。
_background_tasks: set[asyncio.Task] = set()

# FIFO 结果队列：保存任务结果和通知，供 pi_check_results 消费。
# 每个元素: {"type": str, "desc": str, "output": str, "ok": bool, "processed": bool, "notified": bool}
_results: collections.deque[dict] = collections.deque()

# 推送队列与 worker：单设备单队列，FIFO 串行投递（首次入队时懒创建）。
_notify_queue: asyncio.Queue | None = None
_notify_worker_task: asyncio.Task | None = None
MAX_RESULTS = 100  # 队列最大容量


def _is_stopped(gen: int) -> bool:
    """判断指定代际的任务是否已被用户请求终止。

    为什么按代际判断：pi_stop 只终止"当时正在跑的那一代"，
    新任务有不同的 gen，不能误判成被终止。
    """
    # 若记录的"被终止代际"等于当前代际，说明这个任务被用户要求中止了。
    return _stop_requested_gen == gen


def _determine_type(output: str) -> str:
    """根据 output 前缀判断结果类型。

    - [DECIDE] → decide（需要用户决策）
    - [PERMISSION] → permission（需要用户授权）
    - [CLARIFY] → clarify（需要用户澄清）
    - 其他（包括 [RESULT] 和无前缀）→ result
    """
    if output.startswith("[DECIDE]"):
        return "decide"
    if output.startswith("[PERMISSION]"):
        return "permission"
    if output.startswith("[CLARIFY]"):
        return "clarify"
    return "result"


def _ensure_capacity() -> None:
    """确保队列不超过 MAX_RESULTS。

    优先清理 processed==True 的条目；如果还满，丢弃最老的未处理条目。
    """
    if len(_results) < MAX_RESULTS:
        return
    # 先清理已处理的条目
    processed_items = [item for item in _results if item["processed"]]
    for item in processed_items:
        _results.remove(item)
    # 如果还满，丢弃最老的未处理条目
    while len(_results) >= MAX_RESULTS:
        _results.popleft()


def _clip_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节数截断，且不切坏多字节字符。"""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", errors="ignore")


# 云端每调用一次 pi_check_results 递增；通知投递靠它确认真的被处理。
_results_check_seq = 0


def _build_notify_text(item: dict) -> str:
    """构造推送触发语（≤ 40 字节）。

    云端 detect 通道把文本当唤醒词校验：短句能通过，长文被拒（实测
    103 字节即报 "Detect is only for wake words"）。所以只发一句短触发语，
    正文由小智调 pi_check_results 取回后用自己语气播报。
    """
    if item["type"] == "result":
        text = "小智，Pai 的后台任务完成了" if item["ok"] else "小智，Pai 的后台任务失败了"
    elif item["type"] == "decide":
        text = "小智，Pai 在等我做决定"
    elif item["type"] == "permission":
        text = "小智，Pai 需要我授权"
    else:  # clarify
        text = "小智，Pai 需要我补充信息"
    return _clip_bytes(text, NOTIFY_TRIGGER_MAX_BYTES)


async def _wait_for_results_check(after_seq: int, timeout: float) -> bool:
    """等云端调用 pi_check_results（序号比投递前前进）来确认通知已处理。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if _results_check_seq > after_seq:
            return True
        await asyncio.sleep(0.2)
    return _results_check_seq > after_seq


async def _deliver_notify(client, item: dict) -> bool:
    """投递单条通知：短触发语 + 送达确认 + 重试预算。

    200 只说明设备已接收（InjectNotification 成功）；还要等云端因这条
    触发语调用 pi_check_results 才算真送达，未确认就重发触发语，最多
    NOTIFY_CONFIRM_ATTEMPTS 次。409（Speaking 中）与网络错误各有独立预算。
    """
    text = _build_notify_text(item)
    errors = 0
    busy = 0
    rounds = 0
    while (rounds < NOTIFY_CONFIRM_ATTEMPTS
           and errors < NOTIFY_MAX_ATTEMPTS
           and busy < NOTIFY_BUSY_MAX_ATTEMPTS):
        baseline = _results_check_seq
        try:
            resp = await client.post(
                PI_NOTIFY_URL,
                content=text.encode("utf-8"),
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )
        except Exception as e:
            errors += 1
            logger.warning(
                "notify 第 %d/%d 次失败: %s: %s",
                errors, NOTIFY_MAX_ATTEMPTS, type(e).__name__, e,
            )
        else:
            if resp.status_code == 200:
                rounds += 1
                # 设备已接收并打断电台；立即停推流，防止自动重连抢回设备
                await _stop_radio_push_after_notify()
                if await _wait_for_results_check(baseline, NOTIFY_CONFIRM_TIMEOUT_SECS):
                    item["notified"] = True
                    logger.info("notify 送达确认 [%d/%d]: %s",
                                rounds, NOTIFY_CONFIRM_ATTEMPTS, text[:40])
                    return True
                logger.warning(
                    "notify 未确认（云端未调 pi_check_results），重发触发语 [%d/%d]",
                    rounds, NOTIFY_CONFIRM_ATTEMPTS,
                )
                continue  # 立即重发，不占等待
            if resp.status_code == 409:
                busy += 1
                logger.info("notify 设备忙(409)，稍后重试 [%d/%d]", busy, NOTIFY_BUSY_MAX_ATTEMPTS)
            else:
                logger.warning("notify 放弃：HTTP %d: %s", resp.status_code, text[:40])
                return False
        if errors < NOTIFY_MAX_ATTEMPTS and busy < NOTIFY_BUSY_MAX_ATTEMPTS:
            await asyncio.sleep(NOTIFY_RETRY_DELAY_SECS)
    logger.warning(
        "notify 放弃（未确认 %d/%d，网络错误 %d/%d，设备忙 %d/%d）: %s",
        rounds, NOTIFY_CONFIRM_ATTEMPTS,
        errors, NOTIFY_MAX_ATTEMPTS, busy, NOTIFY_BUSY_MAX_ATTEMPTS, text[:40],
    )
    return False


async def _notify_worker(queue: asyncio.Queue) -> None:
    """常驻推送 worker：串行投递；收到 None 哨兵退出（测试用）。"""
    async with httpx.AsyncClient(timeout=NOTIFY_TIMEOUT_SECS) as client:
        while True:
            item = await queue.get()
            if item is None:
                return
            try:
                await _deliver_notify(client, item)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("notify worker 异常")
            finally:
                queue.task_done()


def _get_notify_queue() -> asyncio.Queue:
    """取（或懒创建）推送队列；队列与 worker 分离，便于独立测试。"""
    global _notify_queue
    if _notify_queue is None:
        _notify_queue = asyncio.Queue()
    return _notify_queue


def _ensure_notify_worker() -> None:
    """懒创建推送 worker（首次入队时调用，确保在事件循环内）。"""
    global _notify_worker_task
    if _notify_worker_task is None or _notify_worker_task.done():
        _notify_worker_task = asyncio.create_task(_notify_worker(_get_notify_queue()))


def _enqueue_notify(item: dict) -> None:
    """把完成结果放入推送队列（未配置 PI_NOTIFY_URL 时直接跳过）。"""
    if not PI_NOTIFY_URL:
        return
    _get_notify_queue().put_nowait(item)
    _ensure_notify_worker()


async def _post_alert(path: str) -> bool:
    """尽力而为地发一次视觉提示；任何失败只记日志，不抛出。"""
    if not PI_ALERT_URL:
        return False
    url = PI_ALERT_URL.rstrip("/") + path
    for attempt in range(1, ALERT_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=ALERT_TIMEOUT_SECS) as client:
                resp = await client.post(url)
            if resp.status_code == 200:
                logger.info("alert 已发送: %s", path)
                return True
            logger.warning("alert 非 200 (%d): %s", resp.status_code, path)
            return False
        except Exception as e:
            logger.warning("alert 第 %d/%d 次失败: %s: %s",
                           attempt, ALERT_ATTEMPTS, type(e).__name__, e)
    return False


def _spawn_alert(path: str) -> None:
    """fire-and-forget：不阻塞任务收尾/工具响应。"""
    if not PI_ALERT_URL:
        return
    asyncio.create_task(_post_alert(path))


def _complete_task(desc: str, ok: bool, output: str) -> None:
    """把任务结果写入队列，供 pi_check_results 消费；有推送配置时同时推送。

    根据 output 前缀确定类型：result/decide/permission/clarify。
    """
    # 确保队列有空间
    _ensure_capacity()
    # 确定类型
    result_type = _determine_type(output)
    # 写入队列
    item = {
        "type": result_type,
        "desc": desc,
        "output": output,
        "ok": ok,
        "processed": False,
        "notified": False,
    }
    _results.append(item)
    # 日志只截取前 40 个字符，避免超长描述刷屏。
    status = "OK" if ok else "FAIL"
    logger.info("task done [%s][%s]: %s", result_type, status, desc[:40])
    # 用户 pi_stop 主动终止的任务不提示（用户自己停的，不打扰）。
    if not (not ok and output == "任务已被用户终止"):
        _spawn_alert("/alert")


def _reset_runtime_state(gen: int | None = None) -> None:
    """释放互斥标志，并清空当前进程引用。

    gen 用于防竞态：仅当传入代际仍是当前代际时才允许复位，
    避免过期任务的后台收尾覆盖新任务状态。
    """
    # 声明要修改的是模块级全局变量（否则会被当成局部变量赋值）。
    global _pi_busy, _current_proc, _current_task
    # 防竞态核心：如果这次复位属于"上一代"任务，而已经有新任务启动了，
    # 就什么都不做，避免把新任务的状态清掉。
    if gen is not None and gen != _generation:
        return
    # 释放互斥锁，让后续 pi_ask 可以再次进入。
    _pi_busy = False
    # 清掉当前进程引用，表示现在没有在跑的任务。
    _current_proc = None
    # 清掉当前任务描述。
    _current_task = ""


def _kill_process(proc: asyncio.subprocess.Process) -> None:
    """尽力 SIGKILL 进程，忽略已退出等异常。

    为什么用 kill（SIGKILL）而不是 terminate（SIGTERM）：
    这里用于用户主动中止或后台超时，需要确保进程一定被干掉，不能给它讨价还价的机会。
    """
    # 如果 returncode 已经不是 None，说明进程已经结束，不需要再 kill。
    if proc.returncode is not None:
        return  # 进程已结束
    try:
        # 直接发 SIGKILL。
        proc.kill()
    except ProcessLookupError:
        # 进程刚好在 kill 前已经不存在，忽略即可。
        pass  # 进程已不存在


def _decode_result(
    proc: asyncio.subprocess.Process,
    stdout: bytes,
    stderr: bytes,
    gen: int,
) -> tuple[bool, str]:
    """把已结束进程的输出转成 (成功?, 文本)。

    为什么抽这个函数：同步路径和后台路径都要做同一套"看退出码 + 解码输出"，
    抽出来避免两处写重、以后改错一边。
    """
    # 退出码非 0 表示失败。
    if proc.returncode != 0:
        # 如果是被用户 pi_stop 中止的，返回友好提示而不是冷冰冰的退出码。
        if _is_stopped(gen):
            return False, "任务已被用户终止"
        # 取 stderr 最后 500 字符作为错误摘要（太长的报错只留尾部，通常最有信息量）。
        err = (stderr or b"").decode(errors="replace")[-500:]
        return False, f"pi 退出码 {proc.returncode}: {err}"

    # 成功：解码 stdout，strip 去掉首尾空行/空白。
    return True, (stdout or b"").decode(errors="replace").strip()


async def _run_pi_sync(
    prompt: str, timeout: int, gen: int
) -> tuple[bool, str, asyncio.subprocess.Process | None]:
    """同步运行 `pi --print`，超时**不杀进程**，把存活进程交还调用方。

    Returns:
        (成功?, 输出文本或 "__TIMEOUT__", 超时时的存活进程或 None)

    为什么超时不杀：pi 的任务（比如写文章）只是慢，杀掉就白跑了；
    这里把它交给后台继续跑，只把"正在处理"的回执先返回给 LLM。
    """
    # 声明要修改两个模块级全局变量。
    global _current_proc, _current_task

    # 拼完整命令：pi --print --continue [额外参数] [prompt]。
    # --continue 让 pi 延续会话历史，保持上下文。
    # 日志里 cmd[:-1] 去掉最后的 prompt，因为 prompt 是用户语音内容，属隐私。
    cmd = [PI_BIN, "--print", "--continue", *PI_EXTRA_ARGS, prompt]
    logger.info("pi run: %s", " ".join(cmd[:-1]))
    # 只打前 200 字符预览，避免长指令刷日志；超长补 "..."。
    preview = prompt[:MAX_LOG_PROMPT_CHARS]
    if len(prompt) > MAX_LOG_PROMPT_CHARS:
        preview += "..."
    logger.info("pi input: %s", preview)
    # 完整 prompt 只放 DEBUG 级别，平时看不到。
    logger.debug("pi input (full):\n%s", prompt)

    try:
        # 启动子进程；stdout/stderr 都用 PIPE 捕获，之后读回。
        # cwd 指定工作目录，env 继承当前环境。
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=PI_WORKDIR,
            env={**os.environ},
        )
    except FileNotFoundError:
        # pi 命令不存在（PATH 里没有或 PI_BIN 配错了），给友好提示。
        return False, f"找不到 pi 命令: {PI_BIN}，请检查 PI_BIN 环境变量", None
    except Exception as e:
        # 其它启动异常：记日志并返回错误文本。
        logger.exception("pi run failed")
        return False, f"调用失败: {type(e).__name__}: {e}", None

    # 子进程启动成功后，记录它，供 pi_stop 随时能找到并杀掉。
    _current_proc = proc
    _current_task = prompt

    try:
        # 等待进程结束并读回 stdout/stderr；最多等 timeout 秒。
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        # 超时不杀进程，让它在后台继续跑，稍后由 _wait_for_proc 收尾。
        # 此处取消了一次 communicate()，后台会再次调用 proc.communicate()；
        # 现代 asyncio 支持「cancel 后重新 communicate」，
        # 由 test_communicate_retry_after_timeout 锁定该行为。
        # 同步等待超时是预期行为：进程转后台继续跑，用 INFO 而非 WARNING。
        logger.info("pi timeout (>%ds), continuing in background", timeout)
        # 返回哨兵字符串 "__TIMEOUT__" + 还活着的进程，交给 pi_ask 转后台。
        return False, "__TIMEOUT__", proc
    except Exception as e:
        # 等待过程中其它异常。
        logger.exception("pi run failed")
        return False, f"调用失败: {type(e).__name__}: {e}", None

    # 进程已经结束：统一用 _decode_result 解释退出码和输出。
    ok, text = _decode_result(proc, stdout, stderr, gen)
    if ok:
        # 成功就记录完整输出（同步任务输出通常不长，方便排查）。
        logger.info("pi output:\n%s", text)
    else:
        # 失败记录错误文本。
        logger.error("pi task failed: %s", text)
    # 同步路径最后统一返回 (ok, text, None)：没有需要交还的存活进程。
    return ok, text, None


async def _wait_for_proc(
    proc: asyncio.subprocess.Process, timeout: int, gen: int
) -> tuple[bool, str]:
    """等待一个已在后台运行的进程结束，并收集其输出。

    这是"同步阶段超时后"的收尾函数：进程还在跑，这里继续等到它结束。
    """
    try:
        # 再次 communicate() 等待进程结束；后台最多再等 timeout 秒。
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        # 后台也超时：主动杀掉，避免留下孤儿进程并长期占用互斥锁。
        logger.warning("background pi wait timeout (>%ds), killing", timeout)
        _kill_process(proc)
        return False, f"后台任务超时（>{timeout}s），已终止"
    except Exception as e:
        # 其它异常。
        logger.exception("background pi wait failed")
        return False, f"后台执行失败: {type(e).__name__}: {e}"

    # 结束后的解释逻辑和同步路径一致，直接复用。
    return _decode_result(proc, stdout, stderr, gen)


def _spawn_background_wait(
    proc: asyncio.subprocess.Process, task: str, gen: int
) -> None:
    """为超时转后台的进程派发协程，结束后写结果并释放 busy 标志。

    为什么用协程而不是线程：这里是纯 asyncio 等待，用线程反而要处理同步原语；
    协程能直接 await 子进程，最自然。
    """
    async def _bg() -> None:
        # 后台收尾：等进程结束 -> 把结果写进 FIFO 队列。
        try:
            ok, output = await _wait_for_proc(proc, ASYNC_TIMEOUT_SECS, gen)
            _complete_task(task, ok, output)
        finally:
            # 无论成功/失败/异常，都要释放 busy 标志，否则后续调用会被卡死。
            _reset_runtime_state(gen)

    # 把 _bg 协程包成一个 Task 投进事件循环，立即返回（不阻塞 pi_ask）。
    bg = asyncio.create_task(_bg())
    # 关键：保存 task 引用，防止被垃圾回收导致收尾丢失。
    _background_tasks.add(bg)
    # 任务结束（无论结果如何）后，从集合里移除自己，避免内存泄漏。
    bg.add_done_callback(_background_tasks.discard)


# ── 工具定义 ──────────────────────────────────────────────────────────

# 注册 pi_ask 工具；description 是给 LLM 看的"使用说明书"，越具体 LLM 越会用。
@mcp.tool(description=(
    f"调用本地 Pi Agent 执行任务（统一入口）。\n"
    f"先同步等待 {PI_SYNC_TIMEOUT} 秒，出结果直接返回；超时自动转后台，"
    "并提示用户稍后查询结果。\n"
    "如果用户的话是在回答 Pi 之前提出的问题（[DECIDE]/[PERMISSION]/[CLARIFY]），"
    "请把原任务、问题原文和用户回答合并成一个完整 task 传入——Pi 不记得上次对话。\n\n"
    "Args:\n"
    "    task: 给 Pi 的中文指令，越具体越好。例如：\n"
    '        "帮我查一下今天的天气"\n'
    '        "写一篇关于 AI 的 200 字短文"\n'
    '        "看看当前目录有什么文件"'
))
async def pi_ask(task: str) -> str:
    """执行任务的统一入口：同步优先，超时自动转后台。"""
    # 声明要修改两个模块级全局变量。
    global _pi_busy, _generation

    # 检查与置位之间没有 await，保证单线程事件循环内原子。
    # 为什么原子很关键：如果两个请求同时进来，都先 await 再检查，
    # 就可能都通过检查、同时启动两个 pi，导致有状态会话互相污染。
    if _pi_busy:
        return "Pai 正忙，请稍后再试"

    # 抢到锁：置位 busy，表示现在有任务在跑。
    _pi_busy = True
    # 代际 +1，本次任务的"身份号"就是新值。
    _generation += 1
    my_gen = _generation
    try:
        # 先同步跑，最多等 PI_SYNC_TIMEOUT 秒。
        ok, output, timed_out_proc = await _run_pi_sync(task, PI_SYNC_TIMEOUT, my_gen)
    except Exception:
        # 意外异常也要释放锁，避免把后续调用卡死；然后继续向上抛。
        _reset_runtime_state(my_gen)
        raise

    # 哨兵字符串表示同步阶段超时了，进程还在后台跑。
    if output == "__TIMEOUT__":
        # 把还在跑的进程交给后台协程收尾；busy 标志也一并由它持有到结束。
        _spawn_background_wait(timed_out_proc, task, my_gen)
        # 只回一句"正在处理"，让 LLM 尽快转成语音，不要等结果。
        desc = task[:30]
        return f"Pai 正在处理「{desc}」，稍后问我结果"

    # 同步阶段就结束了：先释放锁。
    _reset_runtime_state(my_gen)
    # 同步结果直接返回给 LLM，不入队；pi_check_results 只服务后台任务。

    # 失败直接回错误文本。
    if not ok:
        return f"执行失败: {output}"
    # 输出太长就截短，避免 TTS 念一大段。
    if len(output) > MAX_ASK_OUTPUT_CHARS:
        return output[:ASK_OUTPUT_TRUNCATED] + "\n（结果较长已截短）"
    # 空输出给个占位说明，否则 LLM 没东西可念。
    return output or "（Pi 没有返回内容）"


# 注册 pi_check_results 工具；没有参数，所以 description 由 docstring 自动生成。
@mcp.tool()
async def pi_check_results() -> str:
    """检查 Pi 后台任务是否完成，取最近 5 条结果，标记为已处理。

    从队列尾部取最近 5 条，标记 processed=True，返回内容。
    若返回内容包含 [DECIDE]/[PERMISSION]/[CLARIFY]，说明 Pi 在等用户输入：
    把问题完整转述给用户并等待回答；用户回答后调用 pi_ask，把原任务、
    问题原文和用户回答一起传入。
    """
    global _results_check_seq
    _results_check_seq += 1
    # 用户问过 = 看过：熄灭设备提示（不阻塞工具响应）。
    _spawn_alert("/alert/clear")
    if not _results:
        return "暂时没有完成的任务"

    # 取最近 5 条（从尾部取）
    latest = list(_results)[-5:]
    # 标记为已处理
    for item in latest:
        item["processed"] = True

    # 拼接返回文本
    parts = []
    for item in latest:
        status = "成功" if item["ok"] else "失败"
        desc = item["desc"]
        output = item["output"] or "（无输出）"
        parts.append(f"[{status}] {desc}\n\n{output}")

    text = "\n\n---\n\n".join(parts)

    # 太长就截短，防止 TTS 读太久。
    if len(text) > MAX_RESULT_CHARS:
        text = text[:RESULT_TRUNCATED] + "\n\n（结果较长，已截短）"
    
    return text


# 注册 pi_status 工具。
@mcp.tool()
async def pi_status() -> str:
    """查询 Pi 可用性、工作目录，以及待取结果数量。"""
    try:
        # 跑 `pi --version` 探测 pi 是否可用。
        proc = await asyncio.create_subprocess_exec(
            PI_BIN, "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=PI_WORKDIR,
        )
        # 最多等 5 秒，避免卡住。
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=VERSION_CHECK_TIMEOUT_SECS
        )
        # 退出码非 0 也算异常，直接返回错误。
        if proc.returncode != 0:
            return f"Pai 状态异常：版本检查退出码 {proc.returncode}"
        # 版本号为空时显示"未知"，避免返回一个空串。
        version = stdout.decode(errors="replace").strip() or "未知"
    except FileNotFoundError:
        # pi 命令不存在。
        return f"Pai 不可用：找不到命令 {PI_BIN}"
    except asyncio.TimeoutError:
        # 版本检查超时。
        return "Pai 状态检查超时"
    except Exception as e:
        # 其它异常。
        return f"Pai 状态异常: {e}"

    # 把 busy 布尔转成中文。
    busy = "忙" if _pi_busy else "空闲"
    # 统计未处理的 result 类型条目数
    pending_results = sum(
        1 for item in _results
        if item["type"] == "result" and not item["processed"]
    )
    # 汇总状态：版本、工作目录、忙闲、待取结果数。
    return (
        f"Pai 可用，版本: {version}，工作目录: {PI_WORKDIR}\n"
        f"状态: {busy}, {pending_results} 个结果待查看"
    )


# 注册 pi_stop 工具。
@mcp.tool()
async def pi_stop() -> str:
    """终止当前正在执行（含后台运行）的 pi 任务并释放锁，让 Pai 回到空闲。

    用于任务卡住或耗时过长、用户要求中止的场景；重复调用安全。
    """
    # 声明要修改全局变量。
    global _stop_requested_gen

    # 没有正在跑的进程时，直接告诉用户当前没事可做。
    if _current_proc is None:
        return "Pai 当前没有正在执行的任务"

    # 任务描述截前 30 字，用于回执里念给用户听。
    desc = _current_task[:30]

    # 记录"这一代被请求终止"，这样后台收尾时才知道是用户主动停的，
    # 从而返回"任务已被用户终止"而不是"退出码 -9"。
    _stop_requested_gen = _generation
    # 直接杀掉当前进程。
    _kill_process(_current_proc)
    # 释放锁和当前进程引用。
    _reset_runtime_state(_generation)

    # 回执：已终止 + 任务描述。
    return f"已终止「{desc}」，Pai 现在空闲"


# ── HTTP Server（电台推流端点）────────────────────────────────────────

# FastAPI 实例，承载 /radio/* 端点。
http_app = FastAPI()


# ── 电台流媒体（推模式）────────────────────────────────────────────────

# 电台映射表：key -> worldradiomap 播放页
_RADIO_URLS = {
    "cgtn": "https://worldradiomap.com/cn/play/cgtn_english",
    "cgtn_english": "https://worldradiomap.com/cn/play/cgtn_english",
    "cgtn_radio": "https://sk.cri.cn/am846.m3u8",  # 直连流（worldradiomap 页面已 404）
    "hitfm": "https://worldradiomap.com/cn/play/hitfm",
    "documentary": "https://worldradiomap.com/cn/play/cgtn_documentary",
    "love": "https://worldradiomap.com/cn/play/sh_smg-love1037",
    "love_radio": "https://worldradiomap.com/cn/play/sh_smg-love1037",
}

# 当前播放状态
_current_radio_key: str | None = None
_current_radio_stream_url: str | None = None
_current_ffmpeg_proc: asyncio.subprocess.Process | None = None
_push_task: asyncio.Task | None = None  # 推流后台任务
_push_target_url: str | None = None  # StackChan 接收端 URL


def _is_direct_stream(url: str) -> bool:
    """判断是否为可直接播放的流地址（而非需要解析的网页）。"""
    return url.split("?")[0].endswith((".m3u8", ".mp3", ".aac"))


async def _resolve_stream_url(source: str) -> str | None:
    """解析电台源：直连流直接返回，网页则提取真实流地址。"""
    if _is_direct_stream(source):
        return source
    return await _extract_stream_url(source)


async def _extract_stream_url(page_url: str) -> str | None:
    """从 worldradiomap 播放页提取真实直播流 URL。"""
    proc = await asyncio.create_subprocess_exec(
        "curl", "-sL", page_url, "-A", "Mozilla/5.0", "--max-time", "20",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    import re
    urls = re.findall(r'https?://[^"\' <>]+\.(?:m3u8|mp3|aac)[^"\' <>]*', stdout.decode(errors="replace"))
    return urls[0] if urls else None


def _kill_current_ffmpeg():
    """杀掉当前活跃的 ffmpeg 进程。"""
    global _current_ffmpeg_proc
    if _current_ffmpeg_proc and _current_ffmpeg_proc.returncode is None:
        _current_ffmpeg_proc.kill()
        logger.info("已终止 ffmpeg 进程")
    _current_ffmpeg_proc = None


class OggOpusParser:
    """简单的 OGG/Opus 解析器，从 OGG 容器中提取 raw Opus 帧。"""
    
    def __init__(self):
        self.buffer = bytearray()
        self.opus_head_seen = False
        self.opus_tags_seen = False
        self.sample_rate = 48000  # 默认采样率
        self.packet_count = 0
        
    def feed(self, data: bytes) -> list[bytes]:
        """喂入 OGG 数据，返回提取到的 raw Opus 帧列表。"""
        self.buffer.extend(data)
        packets = []
        
        while len(self.buffer) >= 4:
            # 查找 "OggS" 头部
            idx = self.buffer.find(b'OggS')
            if idx < 0:
                # 保留最后3个字节（可能是不完整的 "OggS"）
                self.buffer = self.buffer[-3:] if len(self.buffer) >= 3 else bytearray()
                break
            
            # 丢弃 "OggS" 之前的数据
            if idx > 0:
                self.buffer = self.buffer[idx:]
            
            # 检查是否有完整的页面头部（27字节）
            if len(self.buffer) < 27:
                break
            
            # 解析页面头部
            version = self.buffer[4]
            if version != 0:
                # 无效的 OGG 版本，跳过
                self.buffer = self.buffer[1:]
                continue
            
            # 获取 segment 数量和 segment table
            num_segments = self.buffer[26]
            
            # 检查是否有完整的 segment table
            if len(self.buffer) < 27 + num_segments:
                break
            
            # 计算页面体大小
            segment_table = self.buffer[27:27 + num_segments]
            body_size = sum(segment_table)
            
            # 检查是否有完整的页面体
            if len(self.buffer) < 27 + num_segments + body_size:
                break
            
            # 提取页面体
            body_start = 27 + num_segments
            body = bytes(self.buffer[body_start:body_start + body_size])
            
            # 丢弃已处理的页面
            self.buffer = self.buffer[body_start + body_size:]
            
            # 跳过 OpusHead 和 OpusTags
            if not self.opus_head_seen:
                if body.startswith(b'OpusHead'):
                    self.opus_head_seen = True
                    if len(body) >= 12:
                        self.sample_rate = int.from_bytes(body[8:12], 'little')
                    continue
            
            if not self.opus_tags_seen:
                if body.startswith(b'OpusTags'):
                    self.opus_tags_seen = True
                    continue
            
            # 按 segment 分割页面体，每个 segment 是一个 Opus 帧
            if self.opus_head_seen and self.opus_tags_seen:
                offset = 0
                for segment_size in segment_table:
                    if segment_size > 0 and offset + segment_size <= len(body):
                        frame = bytes(body[offset:offset + segment_size])
                        packets.append(frame)
                        self.packet_count += 1
                    offset += segment_size
        
        return packets
    
    def create_binary_protocol2(self, opus_frame: bytes, timestamp_ms: int) -> bytes:
        """将 raw Opus 帧封装成 BinaryProtocol2 格式。"""
        import struct
        # BinaryProtocol2 格式:
        # [version:2][type:2][reserved:4][timestamp:4][payload_size:4][payload:...]
        version = 2
        msg_type = 0  # Opus audio
        reserved = 0
        payload_size = len(opus_frame)
        
        header = struct.pack('>HHII', version, msg_type, reserved, timestamp_ms)
        header += struct.pack('>I', payload_size)
        
        return header + opus_frame


def create_binary_protocol2(opus_frame: bytes, timestamp_ms: int) -> bytes:
    """将 raw Opus 帧封装成 BinaryProtocol2 格式。"""
    import struct
    # BinaryProtocol2 格式:
    # [version:2][type:2][reserved:4][timestamp:4][payload_size:4][payload:...]
    version = 2
    msg_type = 0  # Opus audio
    reserved = 0
    payload_size = len(opus_frame)
    
    header = struct.pack('>HHII', version, msg_type, reserved, timestamp_ms)
    header += struct.pack('>I', payload_size)
    
    return header + opus_frame


async def _push_opus_to_target(stream_url: str, target_url: str):
    """后台任务：ffmpeg 转码电台流 → WebSocket 推送 raw Opus 帧到 StackChan。

    架构：
    - ffmpeg 输出 raw PCM 格式（20ms 帧）
    - 用 BinaryProtocol2 封装后通过 WebSocket 发送
    - StackChan 端直接解码

    自动重连：当源流断开或 ffmpeg 超时时，自动重新提取流地址、重启 ffmpeg、
    重连 WebSocket 继续推流，最多连续重连 10 次。
    """
    import asyncio
    import websockets
    from urllib.parse import urlparse

    global _current_ffmpeg_proc, _current_radio_key, _current_radio_stream_url, _push_task, _push_target_url

    # 转换 HTTP URL 为 WebSocket URL
    parsed = urlparse(target_url)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    ws_url = f"{ws_scheme}://{parsed.netloc}/audio"

    byte_count = 0
    frame_count = 0
    timestamp_ms = 0

    # PCM 帧大小：20ms * 16kHz * 2 bytes = 640 bytes
    pcm_frame_size = 640  # 20ms of 16kHz 16-bit mono

    # 初始化 Opus 编码器
    try:
        import opuslib
        opus_encoder = opuslib.Encoder(16000, 1, opuslib.APPLICATION_VOIP)
        print(f"[DEBUG] Opus 编码器初始化成功", flush=True)
    except ImportError:
        print(f"[ERROR] opuslib 未安装，无法编码 Opus", flush=True)
        logger.error("opuslib not installed")
        return

    # 重连参数
    max_reconnects = 10
    reconnect_count = 0
    reconnect_delay = 2  # 重连间隔秒数
    current_stream_url = stream_url

    try:
        while reconnect_count <= max_reconnects:
            # ── 阶段 1：启动 ffmpeg ──
            if reconnect_count > 0:
                # 重新提取流地址（旧的可能已失效）
                page_url = _RADIO_URLS.get(_current_radio_key)
                if page_url:
                    new_url = await _resolve_stream_url(page_url)
                    if new_url:
                        current_stream_url = new_url
                        logger.info("重连 #%d：新流地址 %s", reconnect_count, current_stream_url)
                    else:
                        logger.warning("重连 #%d：无法提取新流地址，沿用旧地址", reconnect_count)
                print(f"[DEBUG] 重连 #{reconnect_count}，启动 ffmpeg: {current_stream_url}", flush=True)

            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
                "-i", current_stream_url,
                "-ar", "16000",
                "-ac", "1",
                "-f", "s16le",
                "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _current_ffmpeg_proc = proc
            logger.info("ffmpeg 已启动 (reconnect=%d)", reconnect_count)

            # ── 阶段 2：连接 WebSocket 并推流 ──
            try:
                print(f"[DEBUG] 连接 WebSocket: {ws_url}", flush=True)
                async with websockets.connect(
                    ws_url,
                    ping_interval=None,
                    close_timeout=5,
                ) as ws:
                    print(f"[DEBUG] WebSocket 已建立", flush=True)
                    logger.info("WebSocket 连接已建立")

                    # 持续读取 ffmpeg 输出并推送
                    while True:
                        pcm_data = await asyncio.wait_for(
                            proc.stdout.readexactly(pcm_frame_size), timeout=15.0
                        )

                        if not pcm_data:
                            print(f"[DEBUG] ffmpeg 输出结束", flush=True)
                            logger.info("ffmpeg 输出结束")
                            break

                        byte_count += len(pcm_data)

                        try:
                            opus_frame = opus_encoder.encode(pcm_data, pcm_frame_size // 2)
                        except Exception as e:
                            print(f"[ERROR] Opus 编码失败: {e}", flush=True)
                            logger.error("Opus encode failed: %s", e)
                            continue

                        bp2_frame = create_binary_protocol2(opus_frame, timestamp_ms)
                        await ws.send(bp2_frame)

                        frame_count += 1
                        timestamp_ms += 20

                        if frame_count % 100 == 0:
                            print(f"[DEBUG] 已发送 {frame_count} 帧, timestamp={timestamp_ms}ms", flush=True)
                            logger.info("已发送 %d 帧, timestamp=%dms", frame_count, timestamp_ms)

                # WebSocket 正常关闭 → 可能是 StackChan 主动断开（触摸中断）
                logger.info("WebSocket 连接正常关闭，停止推流")
                break

            except asyncio.TimeoutError:
                # ffmpeg 15 秒没产出数据 → 源流可能断了，尝试重连
                logger.warning("ffmpeg 15秒未产出数据，准备重连 (reconnect=%d/%d)",
                               reconnect_count + 1, max_reconnects)
            except websockets.exceptions.ConnectionClosed as e:
                # WebSocket 被对端关闭 → 如果是 StackChan 触摸中断，不重连
                logger.info("WebSocket 连接关闭: code=%d, reason=%s", e.code, e.reason)
                break
            except Exception as e:
                logger.exception("推流异常: %s", e)
            finally:
                # 确保 ffmpeg 进程被清理
                if proc.returncode is None:
                    proc.kill()
                    try:
                        await proc.wait()
                    except Exception:
                        pass
                _current_ffmpeg_proc = None

            # ── 阶段 3：等待后重连 ──
            reconnect_count += 1
            if reconnect_count <= max_reconnects:
                print(f"[DEBUG] {reconnect_delay}秒后重连 (#{reconnect_count}/{max_reconnects})", flush=True)
                logger.info("%d秒后重连 #%d/%d", reconnect_delay, reconnect_count, max_reconnects)
                await asyncio.sleep(reconnect_delay)

        if reconnect_count > max_reconnects:
            logger.warning("已达最大重连次数 %d，停止推流", max_reconnects)

        logger.info("推流结束，共发送 %d 帧 (%d bytes)，重连 %d 次", frame_count, byte_count, reconnect_count)

    except Exception as e:
        logger.exception("推流主循环异常: %s", e)
    finally:
        _current_ffmpeg_proc = None
        _current_radio_key = None
        _current_radio_stream_url = None
        _push_target_url = None
        _push_task = None
        logger.info("电台已自动清理")


@http_app.get("/radio/play/{key}")
async def radio_play(key: str, target_url: str):
    """GET /radio/play/{key}?target_url=...：开始播放电台并推送到 StackChan。
    
    - key: 电台标识
    - target_url: StackChan 的 Opus 接收端点（如 http://192.168.x.x:8888/audio）
    
    同一时刻只允许一个电台播放，新电台会终止旧电台。
    """
    global _current_radio_key, _current_radio_stream_url, _push_task, _push_target_url

    page_url = _RADIO_URLS.get(key)
    if not page_url:
        return JSONResponse(
            content={"error": f"未知电台: {key}", "available": list(_RADIO_URLS.keys())},
            status_code=404,
        )

    # 切换电台：终止旧的推流任务和 ffmpeg
    if _push_task and not _push_task.done():
        logger.info("终止旧推流任务")
        _kill_current_ffmpeg()
        _push_task.cancel()
        try:
            await _push_task
        except asyncio.CancelledError:
            pass

    stream_url = await _resolve_stream_url(page_url)
    if not stream_url:
        return JSONResponse(
            content={"error": f"无法提取流地址: {page_url}"},
            status_code=502,
        )

    _current_radio_key = key
    _current_radio_stream_url = stream_url
    _push_target_url = target_url
    
    # 启动后台推流任务
    _push_task = asyncio.create_task(_push_opus_to_target(stream_url, target_url))
    logger.info("/radio/play/%s -> push to %s", key, target_url)

    return {
        "status": "playing",
        "key": key,
        "target_url": target_url,
        "source": stream_url,
    }


@http_app.get("/radio/stop")
async def radio_stop():
    """GET /radio/stop：停止当前电台。"""
    global _current_radio_key, _current_radio_stream_url, _push_task, _push_target_url
    
    if _push_task and not _push_task.done():
        _kill_current_ffmpeg()
        _push_task.cancel()
        try:
            await _push_task
        except asyncio.CancelledError:
            pass
    
    _current_radio_key = None
    _current_radio_stream_url = None
    _push_task = None
    _push_target_url = None
    logger.info("/radio/stop")
    return {"status": "stopped"}


async def _stop_radio_push_after_notify() -> None:
    """设备接收通知后主动停掉电台推流。

    推流任务断线后 2 秒会自动重连，不停的话被打断的电台会重新抢回设备、
    盖掉云端播报。
    """
    global _current_radio_key, _current_radio_stream_url, _push_task, _push_target_url

    if _push_task is not None and not _push_task.done():
        _kill_current_ffmpeg()
        _push_task.cancel()
        try:
            await _push_task
        except asyncio.CancelledError:
            pass
    if _push_task is not None or _current_radio_key is not None:
        logger.info("notify 送达后停止电台推流")
    _current_radio_key = None
    _current_radio_stream_url = None
    _push_task = None
    _push_target_url = None


@http_app.get("/radio/status")
async def radio_status():
    """GET /radio/status：当前电台状态。"""
    if _current_radio_key:
        return {
            "status": "playing",
            "key": _current_radio_key,
            "source": _current_radio_stream_url,
            "target_url": _push_target_url,
            "pushing": _push_task is not None and not _push_task.done(),
        }
    return {"status": "idle"}


# ── 入口 ─────────────────────────────────────────────────────────────

# 仅当直接运行 `python server.py` 时执行；被 import 时跳过。
if __name__ == "__main__":
    import threading
    import uvicorn

    # 打印启动配置，方便排障时确认环境变量是否生效。
    logger.info("pi-xiaozhi-mcp server starting")
    logger.info("  PI_BIN=%s", PI_BIN)
    logger.info("  PI_WORKDIR=%s", PI_WORKDIR)
    logger.info("  PI_EXTRA_ARGS=%s", PI_EXTRA_ARGS)
    logger.info("  PI_SYNC_TIMEOUT=%ds", PI_SYNC_TIMEOUT)
    logger.info("  PI_NOTIFY_URL=%s", PI_NOTIFY_URL or "(disabled)")
    logger.info("  PI_ALERT_URL=%s", PI_ALERT_URL or "(disabled)")

    # 在后台线程启动 uvicorn，服务 HTTP 端点（端口 8787）
    def run_http_server():
        uvicorn.run(http_app, host="0.0.0.0", port=8787, log_level="info")

    http_thread = threading.Thread(target=run_http_server, daemon=True)
    http_thread.start()
    logger.info("HTTP server started on port 8787")

    # 进入 MCP stdio 主循环，等待 mcp_bridge 通过 stdin 发 JSON-RPC。
    mcp.run()
