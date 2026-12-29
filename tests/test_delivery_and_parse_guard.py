"""v1.9.0 可靠性补强（A 打底）离线回归测试：直连代理隔离、Tool 超时、解析预算、防重发。

全部走 FakeHost / MockTransport / 纯协程桩，不访问外网、不写桌面文件。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import plugin as plugin_module
import mr_send_guard as guard
from audio_cache import MusicAudioCache
from bilibili_api import BilibiliClient
from music_api import MusicSearchClient, SongInfo
from test_music_request import _FakeCache, _ScenarioAPI, _TARGET_SONG, _prepare_plugin

_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def _set_bad_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _PROXY_VARS:
        monkeypatch.setenv(name, "http://127.0.0.1:1")


# ================================================================ A1. trust_env=False


def test_music_clients_ignore_env_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_bad_proxies(monkeypatch)
    client = MusicSearchClient(napcat_url="http://127.0.0.1:9999", napcat_token="tok")

    async def _close() -> None:
        await client._netease.aclose()
        await client._qq.aclose()
        if client._napcat is not None:
            await client._napcat.aclose()

    try:
        assert client._netease.trust_env is False
        assert client._qq.trust_env is False
        assert client._napcat is not None and client._napcat.trust_env is False
        assert not client._netease._mounts, "存在代理 mount 说明仍会尝试走环境代理"
    finally:
        asyncio.run(_close())


def test_bilibili_client_and_audio_cache_ignore_env_proxies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    _set_bad_proxies(monkeypatch)
    bili = BilibiliClient()

    async def _run_cache() -> bool:
        cache = MusicAudioCache(
            str(tmp_path / "m"), str(tmp_path / "n"),
            max_size_bytes=1024 * 1024, expire_seconds=3600,
            max_file_size_bytes=1024 * 1024, download_timeout_seconds=5,
        )
        await cache.initialize()
        try:
            assert cache._client is not None
            return cache._client.trust_env
        finally:
            await cache.close()

    try:
        assert bili._client.trust_env is False
        assert asyncio.run(_run_cache()) is False
    finally:
        asyncio.run(bili._client.aclose())


# ================================================================ A2. Tool timeout_ms


def test_search_tool_declares_180s_timeout_and_stays_visible() -> None:
    info = plugin_module.MusicRequestPlugin.search_and_play_music.__maibot_component_info__
    assert info.metadata.get("timeout_ms") == 180_000
    assert info.metadata.get("visibility") == "visible"


# ================================================================ A3. Hook 内部预算


def test_remaining_budget_subtracts_queue_wait_and_handles_bad_input() -> None:
    now = datetime(2026, 12, 29, 12, 0, 0)
    recent = {"received_at": (now - timedelta(seconds=6)).isoformat(timespec="microseconds")}
    assert guard.remaining_auto_parse_seconds(recent, now=now) == pytest.approx(14.0)
    old = {"received_at": (now - timedelta(seconds=25)).isoformat()}
    assert guard.remaining_auto_parse_seconds(old, now=now) == 0.0
    assert guard.remaining_auto_parse_seconds({}, now=now) == 20.0
    assert guard.remaining_auto_parse_seconds({"received_at": "bad-time"}, now=now) == 20.0


def test_budget_runner_normal_completion() -> None:
    async def _factory() -> dict:
        return {"action": "abort", "tag": "done"}

    assert asyncio.run(guard.run_auto_parse_budget(_factory, remaining=1.0)) == {
        "action": "abort", "tag": "done",
    }


def test_budget_timeout_unconfirmed_continues_and_cancels_inner_task() -> None:
    cleaned: list[str] = []

    async def _factory() -> dict:
        try:
            await asyncio.sleep(5)
            return {"action": "abort"}
        finally:
            cleaned.append("cancelled")

    res = asyncio.run(guard.run_auto_parse_budget(_factory, remaining=0.05))
    assert res == {"action": "continue"}
    assert cleaned == ["cancelled"], "超时后内层任务必须已取消退出，不能留后台补发"


def test_budget_timeout_after_confirmed_send_aborts() -> None:
    @guard.send_side_effect_guard
    async def _fake_send() -> bool:
        return True

    async def _factory() -> dict:
        assert await _fake_send() is True
        # 模拟歌已发出，收尾步骤卡住超过总预算
        await asyncio.sleep(5)
        return {"action": "abort"}

    res = asyncio.run(guard.run_auto_parse_budget(_factory, remaining=0.05))
    assert res == {"action": "abort"}, "歌已确认发送时超时绝不能再放行原链接给 LLM"


def test_budget_already_exhausted_skips_factory() -> None:
    called: list[bool] = []

    async def _factory() -> dict:
        called.append(True)
        return {"action": "abort"}

    assert asyncio.run(guard.run_auto_parse_budget(_factory, remaining=0)) == {"action": "continue"}
    assert called == []


def test_hook_declares_25s_hard_timeout_and_normal_link_still_aborts(monkeypatch: pytest.MonkeyPatch) -> None:
    info = plugin_module.MusicRequestPlugin.parse_music_link.__maibot_component_info__
    assert info.timeout_ms == 25_000

    plugin, _host = _prepare_plugin()

    async def _ref(_url: str):
        return SimpleNamespace(platform="163", song_id="2010064341")

    async def _send(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(plugin, "_ref_from_url", _ref)
    monkeypatch.setattr(plugin, "_send_song", _send)
    res = asyncio.run(plugin.parse_music_link(message={
        "session_id": "s1", "processed_plain_text": "https://music.163.com/song?id=2010064341",
    }))
    assert res == {"action": "abort"}


def test_hook_budget_timeout_without_send_returns_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, _host = _prepare_plugin()
    cleaned: list[bool] = []

    async def _slow_inner(_t: Any, _s: str, _x: str) -> dict:
        try:
            await asyncio.sleep(5)
            return {"action": "abort"}
        finally:
            cleaned.append(True)

    monkeypatch.setattr(plugin, "_parse_music_link_inner", _slow_inner)
    monkeypatch.setattr(plugin_module, "remaining_auto_parse_seconds", lambda _m: 0.05)
    res = asyncio.run(plugin.parse_music_link(message={
        "session_id": "s1", "processed_plain_text": "https://music.163.com/song?id=1",
    }))
    assert res == {"action": "continue"} and cleaned == [True]


# ================================================================ A4. 投递未确认（甲）


async def _close_clients(client: MusicSearchClient) -> None:
    await client._netease.aclose()
    await client._qq.aclose()
    if client._napcat is not None:
        await client._napcat.aclose()


def _run_upload_with_handler(handler: Any) -> tuple[bool, dict, bool]:
    client = MusicSearchClient(napcat_url="")
    client._napcat = httpx.AsyncClient(
        base_url="http://127.0.0.1:9999", transport=httpx.MockTransport(handler), trust_env=False,
    )
    client._napcat_upload_timeout = 5

    async def _go() -> tuple[bool, dict, bool]:
        try:
            ok, data = await client.napcat_upload_file("/app/cache/a.mp3", group_id="123")
            return ok, data, client.last_upload_unconfirmed
        finally:
            await _close_clients(client)

    return asyncio.run(_go())


def test_napcat_upload_timeout_marks_delivery_unconfirmed() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow qq server", request=request)

    ok, data, unconfirmed = _run_upload_with_handler(_handler)
    assert ok is False and unconfirmed is True
    assert data.get("delivery_unconfirmed") is True


def test_napcat_upload_transport_disconnect_marks_delivery_unconfirmed() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("peer closed mid-upload", request=request)

    ok, _data, unconfirmed = _run_upload_with_handler(_handler)
    assert ok is False and unconfirmed is True


def test_napcat_upload_explicit_http_or_business_rejection_is_definite_failure() -> None:
    def _http500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "upstream"})

    ok1, d1, u1 = _run_upload_with_handler(_http500)
    assert ok1 is False and u1 is False and "delivery_unconfirmed" not in d1

    def _biz_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "failed", "retcode": 1001})

    ok2, _d2, u2 = _run_upload_with_handler(_biz_fail)
    assert ok2 is False and u2 is False


def _prepare_file_plugin():
    plugin, host = _prepare_plugin(play_mode="file")
    plugin._cache = _FakeCache()
    plugin._qq_targets["s1"] = {"group_id": "12345"}
    return plugin, host


class _UnconfirmedUploadAPI(_ScenarioAPI):
    def __init__(self, songs: list[SongInfo], response: tuple[bool, dict]) -> None:
        super().__init__(songs, unplayable=set())
        self._response = response
        self.upload_attempts = 0

    async def napcat_upload_file(self, file_path, *, name="", group_id="", user_id="", timeout_seconds=None):
        self.upload_attempts += 1
        self.uploads.append({"name": name, "group_id": group_id, "user_id": user_id})
        return self._response


def test_tool_stops_all_candidates_and_platforms_when_delivery_unconfirmed() -> None:
    second = SongInfo(song_id="other", name="晚安糖果罐", artists="洛天依", platform="163")
    plugin, host = _prepare_file_plugin()
    api = _UnconfirmedUploadAPI([_TARGET_SONG, second], (False, {"delivery_unconfirmed": True}))
    plugin._api = api

    result = asyncio.run(plugin.search_and_play_music(
        query="晚安糖果罐", stream_id="s1", send_as="file", processed_plain_text="晚安糖果罐发文件",
    ))

    assert "投递状态未确认" in result["content"] and "核对聊天记录" in result["content"]
    assert api.upload_attempts == 1, f"未确认时不得换候选或换平台重传，实际上传 {api.upload_attempts} 次"
    assert not any(s.startswith("qq:") for s in api.searches), f"不得继续搜下一个平台: {api.searches}"
    assert not host.calls_of("send.custom"), "投递未确认时不得补发降级卡片"


def test_tool_business_failure_still_degrades_or_retries_normally() -> None:
    """反向对照：对方明确返回业务失败（非超时断连）时，原有降级链路不受影响。"""
    plugin, host = _prepare_file_plugin()
    api = _UnconfirmedUploadAPI([_TARGET_SONG], (False, {"status": "failed", "retcode": 1001}))
    plugin._api = api

    asyncio.run(plugin.search_and_play_music(
        query="晚安糖果罐", stream_id="s1", send_as="file", processed_plain_text="晚安糖果罐发文件",
    ))
    assert api.upload_attempts >= 1
    assert host.calls_of("send.custom"), "业务明确失败时应仍按原逻辑降级卡片或换源"


def test_tool_vcpedia_pinned_unconfirmed_does_not_fall_back_to_platform() -> None:
    plugin, _host = _prepare_file_plugin()
    cfg = plugin_module.MusicRequestConfig().model_dump()
    cfg["bilibili"]["enabled"] = True
    cfg["bilibili"]["vcpedia_lookup"] = True
    plugin.set_plugin_config(cfg)
    api = _UnconfirmedUploadAPI([], (False, {"delivery_unconfirmed": True}))
    plugin._api = api
    bili_song = SongInfo(song_id="BV1test", name="晚安糖果罐", artists="洛天依", platform="bili")

    async def _pinned(*_a: Any, **_kw: Any) -> SongInfo:
        return bili_song

    plugin._vcpedia_pinned_song = _pinned  # type: ignore[assignment]
    result = asyncio.run(plugin.search_and_play_music(
        query="晚安糖果罐", stream_id="s1", send_as="file", processed_plain_text="晚安糖果罐发文件",
    ))
    assert "投递状态未确认" in result["content"]
    assert api.upload_attempts == 1
    assert api.searches == [], f"VCPedia 投递未确认后不得再走平台链: {api.searches}"


def test_command_unconfirmed_returns_notice_without_second_artifact() -> None:
    plugin, host = _prepare_file_plugin()
    api = _UnconfirmedUploadAPI([_TARGET_SONG], (False, {"delivery_unconfirmed": True}))
    plugin._api = api

    ok, resp, _level = asyncio.run(plugin.cmd_点歌(
        matched_groups={"pfx": "/", "query": "晚安糖果罐"}, stream_id="s1",
    ))
    assert ok is False and "核对聊天记录" in resp
    assert api.upload_attempts == 1
    assert not host.calls_of("send.custom")


def test_hook_delivery_unconfirmed_notifies_once_and_aborts(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin, host = _prepare_plugin()

    async def _ref(_url: str):
        return SimpleNamespace(platform="163", song_id="1")

    async def _send_by_ref(*_a: Any, **_kw: Any) -> bool:
        guard.mark_delivery_unconfirmed()
        return False

    monkeypatch.setattr(plugin, "_ref_from_url", _ref)
    monkeypatch.setattr(plugin, "_send_by_ref", _send_by_ref)
    res = asyncio.run(plugin.parse_music_link(message={
        "session_id": "s1", "processed_plain_text": "https://music.163.com/song?id=1",
    }))
    assert res == {"action": "abort"}
    texts = [c for c in host.calls_of("send.text")]
    assert len(texts) == 1 and "核对聊天记录" in str(texts[0])
