"""点歌发送链路的防重复送达守卫（纯逻辑 + httpx 异常分类，可离线单测）。

覆盖两类「看起来失败了、其实可能已经送达」的危险窗口：

1. 自动解析总预算（Hook ``chat.receive.after_process``）：
   从宿主本机接收时间 ``received_at`` 起算，总预算 20 秒；排队已耗时间先扣掉。
   超时后先取消并限时回收在途任务（不在后台残留补发任务），再按「是否已确认发送」决定：
   - 已确认发送 → 返回 ``abort``（歌已经发了，不能再放原链接给 Planner 聊一遍）；
   - 未确认发送 → 返回 ``continue``（放行原消息，交由正常聊天流程处理）。

2. 文件投递未确认（NapCat ``upload_group_file`` / ``upload_private_file``）：
   上传超时或传输层异常时，文件可能已经被 QQ 收下，也可能没收到。
   用户裁决（甲方案，2026-12-28）：此时**停止换源、换候选与降级补发卡片**，
   只给一句「请先核对聊天记录」的提示。明确收到 HTTP 错误状态或 NapCat 业务拒绝
   仍按普通失败处理（原有换源/降级逻辑不变）。
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

import httpx

#: 自动解析内部总预算（秒）与宿主 Hook 硬超时（毫秒）。
#: 硬超时多出的 5 秒留给「取消任务 + 收尾清理」，保证内部超时一定先于宿主超时触发。
AUTO_PARSE_BUDGET_SECONDS = 20.0
AUTO_PARSE_HOOK_TIMEOUT_MS = 25_000
#: 超时后等待被取消任务退出的上限（秒）。
_CANCEL_DRAIN_SECONDS = 2.0

#: outcome 字典中代表「文件投递未确认」的 kind 值。
UNCONFIRMED_KIND = "file_unconfirmed"

#: 按 asyncio Task 隔离的「最近一次 _send_song 是否投递未确认」标记，并发会话互不污染。
_unconfirmed_var: ContextVar[bool] = ContextVar("mr_delivery_unconfirmed", default=False)


@dataclass
class _AutoParseState:
    confirmed: bool = False


_auto_parse_state: ContextVar[Optional[_AutoParseState]] = ContextVar(
    "mr_auto_parse_state", default=None
)


def is_upload_timeout_exc(exc: BaseException) -> bool:
    """超时或 HTTP 传输层异常属于「投递状态不明」，区别于对方明确拒绝的 HTTP 4xx/业务码。"""
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def upload_is_unconfirmed(api: Any, data: Any) -> bool:
    """同时兼容真实 MusicSearchClient（返回标记 dict + 实例属性）与测试替身返回值。"""
    if isinstance(data, Mapping) and data.get("delivery_unconfirmed") is True:
        return True
    return bool(getattr(api, "last_upload_unconfirmed", False))


async def napcat_upload_guarded(
    api: Any, file_path: str, *, logger: Any = None, **kwargs: Any
) -> Tuple[bool, Any]:
    """调用 ``api.napcat_upload_file``，把超时/断连异常归一成未确认标记返回。

    真实 ``napcat_upload_file`` 内部已捕获异常返回 False，这里同时兜住测试桩直接抛异常的情况，
    避免未捕获的上传超时绕过换源循环之外的错误处理。
    """
    try:
        return await api.napcat_upload_file(file_path, **kwargs)
    except Exception as exc:
        unconfirmed = is_upload_timeout_exc(exc)
        if logger is not None:
            logger.warning(
                "NapCat 上传调用异常: %s (投递未确认=%s)", type(exc).__name__, unconfirmed
            )
        return False, ({"delivery_unconfirmed": True} if unconfirmed else {})


def mark_delivery_unconfirmed(outcome: Optional[Dict[str, str]] = None) -> None:
    """记录当前任务出现投递未确认，并同步写回 outcome（若调用方提供）。"""
    _unconfirmed_var.set(True)
    if outcome is not None:
        outcome["kind"] = UNCONFIRMED_KIND
        outcome["reason"] = "NapCat 上传超时或连接中断，投递状态未确认"


def delivery_unconfirmed_seen() -> bool:
    return _unconfirmed_var.get()


def is_unconfirmed_outcome(outcome: Optional[Mapping[str, Any]]) -> bool:
    return outcome is not None and outcome.get("kind") == UNCONFIRMED_KIND


def unconfirmed_notice(display: str) -> str:
    """发给用户看的核对提示（命令返回文本 / Hook 显式提示共用）。"""
    return (
        f"「{display}」的音频文件上传超时或连接中断，投递结果未确认"
        "（可能已送达，也可能未收到）。请先核对聊天记录，确认没收到后再重新点歌。"
    )


def unconfirmed_tool_reply(display: str) -> Dict[str, str]:
    """返回给 Planner 的工具结果：明确要求如实转述且不要重试。"""
    return {
        "content": (
            f"「{display}」的音频文件投递状态未确认（可能已发到聊天里，也可能没发出去）。"
            "请先告知用户核对聊天记录；不要重复调用本工具，也不要换平台或换候选重发。"
        )
    }


def send_side_effect_guard(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """包装 ``_send_song``：每次进入重置任务内未确认标记；自动解析中成功返回则记已确认发送。"""
    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        _unconfirmed_var.set(False)
        result = await func(*args, **kwargs)
        state = _auto_parse_state.get()
        if result and state is not None:
            state.confirmed = True
        return result

    return wrapper


def remaining_auto_parse_seconds(
    message: Any, budget: float = AUTO_PARSE_BUDGET_SECONDS, *, now: Optional[datetime] = None
) -> float:
    """从宿主 ``received_at``（本机 ISO 时间字符串或 datetime）起算剩余预算（秒）。

    ``received_at`` 缺失或格式异常时回退为完整预算，不因此误杀正常音乐链接。
    """
    raw = message.get("received_at") if isinstance(message, Mapping) else None
    if raw is None or raw == "":
        return float(budget)
    try:
        received = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
        current = now if now is not None else datetime.now(received.tzinfo)
        elapsed = (current - received).total_seconds()
    except (TypeError, ValueError):
        return float(budget)
    return max(0.0, float(budget) - max(0.0, elapsed))


async def run_auto_parse_budget(
    factory: Callable[[], Awaitable[Dict[str, Any]]],
    *,
    remaining: float,
    logger: Any = None,
    budget_label: float = AUTO_PARSE_BUDGET_SECONDS,
) -> Dict[str, Any]:
    """在剩余预算内执行解析协程并处理超时分支（取消 + 限时回收 + 已发判定）。"""
    def _log(level: str, msg: str, *args: Any) -> None:
        if logger is not None:
            getattr(logger, level)(msg, *args)

    if remaining <= 0:
        _log("warning", "自动解析排队已耗尽 %.0fs 预算，跳过解析并放行原消息", budget_label)
        return {"action": "continue"}

    state = _AutoParseState()
    token = _auto_parse_state.set(state)
    task = asyncio.create_task(factory())
    try:
        done, _pending = await asyncio.wait({task}, timeout=remaining)
        if task in done:
            return task.result()
        task.cancel()
        await asyncio.wait({task}, timeout=_CANCEL_DRAIN_SECONDS)
        if state.confirmed:
            _log("warning", "音乐已确认发送，自动解析收尾超时（预算 %.0fs），仍拦截原消息", budget_label)
            return {"action": "abort"}
        _log("warning", "自动解析超过 %.0fs 预算且未确认发送，放行原消息", budget_label)
        return {"action": "continue"}
    finally:
        _auto_parse_state.reset(token)
