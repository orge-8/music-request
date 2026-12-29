"""点歌插件 —— 搜索点歌、解析音乐链接与分享卡片，发送语音音频或音乐卡片。

支持网易云音乐（163）与 QQ音乐（qq）双平台，两种播放形态：
    - `card`  音乐卡片（网易云走平台型 music 段；QQ音乐由插件自解析直链与元数据构卡）
    - `voice` 语音音频（可让 MaiBot 下载到本地共享缓存后交给 NapCat 发送）

三个入口：
    - `@Command`   `/点歌 [163|qq] <歌曲名>`、`/选歌 <序号>`、`/点歌状态`
    - `@Tool`      `search_and_play_music`（LLM 自然语言点歌）
    - `@HookHandler` 入站解析音乐链接 / 分享卡片，命中即发送并拦下这条消息

注意事项（都是实测结论，改动前先读）：
    - 本文件**不能**写 `from __future__ import annotations`：Runner 用
      `spec_from_file_location` 加载且不注册 `sys.modules`，注解被字符串化后
      pydantic 会解析不了配置模型。
    - 同目录模块用「相对导入优先 + 平铺兜底」：Runner 以包方式加载插件目录，
      相对导入会把辅助模块挂成 `<插件名>.*` 命名空间，避免与同进程其他插件的
      顶层模块重名；平铺兜底（配合下面这段 sys.path 补丁）保证脚本直跑与
      本地测试也能正常导入。
    - 命令的第三个返回值是**拦截级别**（0 不拦 / 1 拦但对 replyer 可见 / 2 拦且隐藏），
      不是优先级。没发出去就别拦，否则用户会觉得"命令石沉大海"。
"""

import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

# 平铺导入兜底的路径保障：包式加载下用不到，脚本直跑/本地测试时靠它找到辅助模块
_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from maibot_sdk import Command, Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import (
    CONFIG_RELOAD_SCOPE_SELF,
    ErrorPolicy,
    HookMode,
    HookOrder,
    ToolParameterInfo,
    ToolParamType,
)

try:  # 包式加载优先（Runner 主路径）：模块挂到 <插件名>.* 命名空间，避免跨插件重名
    from .audio_cache import AudioCacheError, MusicAudioCache, write_cache_probe
    from .mr_send_guard import (
        AUTO_PARSE_HOOK_TIMEOUT_MS, delivery_unconfirmed_seen, is_unconfirmed_outcome,
        mark_delivery_unconfirmed, napcat_upload_guarded, remaining_auto_parse_seconds,
        run_auto_parse_budget, send_side_effect_guard, unconfirmed_notice,
        unconfirmed_tool_reply, upload_is_unconfirmed,
    )
    from .local_library import (
        PLATFORM_LOCAL,
        LocalSongLibrary,
        keyword_tokens,
        track_to_song_info_fields,
    )
    from .music_api import (
        MusicAPIResponseError, MusicSearchClient, SongInfo, install_secret_scrubber,
    )
    from .search_rank import (
        TITLE_CREDIBILITY_LINE,
        rank_songs,
        score_song,
        split_by_artist_match,
        title_retry_token,
    )
    from .url_parser import (
        PLATFORM_BILI,
        PLATFORM_NETEASE,
        PLATFORM_QQ,
        MusicCardInfo,
        MusicRef,
        extract_urls,
        parse_music_card_text,
        parse_music_url,
        strip_card_injected_text,
    )
except ImportError:  # 平铺兜底：脚本直跑 / 本地测试 / 旧式加载
    from audio_cache import AudioCacheError, MusicAudioCache, write_cache_probe
    from mr_send_guard import (
        AUTO_PARSE_HOOK_TIMEOUT_MS, delivery_unconfirmed_seen, is_unconfirmed_outcome,
        mark_delivery_unconfirmed, napcat_upload_guarded, remaining_auto_parse_seconds,
        run_auto_parse_budget, send_side_effect_guard, unconfirmed_notice,
        unconfirmed_tool_reply, upload_is_unconfirmed,
    )
    from local_library import (
        PLATFORM_LOCAL,
        LocalSongLibrary,
        keyword_tokens,
        track_to_song_info_fields,
    )
    from music_api import (
        MusicAPIResponseError, MusicSearchClient, SongInfo, install_secret_scrubber,
    )
    from search_rank import (
        TITLE_CREDIBILITY_LINE,
        rank_songs,
        score_song,
        split_by_artist_match,
        title_retry_token,
    )
    from url_parser import (
        PLATFORM_BILI,
        PLATFORM_NETEASE,
        PLATFORM_QQ,
        MusicCardInfo,
        MusicRef,
        extract_urls,
        parse_music_card_text,
        parse_music_url,
        strip_card_injected_text,
    )

__plugin_id__ = "github.orge-8.music-request"

logger = logging.getLogger(__name__)

SUPPORTED_CONFIG_VERSION = "1.9.0"

#: 歌词曲库插件 ID —— 本插件向它查询「某首 V家曲的原曲 B站标识」。
#: 通过跨插件只读 API `get_song_bilibili` 调用（能力 `api.call`）。
#: 未安装 / 未启用 / 未收录时一律静默回退到 B站搜索，不报错。
VCPEDIA_PLUGIN_ID = "org.mai-mai.cv-lyric-context"

#: VCPedia 联动查询结果的分类（v1.8.0 联动加固 P1-C）。
#: 此前所有失败都只有一条 INFO 日志，真机排查分不清「插件没装」还是
#: 「超时」还是「库里没这首歌」。分类后内存计数，/点歌联动自检 可查。
#: 全部是内存态：重启清零，不落盘、不上报。
_VCPEDIA_OUTCOMES: Tuple[str, ...] = (
    "hit",                    # 命中原曲并直连（含 prefix 采纳）
    "not_found_or_no_bvid",   # 库里没这首歌 / 有歌但没采集 B站标识 / 点名翻唱
    "timeout",                # 超过契约 3s 预算（wait_for 兜底或 Host 超时）
    "not_installed",          # Host 找不到提供方插件（未安装/未启用）
    "no_api_proxy",           # 老 Host 没有 ctx.api 能力代理
    "schema_mismatch",        # 返回形状不符合契约（占位结构/旧版缺键等）
    "error",                  # 其它未预期异常
)


def _classify_vcpedia_exception(exc: BaseException) -> str:
    """把跨插件调用异常归到五分类之一（供日志与计数）。

    判据按「最具体优先」：AttributeError 一定是代理缺失；超时单列；
    「未安装/未启用」靠 Host 错误消息关键词识别（Host 侧找不到提供方
    时抛 RuntimeError，消息含这些词）；其余归 error。
    """
    if isinstance(exc, AttributeError):
        return "no_api_proxy"
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    msg = str(exc)
    if any(k in msg for k in ("未安装", "未启用", "not found", "not installed", "找不到")):
        return "not_installed"
    return "error"

#: LLM 工具入参里的「显式平台」别名表。
#:
#: 必须与 `_resolve_platform` 分开：后者对无法识别的值会**兜底成默认平台**，
#: 用它判断「用户是否显式指定了平台」会误判——空串或乱码都会变成 163，
#: 于是 `/点歌` 的显式平台语义和「用户没说」就混成一件事了。
_PLATFORM_ALIASES: Dict[str, str] = {
    "163": PLATFORM_NETEASE,
    "网易": PLATFORM_NETEASE,
    "网易云": PLATFORM_NETEASE,
    "网易云音乐": PLATFORM_NETEASE,
    "netease": PLATFORM_NETEASE,
    "qq": PLATFORM_QQ,
    "qq音乐": PLATFORM_QQ,
    "qqmusic": PLATFORM_QQ,
    "bili": PLATFORM_BILI,
    "bilibili": PLATFORM_BILI,
    "b站": PLATFORM_BILI,
    "哔哩哔哩": PLATFORM_BILI,
}

# 待选列表的默认有效期（秒）
_DEFAULT_SELECT_TTL = 300

# LLM 工具路径的 NapCat 上传预算（秒）。
# Host 的 plugin.invoke_tool RPC 预算是 60s：内层上传超时必须留出
# 平台回落的时间，否则工具结果永远送不回模型（真机实锤 2026-09-26：
# 120s 默认超时导致 3 个僵尸调用各传一遍文件，用户收到 3 个重复文件）。
#
# 2026-10-22 上调 45 → 50：B站直连的原曲文件比音乐平台大（实测 4 分钟约 8.9MB，
# 上传耗时 28s），45s 对 6 分钟以上的曲目余量太薄。**不能再往上调**——
# 50s + 10s 回落 = 60s，正好卡满 RPC 预算；设 60s 会让工具结果丢失。
_TOOL_NAPCAT_UPLOAD_BUDGET = 50

#: VCPedia 直连的时长闸（秒）。
#:
#: 与 `bilibili.max_duration_seconds`（搜索结果候选过滤，默认 600）**语义不同**：
#: 这里判的是「能不能在上传预算内发完」，不是「这首值不值得播」。
#: 实测音频码率约 38.5KB/s、上传速度约 318KB/s ⇒ 50s 预算约覆盖 413s；
#: 取 420s 并留一点余量。超过就不直连，直接回退平台搜索，
#: 免得白等一次 50 秒超时（「洛天依带你铁道唱歌」系列单P 8.3 分钟，必然传不完）。
_VCPEDIA_MAX_DIRECT_SECONDS = 420

# 命令里允许的前缀字符归一化（全角 → 半角），便于与配置值比较
_PREFIX_NORMALIZE = {
    "／": "/", "＃": "#", "！": "!", "。": ".", "：": ":",
    "￥": "$", "％": "%", "－": "-", "＋": "+", "＝": "=",
}

# OneBot CQ 码里展示文本需要转义的字符
_CQ_TEXT_ESCAPES = {"&": "&amp;", ",": "&#44;", "[": "&#91;", "]": "&#93;"}

# 触发消息里的「发文件」意图关键词：LLM 点歌时若能取到触发消息文本，
# 命中关键词则无视 send_as 缺省强制用 file 形态。
# 真机实锤（2026-09-11）：用户明说「发晚安糖果罐的文件」，LongCat 只传了
# query 没传 send_as=file，结果按默认 voice 发了语音——靠工具描述里的提示
# 让模型自觉传参不可靠，代码层兜底才是硬约束。
#
# 注意：本正则只回答「这一句里提到文件关键词了吗」，**不判断是否定/反问**。
# 否定语境（「不要发文件」「为什么要发文件」）由 _has_file_intent 逐句过滤，
# 不能只看正则——真机/QA 实锤（2026-09-12）：纯正则会把否定句当正向意图，
# 反向兜底随即把形态从 voice 强制成 file，用户明说不要文件反而收到文件。
_RE_FILE_INTENT = re.compile(
    # 不在句内跨越句读符号，避免把相邻小句的词拼成一个意图
    r"发[^，。！？；、\n]{0,14}(文件|无损)|音频文件|好音质"
    r"|(发|要|给|来)(我)?(个|首|份|一下)?[^，。！？；、\n]{0,12}?(flac|ape)"
    r"|(要|来|来个|来份|给我)无损|无损.{0,4}(音质|版本|文件)",
    re.IGNORECASE,
)

# 否定 / 反问词：与文件关键词同现于同一小句时，视为「不要文件」
_RE_FILE_INTENT_NEG = re.compile(r"不|别|勿|无需|免了|没必要|干嘛|干什么|为什么|为啥|咋")


def _prefix_extra_text(query: str, matched_name: str) -> str:
    """查询串里超出「曲库命中歌名」的那部分（通常是歌手）。"""
    text = str(query or "").strip()
    name = str(matched_name or "").strip()
    if name and text.startswith(name):
        return text[len(name):].strip()
    return ""


def _mentions_any_name(text: str, names: Any) -> bool:
    """text 里是否出现 `names` 中的任一个（忽略空格与大小写）。

    用途：判断用户点的是原曲还是翻唱。歌手里既有中文（洛天依）也有英文
    （StarryLily），统一去空格 + 小写后做子串匹配即可覆盖。
    """
    haystack = str(text or "").replace(" ", "").lower()
    if not haystack:
        return False
    for name in names or []:
        needle = str(name or "").replace(" ", "").lower()
        if needle and needle in haystack:
            return True
    return False


def _appears_in_text(token: str, text: str) -> bool:
    """`token` 是否出现在 `text` 里（忽略空格与大小写）。

    用来判断查询串里的歌手是**用户自己说的**，还是模型/上游注入补进来的。
    真机 2026-10-22 21:48：用户只说了「放一首世末歌者」，Planner 传的
    query 却是 `世末歌者 洛天依`（洛天依既不是原曲歌手乐正绫，用户也没提），
    结果这一刀切否决了本可命中的原曲，随后三个平台都搜不到而全部失败。
    """
    needle = str(token or "").replace(" ", "").lower()
    haystack = str(text or "").replace(" ", "").lower()
    return bool(needle) and needle in haystack


def _platform_alias_in_text(text: str, platform: str) -> bool:
    """用户原话里是否提到了某个平台（用它的任一别名做子串匹配）。

    用来校验 LLM 传来的 `platform` 参数有没有依据。
    真机 2026-10-22 22:14：用户只说「放一首世末告白」，Planner 却传了
    `platform='qq'`。那一步绕过了 VCPedia 优先（按设计显式平台不查曲库），
    而 QQ 音乐登录态失效 → 全链路失败；可曲库里这首歌是有原曲标识的。
    """
    haystack = str(text or "").replace(" ", "").lower()
    if not haystack:
        return False
    for alias, mapped in _PLATFORM_ALIASES.items():
        if mapped == platform and alias.replace(" ", "").lower() in haystack:
            return True
    return False


class _RecentInboundText:
    """按 stream_id 记住最近一条**入站用户消息**的纯文本（短 TTL）。

    为什么需要这一层：`search_and_play_music` 的工具载荷里**没有用户原话**
    （只有 query / send_as / platform / stream_id），而所有「参数可信度校验」
    都必须拿原话做基准。真机 2026-10-22 22:27 实证：`trigger_text` 一直是空，
    于是 `platform` 校验与 prefix 的歌手校验**全部静默失效**——Planner 幻觉出的
    `platform='qq'` 一路生效，用户连点四首全部失败。

    入站文本由 `chat.receive.after_process` 钩子登记（那里能拿到 message）。
    只保留每个会话最近一条：点歌总是紧跟触发它的那条消息，覆盖写即可。
    """

    def __init__(self, ttl: float = 180.0) -> None:
        # 不做下限保护：TTL 由内部常量提供，允许 0（等于禁用缓存），
        # 这样也便于测试用极短 TTL 验证过期逻辑。
        self._ttl = max(0.0, float(ttl))
        self._items: Dict[str, tuple[float, str]] = {}

    def remember(self, stream_id: str, text: str) -> None:
        """登记一条入站文本（空串/空会话忽略）。"""
        sid = str(stream_id or "").strip()
        body = str(text or "").strip()
        if sid and body:
            self._items[sid] = (time.time(), body)

    def get(self, stream_id: str) -> str:
        """取该会话最近一条入站文本；过期或不存在返回空串。"""
        sid = str(stream_id or "").strip()
        if not sid:
            return ""
        item = self._items.get(sid)
        if item is None:
            return ""
        stamp, body = item
        if time.time() - stamp > self._ttl:
            self._items.pop(sid, None)
            return ""
        return body

# 小句切分：按中英文标点与换行拆分，逐句独立判断意图
_RE_CLAUSE_SPLIT = re.compile(r"[，。！？；、,.!?;\n]+")

# 纯占位文本（如 [voiceurl消息] / [music消息]）：Host 生成的载荷占位符，
# 不含用户表达，不应参与意图判断
_RE_PLACEHOLDER_ONLY = re.compile(r"^\[[^\[\]]{1,24}\]$")


def _has_file_intent(text: str) -> bool:
    """判断触发消息是否**明确要求**「文件 / 无损 / 好音质」形态。

    逐小句判断：某句命中文件关键词、且该句不含否定/反问词时才算数。
    这样「不要发文件，放语音」「为什么要发文件？」「这首歌太长不要发文件」
    都不会被误判为要文件，而「发一首万能处方的文件」照常命中。
    """
    if not text:
        return False
    for clause in _RE_CLAUSE_SPLIT.split(text):
        clause = clause.strip()
        if not clause or not _RE_FILE_INTENT.search(clause):
            continue
        if _RE_FILE_INTENT_NEG.search(clause):
            continue  # 否定 / 反问语境，跳过
        return True
    return False

# 命令通用的前缀捕获组（任意单个非空白/非单词字符，取值由处理器校验）
_PFX = r"(?P<pfx>[^\w\s])"


def _cq_escape_text(value: str) -> str:
    """按 OneBot 规范转义自定义音乐卡片的展示文本。"""
    return "".join(_CQ_TEXT_ESCAPES.get(char, char) for char in value)


def _build_qq_card_cq(payload: Dict[str, str]) -> str:
    """把 QQ音乐卡片字段拼成 NapCat 可识别的自定义音乐卡片 CQ 码。

    `audio` 为空时省略该参数，生成一张可点击跳转的卡片。

    注意（待确认项）：URL / audio / image 字段**刻意不转义**——它们转义后
    需要 NapCat 正确解码 `&amp;` / `&#44;` 才能还原，真机曾按「转了就打不开」
    处理（见 tests/test_music_request.py::test_build_qq_card_cq_escapes_display_text_only）。
    代价是 URL 里的 `,` / `]` 理论上能破坏 CQ 参数结构，属低危（仅能影响本次
    卡片参数字段，不涉及凭据）。改动前需先在真机确认 NapCat 的解码行为。
    """
    parts = ["[CQ:music,type=custom", "url=" + payload["url"]]
    if payload.get("audio"):
        parts.append("audio=" + payload["audio"])
    parts.append("title=" + _cq_escape_text(payload["title"]))
    parts.append("image=" + payload["image"])
    parts.append("content=" + _cq_escape_text(payload.get("content", "")))
    return ",".join(parts) + "]"


# ===== 配置模型 =====


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="是否启用插件")
    config_version: str = Field(
        default=SUPPORTED_CONFIG_VERSION,
        description="配置版本（与插件版本同步，勿手改）",
        json_schema_extra={"hidden": True, "disabled": True},
    )


class MusicConfig(PluginConfigBase):
    """点歌行为配置。"""

    __ui_label__ = "点歌"
    __ui_icon__ = "music"
    __ui_order__ = 1

    default_platform: Literal["163", "qq"] = Field(
        default="163", description="默认平台：163(网易云音乐) 或 qq(QQ音乐)"
    )
    command_prefix: str = Field(default="/", description="命令前缀符号，如 / 或 #")
    search_limit: int = Field(default=5, ge=1, le=20, description="搜索结果数量上限")
    relevance_floor: float = Field(
        default=0.6, ge=0.0, le=1.0,
        description=(
            "候选相关度地板（相对最佳匹配的比例）。播放失败时只回退到"
            "「与最佳匹配同一档」的候选；1.0 = 只尝试最佳匹配，0 = 不做过滤。"
            "防止最佳匹配因版权不可播时，静默改播一首完全无关的歌"
        ),
    )
    auto_select_first: bool = Field(
        default=False, description="多首结果时跳过选歌环节，直接发送第一首"
    )
    select_timeout_seconds: int = Field(
        default=_DEFAULT_SELECT_TTL, ge=30, description="待选列表有效期（秒）"
    )
    auto_parse_url: bool = Field(default=True, description="自动解析消息中的音乐链接")
    auto_parse_card: bool = Field(default=True, description="自动解析音乐分享卡片")
    play_mode: Literal["card", "voice", "file"] = Field(
        default="card",
        description=(
            "默认发送形态：card(音乐卡片) / voice(语音音频) / file(音频文件)。"
            "file 需要 NapCat HTTP API，且需配置音频缓存目录"
        ),
    )
    tool_default_mode: Literal["voice", "file"] = Field(
        default="voice",
        description=(
            "LLM 调用点歌工具但没指定发送形态时用哪种：voice(语音，默认) 或 file(音频文件)。"
            "命令与链接解析仍按 play_mode"
        ),
    )
    voice_source: Literal["local", "remote"] = Field(
        default="local",
        description="voice 模式音频来源：local(下载到本地缓存) 或 remote(直接用远程URL)",
    )


class NeteaseConfig(PluginConfigBase):
    """网易云音乐登录态（可选，配了才能点 VIP / 高音质）。"""

    __ui_label__ = "网易云音乐"
    __ui_icon__ = "cloud"
    __ui_order__ = 2

    music_u: str = Field(default="", description="MUSIC_U Cookie（登录凭证）")
    csrf_token: str = Field(default="", description="__csrf Cookie（与 MUSIC_U 配对）")


class QQMusicConfig(PluginConfigBase):
    """QQ音乐登录态（搜索必需：uin + qqmusic_key）。"""

    __ui_label__ = "QQ音乐"
    __ui_icon__ = "headphones"
    __ui_order__ = 3

    uin: str = Field(default="", description="uin——QQ音乐登录账号，搜索必需")
    qqmusic_key: str = Field(
        default="", description="qqmusic_key——登录凭证，搜索必需，账号权益决定可播放范围"
    )


class NapCatConfig(PluginConfigBase):
    """NapCat HTTP API（可选，用于解析卡片原始消息、直连发送 QQ音乐卡片）。"""

    __ui_label__ = "NapCat"
    __ui_icon__ = "server"
    __ui_order__ = 4

    http_url: str = Field(
        default="", description="NapCat HTTP API 地址，如 http://127.0.0.1:9999；留空则禁用直连"
    )
    http_token: str = Field(default="", description="NapCat 访问令牌，留空表示不鉴权")


class BilibiliConfig(PluginConfigBase):
    """B站（bilibili）视频音频平台。

    音频来源是视频里的 DASH 音频轨（m4a），**固定以文件形态发送**：
    语音通道会强制转码 SILK 且限 60 秒，对 B站视频音频基本必踩，不提供。
    未配置 SESSDATA 时匿名可用，但音质上限 64k 且更容易触发风控。
    """

    __ui_label__ = "B站"
    __ui_icon__ = "tv"
    __ui_order__ = 7

    enabled: bool = Field(
        default=True,
        description="是否启用 B站平台（搜索视频并提取音频；固定以文件形态发送，需 NapCat HTTP API）",
    )
    sessdata: str = Field(
        default="",
        description="SESSDATA Cookie（登录凭证；未配置时匿名可用，音质上限 64k 且易触发风控）",
    )
    buvid3: str = Field(
        default="",
        description="buvid3 Cookie；留空自动经 SPI 接口获取（一般不用手填）",
    )
    max_duration_seconds: int = Field(
        default=600, ge=30, le=7200,
        description="候选视频时长上限（秒）：搜索结果里超长的视频直接过滤",
    )
    vcpedia_lookup: bool = Field(
        default=True,
        description=(
            "优先查 VCPedia 曲库的原曲 B站标识（需安装 cv_lyric_context 插件）："
            "命中时跳过搜索直接按原曲 aid/BV 取流，避开搜索风控与翻唱误匹配；"
            "未安装或未收录则自动回退搜索"
        ),
    )


class AudioCacheConfig(PluginConfigBase):
    """voice 模式的本地音频缓存（MaiBot 与 NapCat 必须能看到同一份文件）。"""

    __ui_label__ = "音频缓存"
    __ui_icon__ = "hard-drive"
    __ui_order__ = 5

    storage_dir: str = Field(
        default="", description="MaiBot 写入缓存的目录；留空则用插件数据目录下的 audio_cache"
    )
    napcat_dir: str = Field(
        default="", description="同一目录在 NapCat 进程内的可见路径；留空则与上面相同"
    )
    max_size_mb: int = Field(default=1024, gt=0, description="缓存总容量上限（MB）")
    expire_hours: int = Field(default=24, gt=0, description="超过这么久未使用的缓存会被清理")
    cleanup_interval_hours: int = Field(default=24, gt=0, description="过期缓存清理任务间隔（小时）")
    max_file_size_mb: int = Field(default=50, gt=0, description="单个音频文件大小上限（MB）")
    download_timeout_seconds: int = Field(default=30, gt=0, description="下载音频的超时时间（秒）")


class LibraryConfig(PluginConfigBase):
    """本地歌曲库：直接播放磁盘上的音频文件（不经过音乐平台）。"""

    __ui_label__ = "本地歌曲库"
    __ui_icon__ = "library"
    __ui_order__ = 6

    enabled: bool = Field(default=False, description="是否启用本地歌曲库")
    music_dir: str = Field(
        default="",
        description="歌曲库目录（MaiBot 侧，递归扫描音频文件），如 D:/Music；留空则禁用",
    )
    napcat_dir: str = Field(
        default="",
        description="同一目录在 NapCat 进程内的可见路径（Docker 挂载时与上面不同）；留空则与上面相同",
    )
    send_mode: Literal["file", "voice"] = Field(
        default="file",
        description=(
            "本地歌曲默认发送形态：file(音频文件，保留原始音质) 或 "
            "voice(语音消息，受 QQ 转码与 60 秒限制)。均需配置 NapCat HTTP API"
        ),
    )
    tool_prefer_local: bool = Field(
        default=True,
        description=(
            "LLM 点歌工具(search_and_play_music)优先查本地歌曲库："
            "库开着且关键词强匹配（整串或全部关键词命中文件名）时直接发本地文件，"
            "未命中或发送失败再走音乐平台"
        ),
    )
    refresh_minutes: int = Field(
        default=10, ge=0, description="索引自动刷新间隔（分钟）；0 = 只在重启/手动刷新时重扫"
    )
    search_limit: int = Field(
        default=10, ge=1, le=30, description="本地库搜索结果数量上限"
    )


class MusicRequestConfig(PluginConfigBase):
    """点歌插件配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    music: MusicConfig = Field(default_factory=MusicConfig)
    netease: NeteaseConfig = Field(default_factory=NeteaseConfig)
    qq: QQMusicConfig = Field(default_factory=QQMusicConfig)
    napcat: NapCatConfig = Field(default_factory=NapCatConfig)
    cache: AudioCacheConfig = Field(default_factory=AudioCacheConfig)
    library: LibraryConfig = Field(default_factory=LibraryConfig)
    bilibili: BilibiliConfig = Field(default_factory=BilibiliConfig)


# ===== 插件主类 =====


class MusicRequestPlugin(MaiBotPlugin):
    """点歌插件。

    辅助方法一律写在 `@Command` / `@Tool` / `@HookHandler` **之前**：
    装饰器绑定的是紧随其后的函数，中间插方法会导致静默注册错人。
    """

    config_model = MusicRequestConfig

    def get_webui_config_schema(self, **kwargs) -> dict:
        """覆写 SDK 的 WebUI 配置 Schema：做可视化模式的显示层补丁。

        Runner 调这个方法拿配置页 Schema 且异常会被吞掉（变成空 Schema、
        配置页整页空白），所以这里自己兜底：补丁失败就原样返回 SDK 输出。
        """

        schema = super().get_webui_config_schema(**kwargs)
        try:
            return _apply_webui_display_polish(schema)
        except Exception:  # noqa: BLE001 —— 显示补丁失败绝不能让配置页变空白
            logger.exception("修正 WebUI 配置 Schema 失败，回退 SDK 原样输出")
            return schema

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)  # 必须第一行，否则 Runner 整体起不来
        self._api: Optional[MusicSearchClient] = None
        self._cache: Optional[MusicAudioCache] = None
        self._cleanup_task: Optional[asyncio.Task] = None
        # 语音发送期间持有该锁；配置热重载重建缓存时靠它等待在途请求结束
        self._cache_guard: Optional[asyncio.Lock] = None
        self._pending: Dict[str, Tuple[List[SongInfo], str, float]] = {}
        # stream_id -> {"group_id": ...} / {"user_id": ...}，供 NapCat 直连发送使用
        self._qq_targets: Dict[str, Dict[str, str]] = {}
        # 路径映射失败只提醒一次，避免每条语音都刷屏
        self._map_warned = False
        # 本地歌曲库：惰性创建；记录创建时的配置指纹，配置变了就重建
        self._library: Optional[LocalSongLibrary] = None
        self._library_key: Tuple[str, str, int] = ("", "", -1)
        self._lib_map_warned = False
        # 正在上传的本地文件（MaiBot 侧绝对路径）：僵尸工具调用不去重会把
        # 同一个文件并发传 N 遍（真机实锤 2026-09-26：用户收到 3 个重复文件）
        self._local_upload_inflight: set = set()
        # 最近一条入站用户消息（按会话）：工具载荷里没有原话，参数校验要用
        self._inbound_text = _RecentInboundText()
        # VCPedia 联动结果计数（内存态，重启清零）：/点歌联动自检 展示
        self._vcpedia_stats: Dict[str, int] = {k: 0 for k in _VCPEDIA_OUTCOMES}

    # ---------- 基础设施 ----------

    def _run_lock(self, name: str) -> asyncio.Lock:
        """惰性获取 asyncio 锁。

        锁必须在事件循环里创建：`__init__` 阶段还没有运行中的 loop，
        提前创建可能绑到错误的 loop。
        """
        current = getattr(self, name, None)
        if current is None:
            current = asyncio.Lock()
            setattr(self, name, current)
        return current

    def _get_api(self) -> MusicSearchClient:
        """获取（惰性创建）音乐 API 客户端。"""
        if self._api is None:
            netease_cookie: Dict[str, str] = {}
            if self.config.netease.music_u:
                netease_cookie["MUSIC_U"] = self.config.netease.music_u
            if self.config.netease.csrf_token:
                netease_cookie["__csrf"] = self.config.netease.csrf_token

            qq_cookie: Dict[str, str] = {}
            if self.config.qq.uin:
                qq_cookie["uin"] = self.config.qq.uin
            if self.config.qq.qqmusic_key:
                qq_cookie["qqmusic_key"] = self.config.qq.qqmusic_key

            self._api = MusicSearchClient(
                netease_cookie=netease_cookie,
                qq_cookie=qq_cookie,
                napcat_url=self.config.napcat.http_url,
                napcat_token=self.config.napcat.http_token,
                bili_enabled=bool(self.config.bilibili.enabled),
                bili_sessdata=self.config.bilibili.sessdata,
                bili_buvid3=self.config.bilibili.buvid3,
            )
        return self._api

    def _cache_dirs(self) -> Tuple[str, str]:
        """解析缓存的两个目录：MaiBot 侧写入路径与 NapCat 侧读取路径。"""
        storage = (self.config.cache.storage_dir or "").strip()
        if not storage:
            storage = str(self.ctx.paths.data_dir / "audio_cache")
        napcat = (self.config.cache.napcat_dir or "").strip() or storage
        return storage, napcat

    async def _warn_map_once(self, stream_id: str = "", *, silent: bool = True) -> None:
        """缓存路径映射失败时告警一次。

        映射失败说明 NapCat 目录与写入目录前缀对不上，交给 NapCat 的是宿主机
        路径——不说破就会被当成「语音/文件莫名发不出去」。只提示一次避免刷屏。
        """
        if self._map_warned:
            return
        self._map_warned = True
        storage, napcat = self._cache_dirs()
        self.ctx.logger.warning(
            "缓存路径映射失败，NapCat 可能读不到文件: 写入目录=%s NapCat目录=%s "
            "（用 /点歌自检 核对两目录是否同一份文件）",
            storage,
            napcat,
        )
        if stream_id and not silent:
            await self.ctx.send.text(
                "提示：缓存目录到 NapCat 的路径映射失败，音频可能发不出去。"
                "请执行 /点歌自检 按提示核对两个目录。",
                stream_id,
            )

    def _needs_local_cache(self) -> bool:
        """是否需要本地音频缓存。

        - `file` 形态：OneBot 的 upload_group_file / upload_private_file 吃的是
          **本地路径**而不是 URL，必须先把文件落盘
        - `voice` + `voice_source=local`：把 MP3 落盘交给 NapCat 发语音
        - LLM 默认要发文件时（tool_default_mode=file），缓存也得先就绪
        - B站平台启用：B站固定走文件形态，缓存就是它的发送前提
        """
        music = self.config.music
        if music.play_mode == "file" or music.tool_default_mode == "file":
            return True
        if self.config.bilibili.enabled:
            return True
        return music.play_mode == "voice" and music.voice_source == "local"

    async def _start_cache(self) -> None:
        """按当前配置启动本地音频缓存（用不到就跳过）。"""
        if not self._needs_local_cache():
            return
        storage, napcat = self._cache_dirs()
        cache = MusicAudioCache(
            storage,
            napcat,
            max_size_bytes=self.config.cache.max_size_mb * 1024 * 1024,
            expire_seconds=self.config.cache.expire_hours * 3600,
            max_file_size_bytes=self.config.cache.max_file_size_mb * 1024 * 1024,
            download_timeout_seconds=self.config.cache.download_timeout_seconds,
        )
        try:
            await cache.initialize()
        except BaseException:
            # 初始化失败也要把连接池收干净，否则反复重载会积累句柄
            await cache.close()
            raise
        self._cache = cache
        interval = self.config.cache.cleanup_interval_hours * 3600
        self._cleanup_task = asyncio.create_task(
            self._cleanup_loop(interval), name="music-request-cache-cleanup"
        )

    async def _stop_cache(self) -> None:
        """停止清理任务并关闭缓存（等待在途语音发送结束）。"""
        guard = self._run_lock("_cache_guard")
        async with guard:
            if self._cleanup_task is not None:
                self._cleanup_task.cancel()
                try:
                    await self._cleanup_task
                except asyncio.CancelledError:
                    pass
                self._cleanup_task = None
            if self._cache is not None:
                await self._cache.close()
                self._cache = None

    async def _cleanup_loop(self, interval_seconds: int) -> None:
        """周期性清理过期缓存。"""
        while True:
            await asyncio.sleep(max(interval_seconds, 60))
            cache = self._cache
            if cache is None:
                continue
            try:
                await cache.cleanup()
            except Exception:
                self.ctx.logger.exception("清理音乐缓存失败")

    # ---------- 本地歌曲库 ----------

    def _get_library(self) -> Optional[LocalSongLibrary]:
        """获取（惰性创建）本地歌曲库；未启用或未配置目录时返回 None。"""
        cfg = self.config.library
        if not cfg.enabled or not (cfg.music_dir or "").strip():
            return None
        key = (
            cfg.music_dir.strip(),
            cfg.napcat_dir.strip(),
            int(cfg.refresh_minutes),
        )
        if self._library is None or self._library_key != key:
            self._library = LocalSongLibrary(
                cfg.music_dir,
                cfg.napcat_dir,
                refresh_minutes=int(cfg.refresh_minutes),
            )
            self._library_key = key
        return self._library

    @staticmethod
    def _local_strong_match(keyword: str, track_name: str) -> bool:
        """本地库命中是否「强匹配」：整串命中，或全部关键词都命中文件名。

        门槛刻意比平台搜索高：本地文件名是唯一的判定依据，弱命中（只沾一个
        关键词）时宁可去平台搜，也不要重蹈「放错歌」的覆辙。
        """
        text = (keyword or "").strip().lower()
        if not text:
            return False
        name = (track_name or "").strip().lower()
        if not name:
            return False
        if text in name:
            return True
        tokens = keyword_tokens(text)
        return bool(tokens) and all(token in name for token in tokens)

    async def _warn_lib_map_once(self, stream_id: str = "", *, silent: bool = True) -> None:
        """本地库路径映射失败时告警一次（与音频缓存的映射告警相互独立）。"""
        if self._lib_map_warned:
            return
        self._lib_map_warned = True
        library = self._library
        self.ctx.logger.warning(
            "本地歌曲库路径映射失败，NapCat 可能读不到文件: 歌曲目录=%s NapCat目录=%s "
            "（用 /本地库 核对两目录是否同一份文件）",
            library.root if library else "?",
            self.config.library.napcat_dir or "（同歌曲目录）",
        )
        if stream_id and not silent:
            await self.ctx.send.text(
                "提示：歌曲目录到 NapCat 的路径映射失败，本地歌曲可能发不出去。"
                "请核对 library.music_dir 与 library.napcat_dir 是否指向同一份文件。",
                stream_id,
            )

    async def _send_local(
        self, song: SongInfo, stream_id: str, *, silent: bool = False,
        mode: str = "", outcome: Dict[str, str] | None = None,
        upload_timeout_seconds: float | None = None,
    ) -> bool:
        """发送本地歌曲库里的歌（文件上传或语音，均走 NapCat 直连）。

        本地文件没有 URL，也不经过音频缓存——文件本来就在盘上，只需要把
        MaiBot 侧路径映射成 NapCat 侧路径。`card` 形态对本地文件无意义
        （没有平台歌曲 ID 可构卡），传了就回落库配置的 send_mode。

        `upload_timeout_seconds`：本次上传超时覆盖。LLM 工具路径必须传
        「Host invoke_tool 预算（60s）以内」的值——内层超时超过外层，
        工具结果永远送不回模型，还会留下僵尸调用继续跑（真机实锤 2026-09-26）。
        """
        library = self._get_library()
        if library is None:
            if outcome is not None:
                outcome["kind"] = "unavailable"
                outcome["reason"] = "本地歌曲库未启用"
            if not silent:
                await self.ctx.send.text("本地歌曲库未启用，请在插件配置里开启", stream_id)
            return False

        path = Path(song.song_id)
        if not path.is_file():
            self.ctx.logger.warning("本地歌曲文件不存在: %s", path)
            if outcome is not None:
                outcome["kind"] = "unavailable"
                outcome["reason"] = "文件不存在，可能已被移动或删除"
            if not silent:
                await self.ctx.send.text(
                    f"「{song.display()}」的文件不存在，可能已被移动或删除", stream_id
                )
            return False

        resolved = (mode or "").strip().lower()
        if resolved not in ("voice", "file"):
            resolved = str(self.config.library.send_mode)

        target = await self._resolve_qq_target(stream_id)
        if target is None:
            reason = "未配置 NapCat HTTP API 或拿不到群号/QQ号"
            self.ctx.logger.warning("本地歌曲发送不可用: %s", reason)
            if outcome is not None:
                outcome["kind"] = "unavailable"
                outcome["reason"] = reason
            if not silent:
                await self.ctx.send.text(f"本地歌曲发送失败（{reason}）", stream_id)
            return False

        napcat_path, mapped = library.napcat_path_checked(path)
        if not mapped:
            await self._warn_lib_map_once(stream_id, silent=silent)

        display = song.display().strip() or path.stem
        api = self._get_api()
        if resolved == "file":
            # 同文件在途去重：Host 60s 超时后的僵尸调用还在跑上传时，
            # 新请求直接放弃本地转平台，否则 NapCat 恢复后用户会收到 N 个重复文件
            path_key = str(path)
            if path_key in self._local_upload_inflight:
                self.ctx.logger.info("本地文件已在途上传，跳过本次重复请求: %s", display)
                if outcome is not None:
                    outcome["kind"] = "unavailable"
                    outcome["reason"] = "同一文件正在上传中"
                if not silent:
                    await self.ctx.send.text(
                        f"「{display}」正在发送中，请稍等，不要重复点", stream_id
                    )
                return False
            self._local_upload_inflight.add(path_key)
            try:
                file_name = f"{display}{path.suffix}"
                ok, _data = await napcat_upload_guarded(
                    api, napcat_path, logger=self.ctx.logger,
                    name=file_name, timeout_seconds=upload_timeout_seconds, **target,
                )
            finally:
                self._local_upload_inflight.discard(path_key)
            if not ok and upload_is_unconfirmed(api, _data):
                mark_delivery_unconfirmed(outcome)
                return False
            if ok:
                self.ctx.logger.info("本地歌曲已作为文件发送: %s（%s）", file_name, napcat_path)
                if outcome is not None:
                    outcome["kind"] = "file"
                    outcome["file_name"] = file_name
                if not silent:
                    await self.ctx.send.text(f"已发送文件：{file_name}", stream_id)
                return True
            if outcome is not None:
                outcome["kind"] = "unavailable"
                outcome["reason"] = "NapCat 上传失败"
            if not silent:
                await self.ctx.send.text(f"「{display}」上传失败，请检查 NapCat 日志", stream_id)
            return False

        # voice：NapCat record 段吃 file:// URI，把本地文件转成语音发出
        try:
            ok, _data = await api.napcat_send_voice(napcat_path, **target)
        except Exception:
            self.ctx.logger.exception("NapCat 发送本地语音异常: %s", napcat_path)
            ok = False
        if ok:
            self.ctx.logger.info("本地歌曲已作为语音发送: %s（%s）", display, napcat_path)
            if outcome is not None:
                outcome["kind"] = "voice"
            return True
        if outcome is not None:
            outcome["kind"] = "unavailable"
            outcome["reason"] = "NapCat 发送语音失败"
        if not silent:
            await self.ctx.send.text(f"「{display}」语音发送失败，请检查 NapCat 日志", stream_id)
        return False

    # ---------- 小工具 ----------

    @staticmethod
    def _extract_stream_id(kwargs: Dict[str, Any]) -> str:
        """从命令/工具载荷里取 stream_id（字段名随版本浮动，多路兜底）。"""
        for key in ("stream_id", "chat_id", "session_id", "stream"):
            value = kwargs.get(key)
            if value:
                return str(value)
        message = kwargs.get("message")
        if isinstance(message, dict):
            for key in ("session_id", "stream_id"):
                if message.get(key):
                    return str(message[key])
        return ""

    @staticmethod
    def _extract_text(kwargs: Dict[str, Any]) -> str:
        """取消息纯文本（raw_message 可能是字符串或段列表）。"""
        for key in ("processed_plain_text", "text", "raw_message"):
            value = kwargs.get(key)
            if isinstance(value, str) and value.strip():
                return value
        message = kwargs.get("message")
        if isinstance(message, dict):
            for key in ("processed_plain_text", "raw_message"):
                value = message.get(key)
                if isinstance(value, str) and value.strip():
                    return value
                if isinstance(value, list):
                    joined = " ".join(
                        str(seg.get("data", ""))
                        for seg in value
                        if isinstance(seg, dict) and seg.get("type") == "text"
                    ).strip()
                    if joined:
                        return joined
        return ""

    def _prefix_ok(self, prefix: str) -> bool:
        """命令前缀是否与配置一致（全角会归一化后比较）。"""
        if not prefix:
            return False
        normalized = _PREFIX_NORMALIZE.get(prefix, prefix)
        configured = _PREFIX_NORMALIZE.get(
            str(self.config.music.command_prefix), str(self.config.music.command_prefix)
        )
        return normalized == configured

    def _resolve_platform(self, platform: str = "") -> str:
        """把各种平台写法归一成 `163` / `qq` / `bili`。

        别名只认 `_PLATFORM_ALIASES` 一处出处：这里查表，查不到才落默认平台。
        （此前本方法内联复制了一份同样的别名表，往字典里补新写法时不会生效。）
        """
        value = (platform or "").strip().lower()
        mapped = _PLATFORM_ALIASES.get(value)
        if mapped:
            return mapped
        default = str(self.config.music.default_platform).strip().lower()
        return default if default in (PLATFORM_NETEASE, PLATFORM_QQ) else PLATFORM_NETEASE

    @staticmethod
    def _try_explicit_platform(platform: str) -> str:
        """入参是**合法平台写法**时返回平台标识，否则返回空串（= 用户没指定）。

        用途：区分「用户明确说用B站」与「用户没说」。`_resolve_platform` 会把
        无法识别的值兜底成默认平台，不能拿来做这个判断。
        """
        return _PLATFORM_ALIASES.get(str(platform or "").strip().lower(), "")

    @staticmethod
    def _platform_name(platform: str) -> str:
        """平台标识转展示名。"""
        if platform == PLATFORM_QQ:
            return "QQ音乐"
        if platform == PLATFORM_BILI:
            return "B站"
        return "网易云音乐"

    def _bili_sessdata_state(self) -> str:
        """B站 SESSDATA 的展示态：区分「没配」「配了但已失效」「有效」。

        只报「已配置」会掩盖最常见的事故：cookie 过期后 B站仍返回 HTTP 200
        （code=-101），插件一路按匿名额度跑、412 频发，而状态命令一片安好。
        """
        if not self.config.bilibili.sessdata:
            return "未配置（匿名，音质≤64k）"
        api = self._get_api()
        state = getattr(api, "bili_login_state", None)
        if state is False:
            return "已配置但已失效（请更新 cookie）"
        if state is True:
            return "已配置且有效"
        return "已配置（有效未验证）"

    @staticmethod
    def _same_dir_hint(storage: str, napcat: str) -> bool:
        """两个目录字符串是否字面相同（仅用于状态提示，不是权威判据）。

        权威判据是 `/点歌自检` 的内容摘要比对——两目录可以字面不同却指向同一份
        文件（Docker 挂载），也可以字面相同却因容器隔离而各有一份拷贝。
        """
        normalize = lambda value: str(value).replace("\\", "/").rstrip("/")
        return normalize(storage) == normalize(napcat)

    def _rank_results(self, query: str, results: List[SongInfo]) -> List[SongInfo]:
        """按相关度排序并剔除明显不相关的候选。

        排序只影响「先试哪首」，过滤才是关键：最佳匹配若因版权拿不到音频，
        旧实现会继续往下试，最终把一首完全无关的歌播出去（真机实锤）。
        这里用相对地板把不同档的候选剔掉，宁可报「没找到可播放的」也不要放错。

        注意：不因「只有一条候选」而跳过——单结果旁路是相关度过滤的漏洞
        （地板只在多候选时生效，平台只返回 1 条干扰项时会被无条件播出）。
        单结果过一遍排序/地板不亏（`rank_songs` 对单条恒保留）。

        Args:
            query: 用户查询串（通常是「歌名」或「歌名 歌手」）。
            results: 平台返回的候选列表。

        Returns:
            过滤后的候选，按相关度降序。
        """
        ranked = rank_songs(
            query, results, floor_ratio=float(self.config.music.relevance_floor)
        )
        kept = [song for song, _score in ranked]
        if len(kept) < len(results):
            dropped = [song.display() for song in results if song not in kept]
            self.ctx.logger.info(
                "按相关度过滤掉 %d 个候选（query=%r 保留 %d/%d）: %s",
                len(dropped), query, len(kept), len(results), "; ".join(dropped[:3]),
            )
        return kept

    async def _vcpedia_pinned_song(
        self, keyword: str, trigger_text: str = ""
    ) -> Optional[SongInfo]:
        """向 cv_lyric_context 查原曲 B站标识，命中则直接构造候选。

        为什么值得短路搜索：B站搜索会返回翻唱 / 现场 / 串烧 / 搬运一堆同名
        片源，相关度排序只能剔除明显无关的，**无法保证播的是原曲**；而 VCPedia
        词条信息框里的 `bb_id` 由编辑者维护，指的就是原曲投稿。

        只在**整串关键词**命中曲库时才生效：用户说「普通DISCO 三无」时库里
        没有这个组合，自然回退搜索——不会把想听翻唱的人钉在原曲上。

        Args:
            keyword: 点歌查询串。
            trigger_text: 用户本条消息的**原话**。用来区分「查询串里的歌手是
                用户自己说的」还是「模型/上游注入补的」——后者不该否决原曲。
                为空时无法判断，按保守策略处理（回退搜索）。

        任何异常（插件未安装 / 未启用 / API 不兼容 / 超时）都静默返回 None，
        绝不阻塞点歌主链路。

        Returns:
            命中原曲时返回单元素候选（`song_id` 为 BV 号或 `av<N>`），
            否则 None。
        """
        song, outcome = await self._vcpedia_lookup(keyword, trigger_text)
        if outcome is not None:
            self._vcpedia_stats[outcome] = self._vcpedia_stats.get(outcome, 0) + 1
        return song

    async def _vcpedia_lookup(
        self, keyword: str, trigger_text: str = ""
    ) -> Tuple[Optional[SongInfo], Optional[str]]:
        """`_vcpedia_pinned_song` 的决策内核：返回 (候选, 结果分类)。

        分类为 None 表示「没发起查询」（开关关闭 / 空关键词），不计数；
        其余取值见 `_VCPEDIA_OUTCOMES`。拆成两层是为了让自检命令能复用
        同一条真实链路做探测，又不污染计数。
        """
        if not self.config.bilibili.vcpedia_lookup:
            return None, None
        query = (keyword or "").strip()
        if not query:
            return None, None
        try:
            # 契约 cv_music_v1 的 timeout_ms=3000：提供方 @API 已声明同值，
            # 但老 Host 可能不认 metadata.timeout_ms（默认 60s RPC 预算），
            # 消费方再兜一层 wait_for——超时走静默回退，绝不拖死点歌。
            result = await asyncio.wait_for(
                self.ctx.api.call(
                    f"{VCPEDIA_PLUGIN_ID}.get_song_bilibili", name=query
                ),
                timeout=3.0,
            )
        except Exception as exc:  # noqa: BLE001 - 缺插件/超时都不该打断点歌
            outcome = _classify_vcpedia_exception(exc)
            if outcome == "no_api_proxy":
                # 老版本 Host 没有 ctx.api 能力代理（SDK 2.1.0 才引入 @API/代理）
                self.ctx.logger.debug("当前 Host 不支持跨插件 API 调用，跳过 VCPedia 查询")
            else:
                self.ctx.logger.info(
                    "VCPedia 曲库查询不可用，回退搜索（%s，分类=%s）: %r",
                    query, outcome, exc,
                )
            return None, outcome
        if not isinstance(result, dict) or "found" not in result:
            # 契约必备键 found 缺失 = 形状漂移（含 Host 对未知能力返回的
            # 占位结构 {"status": "ok", ...}），不能误当成「库里没这首歌」
            self.ctx.logger.info(
                "VCPedia 返回形状不符合契约（缺 found 键），回退搜索（%s）: %r", query, result
            )
            return None, "schema_mismatch"
        # 契约版本协商（cv_music v1）：schema_version 缺失按 v1 宽容处理
        # （兼容未升级的提供方）；显式给了非 1 的值 = 不兼容的未来契约，
        # 不能按 v1 语义误读（G4），回退搜索并归类 schema_mismatch。
        schema_version = result.get("schema_version", 1)
        if schema_version != 1:
            self.ctx.logger.info(
                "VCPedia 契约版本不兼容（schema_version=%r，本插件只认 v1），回退搜索（%s）",
                schema_version, query,
            )
            return None, "schema_mismatch"
        if not result.get("found"):
            return None, "not_found_or_no_bvid"
        match = str(result.get("match") or "")
        if match == "prefix":
            # 查询串里带了歌名之外的 token（通常是歌手）。分三种情况：
            #
            #   1. 该 token 是**原曲歌手**（「世末积雨云 洛天依」）→ 用户要的就是原曲，采纳；
            #   2. 该 token **不在用户原话里** → 是模型/上游注入补的噪声，不该否决原曲，采纳；
            #      真机 2026-10-22 21:48：用户只说「放一首世末歌者」，query 却是
            #      「世末歌者 洛天依」（洛天依既非原曲歌手乐正绫、用户也没提），
            #      一刀切否决后三个平台全搜不到；
            #   3. 其余（用户自己说了个非原曲歌手）→ 点名翻唱，回退搜索。
            extra = _prefix_extra_text(query, str(result.get("name") or ""))
            singers = result.get("singers") or []
            adopt = False
            reason = ""
            if extra and _mentions_any_name(extra, singers):
                adopt, reason = True, "额外 token 是原曲歌手"
            elif extra and trigger_text and not _appears_in_text(extra, trigger_text):
                adopt, reason = True, "额外 token 不在用户原话里（模型自行补充的噪声）"
            elif not extra:
                adopt, reason = True, "无额外 token"
            if adopt:
                self.ctx.logger.info(
                    "VCPedia 前缀命中「%s」→ 采纳原曲（%s）", query, reason
                )
            else:
                self.ctx.logger.info(
                    "VCPedia 仅按前缀命中「%s」（额外 token=%r 是用户点名的非原曲歌手），"
                    "改走平台搜索",
                    query, extra,
                )
                return None, "not_found_or_no_bvid"
        bvid = str(result.get("bvid") or "").strip()
        aid = result.get("aid")
        if bvid:
            song_id = bvid
        elif aid:
            # av 号原样带前缀，get_video_cid 会归一化成 aid 参数
            song_id = f"av{aid}"
        else:
            self.ctx.logger.info(
                "VCPedia 命中「%s」但尚未采集 B站标识，回退搜索", query
            )
            return None, "not_found_or_no_bvid"
        display = str(result.get("name") or query).strip() or query

        # 时长闸：曲库的 duration 字段实测 100% 为空，只能现场查 pagelist
        # （顺带把 cid 缓存住，后续取流不再重复请求，不额外花时间）。
        # 超过 `_VCPEDIA_MAX_DIRECT_SECONDS` 就不直连——那首注定传不完，
        # 直连只会让用户白等 50 秒再失败，不如立刻回退平台搜索。
        duration = await self._probe_bili_duration(song_id)
        if duration is not None and duration > _VCPEDIA_MAX_DIRECT_SECONDS:
            self.ctx.logger.info(
                "VCPedia 命中原曲但时长 %ds 超过直连上限 %ds，改走平台搜索: %s",
                duration, _VCPEDIA_MAX_DIRECT_SECONDS, display,
            )
            # 查询本身是命中的，只是时长闸拦下直连——计数仍算 hit
            return None, "hit"

        self.ctx.logger.info(
            "VCPedia 命中原曲，跳过 B站搜索: %s -> %s", display, song_id
        )
        return SongInfo(song_id=song_id, name=display, platform=PLATFORM_BILI), "hit"

    async def _probe_bili_duration(self, video_id: str) -> Optional[int]:
        """查 B站视频总时长（秒）；B站未启用或查不到返回 None。

        失败一律当成「不知道时长」放行——宁可多试一次直连，也不要因为
        探测接口抽风就把本来能播的歌挡掉。
        """
        try:
            api = self._get_api()
        except Exception as exc:  # noqa: BLE001 - 探测失败不影响主链路
            self.ctx.logger.debug("构造 API 客户端失败，跳过时长探测: %r", exc)
            return None
        try:
            return await api.bili_duration(video_id)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.debug("查 B站时长失败（%s）: %r", video_id, exc)
            return None

    async def _search_ranked(self, keyword: str, platform: str) -> List[SongInfo]:
        """搜索 → 歌手校验 → 相关度排序；点名歌手却无人命中时按歌名重搜一次。

        真机实锤（2026-10-20）：query="但我讨厌摇滚乐 洛天依" 整串丢给
        网易云搜索，被「洛天依」token 带偏返回 5 条无关候选，洛天依版
        根本不在里面；排序给《我最讨厌摇滚乐 - 显然乐队》0.6 的字符覆盖
        分让它成为幸存者并被播出。修法三段：

        1. 歌手硬过滤：候选里有 artists 命中查询 token 的（证明平台能
           返回该歌手的版本），不命中的全部剔除（artists 为空豁免）；
        2. 歌名重搜：query 多 token 且首轮候选不可信（没有候选命中歌手
           token，或最佳标题分低于可信线——后者覆盖「同专辑同歌手错歌」
           形态：《为六弦琴而作 - 停電前夜, 洛天依》歌手命中但根本不是
           那首歌）时，用歌名 token 重搜一次，合并去重后重新判定；
        3. 可信线守卫：首轮被判不可信的多 token query，最终候选的最佳
           标题分仍低于可信线（`TITLE_CREDIBILITY_LINE`，字符覆盖凑分
           的干扰项形态）就返回空列表报失败——宁报失败不放错歌。

        Args:
            keyword: 用户查询串（通常是「歌名 歌手」）。
            platform: 已解析的平台标识。

        Returns:
            排序过滤后的候选；不可信时为空列表。
        """
        # B站优先查 VCPedia 曲库的权威原曲标识：命中就跳过搜索，
        # 既避开搜索风控，也彻底消除「播成翻唱/现场版」的可能。
        if platform == PLATFORM_BILI:
            pinned = await self._vcpedia_pinned_song(keyword)
            if pinned is not None:
                return [pinned]
        results = await self._search(keyword, platform)
        matched, neutral, unmatched = split_by_artist_match(keyword, results)
        if matched and unmatched:
            self.ctx.logger.info(
                "歌手校验剔除 %d 个候选（query=%r 保留 %d/%d）: %s",
                len(unmatched), keyword, len(matched) + len(neutral), len(results),
                "; ".join(song.display() for song in unmatched[:3]),
            )
            pool = matched + neutral
        else:
            # 全命中（无从剔）或全不命中（歌手意图未证实，交给重搜判定）
            pool = list(results)

        title_token = title_retry_token(keyword)
        best_first = max((score_song(keyword, song) for song in results), default=0.0)
        # 首轮候选不可信的两种形态 → 按歌名重搜一次：
        # a) 没有任何候选命中歌手 token（歌手意图未证实 / 搜索被带偏）；
        # b) 最佳标题分低于可信线——同专辑同歌手的错歌（歌手命中但
        #    标题只有字符覆盖凑分）也走这里。
        need_retry = bool(title_token) and (
            not matched or best_first < TITLE_CREDIBILITY_LINE
        )
        if need_retry:
            try:
                retry_results = await self._search(title_token, platform)
            except Exception:
                # 重搜是兜底不是主路：失败就沿用首轮候选，别把整条链路拖死
                self.ctx.logger.warning(
                    "按歌名重搜失败(%s): %r", platform, title_token, exc_info=True
                )
            else:
                merged = self._merge_song_results(results, retry_results)
                matched2, neutral2, unmatched2 = split_by_artist_match(keyword, merged)
                if matched2:
                    self.ctx.logger.info(
                        "按歌名 %r 重搜后命中歌手 %d/%d，剔除: %s",
                        title_token, len(matched2), len(merged),
                        "; ".join(song.display() for song in unmatched2[:3]),
                    )
                    pool = matched2 + neutral2
                else:
                    pool = merged

        # 可信线守卫（仅多 token query）：首轮已被判不可信时，最终候选
        # 若仍凑不出「配得上是那首歌」的标题分，宁报失败也不播干扰项。
        if title_token and best_first < TITLE_CREDIBILITY_LINE:
            best_final = max((score_song(keyword, song) for song in pool), default=0.0)
            if best_final < TITLE_CREDIBILITY_LINE:
                self.ctx.logger.info(
                    "候选不可信（query=%r 平台=%s 首轮最佳 %.2f 终选最佳 %.2f "
                    "< 可信线 %.2f），宁报失败不放错歌",
                    keyword, platform, best_first, best_final, TITLE_CREDIBILITY_LINE,
                )
                return []
        return self._rank_results(keyword, pool)

    @staticmethod
    def _merge_song_results(
        primary: List[SongInfo], retry: List[SongInfo]
    ) -> List[SongInfo]:
        """合并两轮搜索结果并去重（平台 + song_id + 歌名三元组）。"""
        seen: set = set()
        merged: List[SongInfo] = []
        for song in [*primary, *retry]:
            key = (song.platform, song.song_id, song.name)
            if key in seen:
                continue
            seen.add(key)
            merged.append(song)
        return merged

    def _format_results(self, results: List[SongInfo], title: str = "搜索结果") -> str:
        """把搜索结果格式化成供用户选歌的列表。"""
        prefix = self.config.music.command_prefix
        lines = [f"🎵 {title}："]
        for index, song in enumerate(results, 1):
            artist = f" - {song.artists}" if song.artists else ""
            album = f" 《{song.album}》" if song.album else ""
            lines.append(f"  {index}. {song.name}{artist}{album}")
        lines.append(f"回复 {prefix}选歌 <序号> 选择，如 {prefix}选歌 1")
        return "\n".join(lines)

    # ---------- 待选状态 ----------

    def _remember_pending(self, stream_id: str, results: List[SongInfo], platform: str) -> None:
        """记录待选列表并顺手清掉过期项。"""
        ttl = int(self.config.music.select_timeout_seconds or _DEFAULT_SELECT_TTL)
        now = time.monotonic()
        for key in [k for k, (_r, _p, ts) in self._pending.items() if now - ts > ttl]:
            self._pending.pop(key, None)
        self._pending[stream_id] = (results, platform, now)

    def _pop_pending(self, stream_id: str) -> Optional[Tuple[List[SongInfo], str, float]]:
        """取出待选列表（过期即视为不存在）。"""
        item = self._pending.get(stream_id)
        if item is None:
            return None
        ttl = int(self.config.music.select_timeout_seconds or _DEFAULT_SELECT_TTL)
        if time.monotonic() - item[2] > ttl:
            self._pending.pop(stream_id, None)
            return None
        return self._pending.pop(stream_id)

    # ---------- QQ 直连目标 ----------

    def _remember_qq_target(self, stream_id: str, message: Any) -> None:
        """从消息载荷里记下 QQ 直连目标（群号或 QQ 号）。"""
        if not stream_id or not isinstance(message, dict):
            return
        if str(message.get("platform") or "qq") != "qq":
            return
        message_info = message.get("message_info")
        if not isinstance(message_info, dict):
            return
        group_info = message_info.get("group_info")
        user_info = message_info.get("user_info")
        group_id = str(group_info.get("group_id") or "") if isinstance(group_info, dict) else ""
        user_id = str(user_info.get("user_id") or "") if isinstance(user_info, dict) else ""
        if group_id:
            self._qq_targets[stream_id] = {"group_id": group_id}
        elif user_id:
            self._qq_targets[stream_id] = {"user_id": user_id}

    async def _resolve_qq_target(self, stream_id: str) -> Optional[Dict[str, str]]:
        """解析当前会话的 QQ 直连目标。

        优先用消息链路记下的缓存；Tool 等拿不到 message 的场景再按
        stream_id 反查聊天流（需要 `chat.get_all_streams` 能力）。
        """
        if not stream_id:
            return None
        cached = self._qq_targets.get(stream_id)
        if cached:
            return cached
        try:
            streams = await self.ctx.chat.get_all_streams(platform="qq")
        except Exception:
            self.ctx.logger.debug("反查 QQ 聊天流失败，跳过直连通道", exc_info=True)
            return None
        if not isinstance(streams, list):
            return None
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            if str(stream.get("stream_id") or stream.get("session_id") or "") != stream_id:
                continue
            group_id = str(stream.get("group_id") or "")
            user_id = str(stream.get("user_id") or "")
            if group_id:
                target = {"group_id": group_id}
            elif user_id:
                target = {"user_id": user_id}
            else:
                continue
            self._qq_targets[stream_id] = target
            return target
        return None

    # ---------- 发送 ----------

    async def _send_card(self, song: SongInfo, stream_id: str, *, silent: bool = False) -> bool:
        """按音乐卡片形态发送歌曲，失败时回退纯文本。"""
        try:
            if song.platform == PLATFORM_QQ:
                return await self._send_qq_card(song, stream_id, silent=silent)
            sent = await self.ctx.send.custom(
                "music", {"type": PLATFORM_NETEASE, "id": song.song_id}, stream_id
            )
        except Exception:
            self.ctx.logger.exception("发送音乐卡片异常: %s %s", song.platform, song.song_id)
            if not silent:
                await self.ctx.send.text(song.display(), stream_id)
            return False

        if sent:
            return True
        self.ctx.logger.warning("音乐卡片发送失败: %s %s", song.platform, song.song_id)
        if not silent:
            await self.ctx.send.text(song.display(), stream_id)
        return False

    async def _send_qq_card(self, song: SongInfo, stream_id: str, *, silent: bool = False) -> bool:
        """发送 QQ音乐卡片：优先 NapCat 直连，其次走适配器 music 段。"""
        api = self._get_api()
        try:
            payload = await api.qq_music_card(song)
        except MusicAPIResponseError as exc:
            self.ctx.logger.warning("解析 QQ音乐卡片失败: %s %s: %s", song.platform, song.song_id, exc)
            payload = None
        except Exception:
            self.ctx.logger.exception("解析 QQ音乐卡片异常: %s %s", song.platform, song.song_id)
            payload = None

        if payload is None:
            if not silent:
                await self.ctx.send.text(f"「{song.display()}」的 QQ音乐卡片生成失败", stream_id)
            return False

        jump_only = not payload.get("audio")
        target = await self._resolve_qq_target(stream_id)
        if target is not None:
            try:
                ok, _ = await api.napcat_send_message(_build_qq_card_cq(payload), **target)
            except Exception:
                self.ctx.logger.exception("NapCat 直连发送异常: %s", song.song_id)
                ok = False
            if ok:
                self.ctx.logger.info("QQ音乐卡片已通过 NapCat 直连发送: %s", song.song_id)
                if jump_only and not silent:
                    await self.ctx.send.text(
                        "该歌曲受版权/登录限制无法直接播放，已发送可点击跳转的卡片", stream_id
                    )
                return True
            self.ctx.logger.warning("NapCat 直连失败，回退适配器 music 段: %s", song.song_id)

        data = {key: value for key, value in payload.items() if value}
        try:
            sent = await self.ctx.send.custom("music", data, stream_id)
        except Exception:
            self.ctx.logger.exception("发送 QQ音乐卡片异常: %s", song.song_id)
            sent = False
        if not sent:
            self.ctx.logger.warning("QQ音乐卡片发送失败: %s", song.song_id)
            if not silent:
                await self.ctx.send.text(f"「{song.display()}」的 QQ音乐卡片发送失败", stream_id)
            return False

        if jump_only and not silent:
            await self.ctx.send.text(
                "该歌曲受版权/登录限制无法直接播放，已发送可点击跳转的卡片", stream_id
            )
        return True

    async def _send_voice(self, song: SongInfo, stream_id: str, *, silent: bool = False) -> bool:
        """获取音频并以语音消息发送。"""
        api = self._get_api()
        local = self.config.music.voice_source == "local"
        guard = self._run_lock("_cache_guard")

        async with guard:
            # 在锁内重新读缓存：配置热重载可能已经把旧缓存关掉了
            cache = self._cache
            if local and cache is None:
                self.ctx.logger.warning("voice_source=local 但音频缓存未就绪，本次改用远程 URL")

            media_id = song.media_id
            if song.platform == PLATFORM_QQ and not media_id:
                try:
                    detail = await api.get_qq_song_detail(song.song_id)
                except MusicAPIResponseError:
                    detail = None
                if detail is not None:
                    media_id = detail.media_id

            try:
                audio_url = await api.get_song_url(
                    song.song_id, song.platform, media_id, mp3_only=local and cache is not None
                )
            except MusicAPIResponseError as exc:
                self.ctx.logger.warning("获取音频直链失败: %s %s: %s", song.platform, song.song_id, exc)
                audio_url = None

            if not audio_url:
                if not silent:
                    await self.ctx.send.text(
                        f"找到「{song.display()}」但音乐平台未返回可用音频", stream_id
                    )
                return False

            reference = audio_url
            cache_path = None
            if local and cache is not None:
                try:
                    cache_path = await cache.get_or_download(song.platform, song.song_id, audio_url)
                    cache.retain(cache_path)
                    reference, mapped = cache.napcat_path_checked(cache_path)
                    if not mapped:
                        await self._warn_map_once(stream_id, silent=silent)
                except AudioCacheError as exc:
                    self.ctx.logger.warning("缓存音频失败，回退远程 URL: %s", exc)
                    cache_path = None
                    reference = audio_url

            try:
                sent = await self.ctx.send.custom("voiceurl", {"url": reference}, stream_id)
            except Exception:
                self.ctx.logger.exception("发送语音异常: %s %s", song.platform, song.song_id)
                sent = False
            finally:
                if cache_path is not None and cache is not None:
                    cache.release(cache_path)

        if sent:
            return True
        self.ctx.logger.warning("发送语音失败: %s %s", song.platform, song.song_id)
        if not silent:
            await self.ctx.send.text(song.display(), stream_id)
        return False

    def _resolve_send_as(self, requested: str) -> str:
        """把发送形态归一成 `card` / `voice` / `file`。

        工具参数留空或给不出有效值时回落配置里的 `tool_default_mode`（默认语音）。
        注意：`card` 虽未在工具参数说明里宣传，但传了就照做——
        把不认识的取值静默替换成默认，属于「用户要 A 却给了 B」，正是要避免的毛病。
        """
        # 类型归一：非 str 入参（QA 实锤：send_as=123）直接 .strip() 会抛 AttributeError
        value = requested.strip().lower() if isinstance(requested, str) else ""
        if value in ("card", "voice", "file"):
            return value
        if value:
            self.ctx.logger.info("send_as=%r 不是有效形态，改用默认形态", requested)
        default = str(self.config.music.tool_default_mode).strip().lower()
        return default if default in ("voice", "file") else "voice"

    async def _degrade_to_card(
        self, song: SongInfo, stream_id: str, *, silent: bool, reason: str,
        outcome: Dict[str, str] | None = None, degrade: str = "card",
    ) -> bool:
        """文件形态不可用时的降级出口。

        `degrade="card"`（默认）：降级为音乐卡片。刻意**不降级为语音**：
        用户选文件图的就是音质，而语音会把音质打到 SILK 级别；卡片由官方
        播放器播放，是仅次于文件的形态。

        `degrade="text"`（B站）：只发文本提示并返回失败。B站视频构不了
        音乐平台卡片，把「视频页面链接卡片」伪装成音乐卡片属于静默换形态；
        宁可让用户看到「发不了」，也不要让他们以为拿到了同等的播放形态。
        降级必须留痕（日志 + 可选的用户提示 + 工具返回文本）。
        """
        if degrade == "text":
            self.ctx.logger.warning(
                "文件形态不可用（B站只发文件，不降级）: %s（%s）", song.display(), reason
            )
            if outcome is not None:
                outcome["kind"] = "text_degraded"
                outcome["reason"] = reason
            if not silent:
                await self.ctx.send.text(
                    f"「{song.display()}」暂时发不了音频文件（{reason}）", stream_id
                )
            return False
        self.ctx.logger.warning("文件形态不可用，降级为音乐卡片: %s（%s）", song.display(), reason)
        if outcome is not None:
            outcome["kind"] = "card_degraded"
            outcome["reason"] = reason
        if not silent:
            await self.ctx.send.text(f"暂时发不了文件（{reason}），已改为发送音乐卡片", stream_id)
        return await self._send_card(song, stream_id, silent=True)

    async def _acquire_upload_slot(
        self, guard: asyncio.Lock, budget: Optional[float]
    ) -> bool:
        """尝试拿上传槽位，**有等待上限**；超时返回 False。

        为什么必须设上限：`_send_file` 用 `_cache_guard` 串行化了整个
        「取直链 → 下载 → 上传」流程（本意是保护缓存重建）。串行本身是对的——
        并发上传会平分带宽，两个都超时；但**后来者不能死等前一个的完整上传**：
        前一个用满 50s，后来者再等 50s 才轮到，叠加必然超 Host 的 60s RPC
        预算，触发 2026-09-26 那种僵尸调用（工具结果送不回模型，Host 重试
        导致同一文件传多遍）。

        等待上限取预算的 30%，并夹在 [3, 15] 秒之间。
        """
        base = float(budget) if budget else 60.0
        wait = max(3.0, min(15.0, base * 0.3))
        try:
            await asyncio.wait_for(guard.acquire(), timeout=wait)
            return True
        except asyncio.TimeoutError:
            self.ctx.logger.warning(
                "等待上传槽位超时（%.0fs），放弃本次发送以避免超时叠加", wait
            )
            return False

    async def _send_file(
        self, song: SongInfo, stream_id: str, *, silent: bool = False,
        outcome: Dict[str, str] | None = None, degrade: str = "card",
        upload_timeout_seconds: float | None = None,
    ) -> bool:
        """把歌曲作为「群文件 / 私聊文件」发送，完整保留原始音质。

        这是唯一能绕开 QQ 语音转码（SILK ≈ 6–12 kbps + 60 秒上限）的形态：
        文件原样上传，用户下载后用播放器听。代价是必须有 NapCat HTTP API，
        且 NapCat 要能读到缓存文件（与语音本地缓存同一个前提，用 `/点歌自检` 核对）。

        `degrade`：不可用时的降级出口——`"card"`（平台歌曲，默认）或 `"text"`
        （B站，构不了卡片，宁报失败不静默换形态）。

        `upload_timeout_seconds`：NapCat 上传超时覆盖。LLM 工具路径必须传
        Host invoke_tool 预算（60s）以内的值，否则工具结果送不回模型、
        还会留下僵尸调用重复传文件（真机实锤 2026-09-26，本地库路径同因）。
        """
        api = self._get_api()
        target = await self._resolve_qq_target(stream_id)
        if target is None:
            return await self._degrade_to_card(
                song, stream_id, silent=silent,
                reason="未配置 NapCat HTTP API 或拿不到群号/QQ号", outcome=outcome,
                degrade=degrade,
            )

        guard = self._run_lock("_cache_guard")
        if not await self._acquire_upload_slot(guard, upload_timeout_seconds):
            # 槽位拿不到就快速失败，不降级、不发言——上层会继续下一个候选/平台。
            # 死等前一个上传会把自己的预算耗尽，比失败更糟。
            return False
        try:
            cache = self._cache
            if cache is None:
                return await self._degrade_to_card(
                    song, stream_id, silent=silent, reason="音频缓存未启用",
                    outcome=outcome, degrade=degrade,
                )

            media_id = song.media_id
            if song.platform == PLATFORM_QQ and not media_id:
                try:
                    detail = await api.get_qq_song_detail(song.song_id)
                except MusicAPIResponseError:
                    detail = None
                if detail is not None:
                    media_id = detail.media_id

            try:
                # 文件形态不限制 MP3：优先无损/高码率，这才是它存在的意义
                audio_url = await api.get_song_url(
                    song.song_id, song.platform, media_id, mp3_only=False
                )
            except MusicAPIResponseError as exc:
                self.ctx.logger.warning(
                    "获取音频直链失败: %s %s: %s", song.platform, song.song_id, exc
                )
                audio_url = None
            if not audio_url:
                if outcome is not None:
                    outcome["kind"] = "unavailable"
                # B站失败必须带原因：412 风控 / SESSDATA 失效 / 视频被删 /
                # dash 缺音频轨，四种故障处置完全不同，折叠成一句
                # 「未返回可用音频」等于让线上无法归因（真机 2026-10-21）。
                reason = ""
                if song.platform == PLATFORM_BILI:
                    reason = api.bili_last_error
                    if reason:
                        self.ctx.logger.warning(
                            "B站取流失败原因: bvid=%s %s", song.song_id, reason
                        )
                        if outcome is not None:
                            outcome["reason"] = reason
                if not silent:
                    message = f"找到「{song.display()}」但音乐平台未返回可用音频"
                    if reason:
                        message += f"（{reason[:100]}）"
                    await self.ctx.send.text(message, stream_id)
                return False

            try:
                # B站音频轨容器即 m4a，但 URL 路径以 .m4s 结尾（不在白名单后缀里），
                # 按 URL 推断会错落成 .mp3——必须显式指定后缀
                suffix = ".m4a" if song.platform == PLATFORM_BILI else ""
                path = await cache.get_or_download(
                    song.platform, song.song_id, audio_url, suffix=suffix
                )
                cache.retain(path)
            except AudioCacheError as exc:
                return await self._degrade_to_card(
                    song, stream_id, silent=silent,
                    reason=f"音频下载失败（{exc}）", outcome=outcome, degrade=degrade,
                )

            try:
                napcat_path, mapped = cache.napcat_path_checked(path)
                if not mapped:
                    await self._warn_map_once(stream_id, silent=silent)
                display = song.display().strip() or path.stem
                file_name = f"{display}{path.suffix}"
                ok, _data = await napcat_upload_guarded(
                    api, napcat_path, logger=self.ctx.logger, name=file_name, **target,
                    timeout_seconds=upload_timeout_seconds,
                )
            finally:
                cache.release(path)
        finally:
            guard.release()

        if not ok and upload_is_unconfirmed(api, _data):
            mark_delivery_unconfirmed(outcome)
            self.ctx.logger.warning("文件投递状态未确认，停止换源与降级补发: %s", song.display())
            return False
        if ok:
            self.ctx.logger.info("已作为文件发送: %s（%s）", file_name, napcat_path)
            if outcome is not None:
                outcome["kind"] = "file"
                outcome["file_name"] = file_name
            if not silent:
                await self.ctx.send.text(f"已发送文件：{file_name}", stream_id)
            return True
        return await self._degrade_to_card(
            song, stream_id, silent=silent, reason="NapCat 上传失败",
            outcome=outcome, degrade=degrade,
        )

    @send_side_effect_guard
    async def _send_song(
        self, song: SongInfo, stream_id: str, *, silent: bool = False, mode: str = "",
        outcome: Dict[str, str] | None = None,
        upload_timeout_seconds: float | None = None,
    ) -> bool:
        """按发送形态分发。`mode` 留空则用配置里的 `play_mode`。

        `outcome` 为可选出参：真实发送形态与降级原因会写回其中，
        供 @Tool 生成**与实际一致**的工具返回文本（避免 reply 模型
        看到「已发送文件」而用户实际收到卡片）。
        """
        resolved = (mode or str(self.config.music.play_mode)).strip().lower()
        if song.platform == PLATFORM_LOCAL:
            # 本地歌曲库：card 无意义，形态由 _send_local 内部回落 library.send_mode
            return await self._send_local(
                song, stream_id, silent=silent, mode=mode, outcome=outcome,
                upload_timeout_seconds=upload_timeout_seconds,
            )
        if song.platform == PLATFORM_BILI:
            # B站固定文件形态：m4a 音频喂给语音通道会被 QQ 转码 SILK 且 60 秒截断，
            # 卡片又构不了（没有平台歌曲 ID）——唯一合理形态就是原样发文件。
            # NapCat / 缓存不可用时按「文本提示」收场，不静默换成劣化形态。
            if resolved != "file":
                self.ctx.logger.info(
                    "B站音频固定以文件形态发送（请求形态=%s 已覆盖）", resolved
                )
            return await self._send_file(
                song, stream_id, silent=silent, outcome=outcome, degrade="text",
                upload_timeout_seconds=upload_timeout_seconds,
            )
        if resolved == "file":
            return await self._send_file(
                song, stream_id, silent=silent, outcome=outcome,
                upload_timeout_seconds=upload_timeout_seconds,
            )
        if outcome is not None:
            outcome["kind"] = "voice" if resolved == "voice" else "card"
        if resolved == "voice":
            return await self._send_voice(song, stream_id, silent=silent)
        return await self._send_card(song, stream_id, silent=silent)

    # ---------- 搜索 ----------

    async def _search(self, query: str, platform: str) -> List[SongInfo]:
        """搜索歌曲（异常口径交给调用方处理）。"""
        api = self._get_api()
        return await api.search(query, platform, limit=int(self.config.music.search_limit))

    async def _search_and_send(
        self, query: str, platform: str, stream_id: str, trigger_text: str = ""
    ) -> Tuple[bool, str]:
        """搜索并按「单首直发 / 多首列候选」策略发送（命令与卡片解析共用）。

        Args:
            query: 搜索串。
            platform: 用户显式指定的平台（空串 = 未指定）。
            stream_id: 目标会话。
            trigger_text: 用户原话，用于区分查询串里的歌手是用户说的还是模型补的。
        """
        # 命令路径通常能直接拿到原话；拿不到时同样回退到入站缓存，
        # 保证两条路径的校验基准一致。
        if not trigger_text:
            trigger_text = self._inbound_text.get(stream_id)
        resolved = self._resolve_platform(platform)
        if resolved == PLATFORM_BILI and not self.config.bilibili.enabled:
            message = "B站平台未启用，请在插件配置里开启 bilibili.enabled"
            await self.ctx.send.text(message, stream_id)
            return False, message
        try:
            # 未显式指定平台时，先看 VCPedia 曲库有没有这首的原曲——与工具路径
            # 同一决策（翻唱版算放错歌）。显式 `/点歌 bili|qq|163` 一律尊重用户。
            pinned = None
            if (
                not str(platform or "").strip()
                and resolved != PLATFORM_BILI
                and self.config.bilibili.enabled
            ):
                pinned = await self._vcpedia_pinned_song(query, trigger_text)
            if pinned is not None:
                results = [pinned]
            else:
                # 与工具路径同一条链路：搜索 → 歌手校验 →（必要时按歌名重搜）
                # → 相关度排序。列表顺序直接影响用户选到哪首，必须先过滤再列候选。
                results = await self._search_ranked(query, resolved)
        except MusicAPIResponseError as exc:
            # 只有平台缺登录态/被风控时给出可操作的下一步提示
            if resolved == PLATFORM_QQ and "缺少配置" in str(exc):
                self.ctx.logger.warning("QQ音乐搜索不可用: %s", exc)
                message = "QQ音乐搜索需要先配置 qq.uin 与 qqmusic_key，或改用 /点歌 163 <歌曲名>"
            elif resolved == PLATFORM_BILI and "风控" in str(exc):
                self.ctx.logger.warning("B站搜索被风控: %s", exc)
                message = "B站搜索暂时被限流（风控），请稍后再试；配置 bilibili.sessdata 可降低概率"
            else:
                self.ctx.logger.error("音乐搜索失败: %s", exc.diagnostic())
                message = "搜索歌曲时出错，请稍后再试"
            await self.ctx.send.text(message, stream_id)
            return False, message
        except Exception:
            self.ctx.logger.exception("音乐搜索异常: platform=%s query=%r", resolved, query)
            message = "搜索歌曲时出错，请稍后再试"
            await self.ctx.send.text(message, stream_id)
            return False, message

        if not results:
            message = f"在{self._platform_name(resolved)}上没找到「{query}」"
            await self.ctx.send.text(message, stream_id)
            return False, message

        if len(results) == 1 or self.config.music.auto_select_first:
            song = results[0]
            sent = await self._send_song(song, stream_id)
            if not sent and delivery_unconfirmed_seen():
                notice = unconfirmed_notice(song.display())
                await self.ctx.send.text(notice, stream_id)
                return False, notice
            return sent, f"已发送: {song.display()}" if sent else f"发送失败: {song.display()}"

        self._remember_pending(stream_id, results, resolved)
        await self.ctx.send.text(self._format_results(results), stream_id)
        return True, f"找到 {len(results)} 首，已列出候选"

    # ---------- 按歌曲 ID 发送（链接 / 卡片解析用） ----------

    async def _send_by_ref(
        self, ref: MusicRef, stream_id: str, *, card: Optional[MusicCardInfo] = None
    ) -> bool:
        """按链接解析结果发送歌曲（解析场景静默处理，不刷屏）。"""
        song = SongInfo(
            song_id=ref.song_id,
            name=card.song_name if card else "",
            artists=card.artist if card else "",
            platform=ref.platform,
        )
        return await self._send_song(song, stream_id, silent=True)

    async def _ref_from_message_raw(self, message_id: str) -> Optional[MusicRef]:
        """调 NapCat `/get_msg` 从原始消息的 json 段精确解析歌曲 ID。

        适配器把音乐卡片转成纯文本后会丢掉歌曲 ID，只有回溯原始消息才能拿到
        jumpUrl。未配置 NapCat HTTP API 时直接返回 None（走文本兜底）。
        """
        try:
            numeric_id = int(message_id)
        except (TypeError, ValueError):
            return None
        data = await self._get_api().get_raw_message(numeric_id)
        if not data:
            return None
        segments = data.get("message")
        if not isinstance(segments, list):
            return None

        for segment in segments:
            if not isinstance(segment, dict) or segment.get("type") != "json":
                continue
            raw = segment.get("data")
            raw_json = str(raw.get("data") or "") if isinstance(raw, dict) else ""
            if not raw_json:
                continue
            try:
                parsed = json.loads(raw_json)
            except (ValueError, TypeError):
                continue
            if not isinstance(parsed, dict):
                continue

            app = str(parsed.get("app") or "")
            meta = parsed.get("meta")
            if not isinstance(meta, dict):
                continue

            # 音乐卡片：app 为 com.tencent.music.lua / com.tencent.structmsg
            if app in ("com.tencent.music.lua", "com.tencent.structmsg"):
                music = meta.get("music") or meta.get("news") or {}
                if isinstance(music, dict):
                    ref = await self._ref_from_url(str(music.get("jumpUrl") or ""))
                    if ref is not None:
                        return ref

            # 音乐小程序：com.tencent.miniapp_01
            if app == "com.tencent.miniapp_01":
                detail = meta.get("detail_1")
                if isinstance(detail, dict) and str(detail.get("title") or "") in (
                    "QQ音乐", "网易云音乐"
                ):
                    ref = await self._ref_from_url(str(detail.get("qqdocurl") or ""))
                    if ref is not None:
                        return ref
        return None

    async def _ref_from_url(self, url: str) -> Optional[MusicRef]:
        """从 URL 解析 MusicRef；短链先做重定向解析。"""
        if not url:
            return None
        ref = parse_music_url(url)
        if ref is None:
            return None
        if not ref.short:
            return ref
        resolved = await self._get_api().resolve_short_url(url)
        if not resolved:
            return None
        inner = parse_music_url(resolved)
        if inner is None or inner.short:
            return None
        return inner

    # ---------- 生命周期 ----------

    async def on_load(self) -> None:
        """插件加载：初始化并发原语与音频缓存。"""
        # 日志脱敏必须先装：插件手握三套凭据（网易云 MUSIC_U、QQ uin+qqmusic_key、
        # B站 SESSDATA），而 `logger.exception()` 会把异常消息原样打进日志——
        # 适配器抛的异常里可能内嵌它请求时用的 cookie 串。
        install_secret_scrubber(self.ctx.logger)
        self._run_lock("_cache_guard")
        try:
            await self._start_cache()
        except Exception:
            self.ctx.logger.exception("初始化音频缓存失败（voice 本地缓存不可用）")
        # 行为自检：把生效配置打进启动日志，真机排障时一眼可见
        self.ctx.logger.info(
            "点歌插件已加载 version=%s enabled=%s platform=%s mode=%s voice_source=%s "
            "prefix=%s 网易云登录=%s QQ音乐登录=%s B站=%s NapCat直连=%s 本地歌曲库=%s",
            SUPPORTED_CONFIG_VERSION,
            self.config.plugin.enabled,
            self.config.music.default_platform,
            self.config.music.play_mode,
            self.config.music.voice_source,
            self.config.music.command_prefix,
            bool(self.config.netease.music_u),
            bool(self.config.qq.uin and self.config.qq.qqmusic_key),
            f"enabled={self.config.bilibili.enabled} sessdata={bool(self.config.bilibili.sessdata)}",
            bool(self.config.napcat.http_url),
            bool(self._get_library()),
        )

    async def on_unload(self) -> None:
        """插件卸载：取消后台任务、关闭连接与缓存。"""
        await self._stop_cache()
        if self._api is not None:
            await self._api.close()
            self._api = None
        self._pending.clear()
        self._qq_targets.clear()
        self._library = None
        self._library_key = ("", "", -1)
        self.ctx.logger.info("点歌插件已卸载")

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        """配置热重载：重建 API 客户端与音频缓存。"""
        del config_data, version
        if scope != CONFIG_RELOAD_SCOPE_SELF:
            return
        await self._stop_cache()
        if self._api is not None:
            await self._api.close()
            self._api = None
        try:
            await self._start_cache()
        except Exception:
            self.ctx.logger.exception("重建音频缓存失败")
        self.ctx.logger.info("点歌插件配置已更新，API 客户端与音频缓存已重置")
        # 映射告警去重标记随配置重置：改完缓存/NapCat 路径后应重新提示一次，
        # 否则用户修完配置也看不到核对提示
        self._map_warned = False
        # 本地歌曲库随配置重建（目录/NapCat 目录/刷新间隔任一变了都会换实例）
        self._library = None
        self._library_key = ("", "", -1)
        self._lib_map_warned = False

    # ---------- @Command ----------

    @Command(
        "点歌",
        description="搜索点歌，可用 /点歌 [163|qq|bili] <歌曲名> 指定平台",
        pattern=(
            _PFX + r"\s*点歌"
            r"(?:\s+(?P<platform>163|qq|网易云音乐|网易云|网易|netease|qq音乐|qqmusic"
            r"|bilibili|bili|[Bb]站|哔哩哔哩))?"
            r"\s+(?P<query>.+?)\s*$"
        ),
    )
    async def cmd_点歌(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """处理 `/点歌` 命令。"""
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        self._remember_qq_target(stream_id, kwargs.get("message"))

        query = str(groups.get("query") or "").strip()
        if not query:
            # 分组缺失时退回自行解析原始文本，避免因 Host 版本差异静默失效
            match = re.search(
                re.escape(str(self.config.music.command_prefix)) + r"\s*点歌\s*(?P<query>.+)$",
                self._extract_text(kwargs),
            )
            query = (match.group("query") or "").strip() if match else ""

        if not query:
            await self.ctx.send.text(
                f"用法：{self.config.music.command_prefix}点歌 [163|qq|bili] <歌曲名>", stream_id
            )
            return False, "缺少歌曲名", 0

        ok, message = await self._search_and_send(
            query, str(groups.get("platform") or ""), stream_id,
            trigger_text=self._extract_text(kwargs),
        )
        return ok, message, 2

    @Command(
        "选歌",
        description="从候选列表里选一首歌播放，用法 /选歌 <序号>",
        pattern=_PFX + r"\s*选歌\s*(?P<index>\d+)\s*$",
    )
    async def cmd_选歌(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """处理 `/选歌` 命令。"""
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        self._remember_qq_target(stream_id, kwargs.get("message"))

        raw_index = str(groups.get("index") or "").strip()
        if not raw_index:
            match = re.search(
                re.escape(str(self.config.music.command_prefix)) + r"\s*选歌\s*(\d+)$",
                self._extract_text(kwargs),
            )
            raw_index = match.group(1) if match else ""

        prefix = self.config.music.command_prefix
        if not raw_index:
            await self.ctx.send.text(f"用法：{prefix}选歌 <序号>", stream_id)
            return False, "缺少序号", 0

        pending = self._pop_pending(stream_id)
        if pending is None:
            await self.ctx.send.text(f"没有待选的歌曲，先用 {prefix}点歌 <歌曲名> 搜索", stream_id)
            return False, "无待选歌曲", 0

        results, _platform, _ts = pending
        index = int(raw_index)
        if index < 1 or index > len(results):
            # 序号非法就把候选放回去，用户还能重选
            self._pending[stream_id] = pending
            await self.ctx.send.text(f"序号超出范围，请输入 1~{len(results)}", stream_id)
            return False, "序号超出范围", 0

        song = results[index - 1]
        sent = await self._send_song(song, stream_id)
        if not sent and delivery_unconfirmed_seen():
            notice = unconfirmed_notice(song.display())
            await self.ctx.send.text(notice, stream_id)
            return False, notice, 2
        return sent, f"已选择: {song.display()}", 2

    @Command(
        "点歌状态",
        description="查看点歌插件运行状态与自检信息",
        pattern=_PFX + r"\s*点歌状态\s*$",
    )
    async def cmd_点歌状态(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """状态命令：一眼看清配置是否生效、哪些平台可用。"""
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        lines = [
            f"🎧 点歌插件 v{SUPPORTED_CONFIG_VERSION}",
            f"启用: {self.config.plugin.enabled}",
            f"默认平台: {self._platform_name(self._resolve_platform(''))}",
            f"默认发送形态: {self.config.music.play_mode}（voice 来源: {self.config.music.voice_source}）",
            f"LLM 工具默认形态: {self.config.music.tool_default_mode}",
            f"命令前缀: {self.config.music.command_prefix}",
            f"网易云登录: {'已配置' if self.config.netease.music_u else '未配置（仅免费/低音质）'}",
            "QQ音乐登录: "
            + ("已配置" if self.config.qq.uin and self.config.qq.qqmusic_key else "未配置（搜索不可用）"),
            "B站平台: "
            + ("已启用" if self.config.bilibili.enabled else "未启用")
            + "（SESSDATA: "
            + self._bili_sessdata_state()
            + f"；时长上限 {self.config.bilibili.max_duration_seconds}s）",
            f"NapCat 直连: {'已配置' if self.config.napcat.http_url else '未配置'}",
            f"解析链接/卡片: {self.config.music.auto_parse_url}/{self.config.music.auto_parse_card}",
        ]
        # 缓存使用量（仅 voice 本地缓存有意义）
        cache = self._cache
        if cache is not None:
            storage, napcat = self._cache_dirs()
            count = total = 0
            try:
                for item in Path(storage).glob("*.mp3"):
                    count += 1
                    total += item.stat().st_size
            except OSError:
                pass
            lines.append(f"音频缓存: {count} 个 / {total // (1024 * 1024)} MB")
            lines.append(f"  写入目录: {storage}")
            lines.append(f"  NapCat 目录: {napcat}")
            lines.append("  映射检查: " + (
                "两目录相同 ✅"
                if self._same_dir_hint(storage, napcat)
                else "两目录不同，请用 /点歌自检 核对是否同一份文件"
            ))
        else:
            lines.append("音频缓存: 未启用")
        # 本地歌曲库（触发惰性扫描；状态命令是显式操作，扫一次可接受）
        library = self._get_library()
        if library is not None:
            lines.extend(library.summary_lines())
        else:
            lines.append("本地歌曲库: 未启用")
        lines.append(f"待选列表: {len(self._pending)} 个会话")

        text = "\n".join(lines)
        sent = bool(await self.ctx.send.text(text, stream_id))
        return sent, text, 2 if sent else 0

    @Command(
        "点歌自检",
        description="写缓存探针文件，用于核对 NapCat 与 MaiBot 是否看到同一份文件",
        pattern=_PFX + r"\s*点歌自检\s*$",
    )
    async def cmd_点歌自检(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """缓存目录自检：写探针并给出 NapCat 侧的核对命令。

        `voice_source=local` 唯一真正的前提是「两个目录指向同一份文件」。
        光看 `ls` 能列出同名文件不够——那也可能是两份数据，所以这里给出
        内容摘要，让用户在 NapCat 侧读同一文件后比对。
        """
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        storage, napcat = self._cache_dirs()
        try:
            probe = write_cache_probe(storage, napcat)
        except OSError as exc:
            self.ctx.logger.error("写缓存探针失败: %s", exc)
            text = f"❌ 自检失败：无法在 {storage} 写入探针文件（{exc}）"
            sent = bool(await self.ctx.send.text(text, stream_id))
            return sent, text, 2 if sent else 0

        local_mode = (
            self.config.music.play_mode == "voice"
            and self.config.music.voice_source == "local"
        )
        lines = [
            "🔍 点歌缓存目录自检",
            "",
            f"写入目录: {storage}",
            f"NapCat 目录: {napcat}",
            f"探针文件: {probe.filename}",
            f"内容摘要: {probe.digest}（MD5 前 8 位）",
            "路径映射: " + ("✅ 成功" if probe.mapped else "⚠️ 失败（两目录前缀对不上）"),
        ]
        if not local_mode:
            lines.append(
                f"当前播放模式: {self.config.music.play_mode}/"
                f"{self.config.music.voice_source} —— 未使用本地缓存"
            )

        # 按 NapCat 侧路径形态给对应平台的核对命令，避免给出跑不通的写法
        if probe.napcat_path.startswith("/"):
            hints = [
                f"  docker exec <NapCat容器名> md5sum {probe.napcat_path}",
                f"  md5sum {probe.napcat_path}    # NapCat 非 Docker（Linux）",
            ]
        else:
            hints = [
                f'  certutil -hashfile "{probe.napcat_path}" MD5',
                f'  Get-FileHash "{probe.napcat_path}" -Algorithm MD5    # PowerShell',
            ]
        lines += [
            "",
            "在 NapCat 侧执行其一，比对摘要前 8 位：",
            *hints,
            "",
            "一致 → 同一份文件，voice_source=local 可用",
            "不一致或文件不存在 → 两份数据，请改 remote 或修正挂载/路径",
            f"核对完可删除探针: {probe.storage_path}",
        ]

        text = "\n".join(lines)
        sent = bool(await self.ctx.send.text(text, stream_id))
        return sent, text, 2 if sent else 0

    @Command(
        "点歌联动自检",
        description="自检与 cv_lyric_context 的原曲联动：API 可见性、探测与失败分类计数",
        pattern=_PFX + r"\s*点歌联动自检\s*$",
    )
    async def cmd_点歌联动自检(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """VCPedia 联动自检（v1.8.0 联动加固 P1-C）。

        三段信息：
        1. `api.list` 可见性——提供方插件在不在、API 版本/超时声明对不对；
        2. 真实探测——走与点歌完全相同的 `_vcpedia_lookup` 链路查一首探针歌，
           给出结果分类（探测不计入运行计数）；
        3. 内存计数——本次启动以来各分类的次数，重启清零。
        """
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        lines = [
            "🔗 点歌 × VCPedia 联动自检",
            f"提供方: {VCPEDIA_PLUGIN_ID}",
            f"契约: cv_music v1（schema_version=1，超时预算 3000ms）",
            f"查询开关 bilibili.vcpedia_lookup: "
            + ("开" if self.config.bilibili.vcpedia_lookup else "关（不发起查询）"),
        ]

        # 1) api.list 可见性（老 Host / 无代理时降级为提示，不报错）
        full_name = f"{VCPEDIA_PLUGIN_ID}.get_song_bilibili"
        try:
            listing = await asyncio.wait_for(
                self.ctx.api.list(plugin_id=VCPEDIA_PLUGIN_ID), timeout=3.0
            )
        except AttributeError:
            lines.append("API 可见性: 当前 Host 无 ctx.api 代理（老版本），联动自动跳过")
            listing = None
        except Exception as exc:  # noqa: BLE001 - 自检只报告，不抛错
            lines.append(f"API 可见性: 查询失败（{_classify_vcpedia_exception(exc)}）: {exc}")
            listing = None
        if listing is not None:
            entries = listing
            if isinstance(listing, dict):  # 容错：未解包的原始返回
                entries = listing.get("apis") or []
            if not isinstance(entries, list):
                entries = []
            target = next(
                (e for e in entries
                 if isinstance(e, dict)
                 and (e.get("full_name") == full_name
                      or (e.get("plugin_id") == VCPEDIA_PLUGIN_ID
                          and e.get("name") == "get_song_bilibili"))),
                None,
            )
            if target is None:
                lines.append("API 可见性: ❌ 不可见（插件未安装/未启用，或 API 未公开）")
            else:
                meta = target.get("metadata") or {}
                lines.append(
                    "API 可见性: ✅ 可见"
                    f"（version={target.get('version')}，timeout_ms={meta.get('timeout_ms', '未声明→宿主默认60s')}）"
                )

        # 2) 真实探测：与点歌同一条链路；探针歌故意选 unlikely 命中，
        #    拿到 not_found_or_no_bvid 即证明整条 RPC 往返健康。
        if self.config.bilibili.vcpedia_lookup:
            _song, outcome = await self._vcpedia_lookup("联动自检探针歌曲")
            hint = {
                "hit": "✅ 链路正常（探针歌竟被收录，按原曲直连）",
                "not_found_or_no_bvid": "✅ 链路正常（曲库未收录探针歌，属预期）",
                "timeout": "❌ 超时（>3s）：提供方负载或 Host RPC 异常",
                "not_installed": "❌ 提供方插件未安装/未启用",
                "no_api_proxy": "⚠️ 老 Host 无 api 代理，联动自动跳过",
                "schema_mismatch": "❌ 返回形状不符合契约（版本不匹配？）",
                "error": "❌ 未预期异常，详见日志",
            }.get(outcome or "", "未发起查询")
            lines.append(f"探测: {outcome or '无'} —— {hint}")
        else:
            lines.append("探测: 跳过（查询开关已关闭）")

        # 3) 内存计数（本次启动以来；探测本身不计数）
        lines.append("运行计数（重启清零）:")
        for key in _VCPEDIA_OUTCOMES:
            lines.append(f"  {key}: {self._vcpedia_stats.get(key, 0)}")

        text = "\n".join(lines)
        sent = bool(await self.ctx.send.text(text, stream_id))
        return sent, text, 2 if sent else 0

    @Command(
        "本地歌",
        description="播放本地歌曲库里的歌，用法 /本地歌 <关键词>",
        pattern=_PFX + r"\s*本地歌(?:\s+(?P<query>.+?))?\s*$",
    )
    async def cmd_本地歌(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """处理 `/本地歌` 命令：搜本地库，单首直发、多首列候选。"""
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        self._remember_qq_target(stream_id, kwargs.get("message"))

        library = self._get_library()
        if library is None:
            message = "本地歌曲库未启用，请在插件配置里开启 library.enabled 并配置歌曲目录"
            await self.ctx.send.text(message, stream_id)
            return False, message, 0

        query = str(groups.get("query") or "").strip()
        if not query:
            match = re.search(
                re.escape(str(self.config.music.command_prefix)) + r"\s*本地歌\s*(?P<query>.+)$",
                self._extract_text(kwargs),
            )
            query = (match.group("query") or "").strip() if match else ""
        if not query:
            message = f"用法：{self.config.music.command_prefix}本地歌 <关键词>"
            await self.ctx.send.text(message, stream_id)
            return False, "缺少关键词", 0

        tracks = library.search(query, limit=int(self.config.library.search_limit))
        if not tracks:
            message = f"本地歌曲库里没有找到「{query}」"
            await self.ctx.send.text(message, stream_id)
            return False, message, 2

        songs = [SongInfo(**track_to_song_info_fields(track)) for track in tracks]
        if len(songs) == 1 or self.config.music.auto_select_first:
            song = songs[0]
            sent = await self._send_song(song, stream_id)
            if not sent and delivery_unconfirmed_seen():
                notice = unconfirmed_notice(song.display())
                await self.ctx.send.text(notice, stream_id)
                return False, notice, 2
            return sent, f"已发送本地歌曲: {song.display()}" if sent else f"发送失败: {song.display()}", 2

        self._remember_pending(stream_id, songs, PLATFORM_LOCAL)
        await self.ctx.send.text(self._format_results(songs, "本地歌曲库"), stream_id)
        return True, f"本地库找到 {len(songs)} 首，已列出候选", 2

    @Command(
        "本地库",
        description="查看本地歌曲库状态，用法 /本地库 [刷新]",
        pattern=_PFX + r"\s*本地库(?:\s+(?P<action>刷新|rescan))?\s*$",
    )
    async def cmd_本地库(
        self, matched_groups: Optional[Dict[str, str]] = None, **kwargs: Any
    ) -> Tuple[bool, str, int]:
        """处理 `/本地库` 命令：查看状态或强制重建索引。"""
        groups = matched_groups if isinstance(matched_groups, dict) else {}
        if not self._prefix_ok(str(groups.get("pfx") or "")):
            return False, "", 0

        stream_id = self._extract_stream_id(kwargs)
        library = self._get_library()
        if library is None:
            text = "本地歌曲库未启用，请在插件配置里开启 library.enabled 并配置歌曲目录"
            sent = bool(await self.ctx.send.text(text, stream_id))
            return sent, text, 2 if sent else 0

        action = str(groups.get("action") or "").strip().lower()
        if action == "刷新":
            count = library.rescan()
            text = f"🔄 本地歌曲库索引已重建：{count} 首"
        else:
            text = "\n".join(["🎧 本地歌曲库状态", *library.summary_lines()])
        sent = bool(await self.ctx.send.text(text, stream_id))
        return sent, text, 2 if sent else 0

    # ---------- @Tool ----------

    @staticmethod
    def _describe_outcome(song: SongInfo, mode: str, outcome: Dict[str, str]) -> str:
        """按**真实发送形态**生成工具返回文本。

        真机实锤（2026-09-11）：文件上传失败降级为卡片后，工具仍返回「已发送文件」，
        reply 模型据此对用户说「文件版《哑巴》你看看收到没」，而用户实际收到卡片。
        这里以 _send_file 写回的 outcome 为准，如实说明已降级，并提示可照实转述。
        """
        display = song.display()
        kind = outcome.get("kind") or ("file" if mode == "file" else "voice")
        if kind == "file":
            return f"已发送文件: {display}"
        if kind == "card_degraded":
            reason = outcome.get("reason") or "文件发送不可用"
            return (
                f"歌曲「{display}」原本要发文件，但发文件失败（{reason}），"
                "已改为发送音乐卡片。请如实告诉用户收到的是音乐卡片而不是文件，"
                "不要再说「文件已发送」。"
            )
        if kind == "unavailable":
            return f"找到「{display}」但音乐平台未返回可用音频"
        if kind == "text_degraded":
            reason = outcome.get("reason") or "发送不可用"
            return (
                f"歌曲「{display}」原本要发音频文件，但发送失败（{reason}），本次没有发送。"
                "请如实告知用户，不要谎称已发送。"
            )
        if kind == "card":
            return f"已以音乐卡片发送: {display}"
        return f"已播放: {display}"

    @Tool(
        "search_and_play_music",
        description=(
            "搜索歌曲并把歌发到当前聊天。"
            "当用户想听歌、点歌、放首歌、找某首歌时使用；"
            "用户贴了歌词、正在聊某首歌并表示想听（如「放一下」「来一段」「我想听」）时也用这个工具。"
            "**默认不要传 send_as**，插件会按配置的默认形态发送；"
            "只有用户本条消息里明确要求「发文件 / 无损 / 要好音质」时才传 send_as=file。"
            "**默认也不要传 platform**，插件会自动选平台并逐首尝试候选；"
            "只有用户本条消息**明确指定了平台**（「用B站放」「去网易云搜」「QQ音乐上放」）"
            "时才填 platform。"
            "若启用了本地歌曲库，本工具会优先在本地库里找（返回文本带「来自本地歌曲库」标记），"
            "没命中再搜音乐平台。\n"
            "本工具已内置换源与重试；若返回播放失败，不要重复调用，直接告诉用户即可。"
            "若返回文件投递状态未确认，请先让用户核对聊天记录，不要重发或换平台重发。\n\n"
            # SDK 2.22+ 的 normalize_tool_description 在 description 非空时会
            # **丢弃** detailed_description（2.23.0 实测同行为）——参数指导
            # （含「可点播查询」联动提示）必须并进 description 才能存活。
            "参数 query 为歌曲名，或「歌名 歌手」关键词。"
            "若上下文里已有其它插件给出的「可点播查询」串，直接把整串填进 query；"
            "不要把一句歌词当 query，也不要自己另猜歌名。\n"
            "参数 send_as：**绝大多数情况留空不传**，留空时按插件配置的默认形态发送。\n"
            "- 留空（推荐）：用配置默认形态，用户没提要求时一律这样；\n"
            "- voice：语音消息，点开即播；\n"
            "- file：音频文件，保留原始音质、不受 QQ 语音转码与 60 秒限制。"
            "**仅当用户本条消息明确说「发文件 / 要无损 / 要好音质」时**才传，"
            "不要因为「音质更好」就自作主张传 file。\n"
            "调用后会直接把最佳匹配发到当前会话，不会列出候选项让用户选，"
            "因此不要用它做「只是搜一下看看」。"
            "一次只发一首。返回文本以「已播放」/「已发送文件」/「已以音乐卡片发送」开头表示成功；\n"
            "**重要**：若返回文本说「原本要发文件…已改为发送音乐卡片」，说明文件形态失败了，"
            "实际送达的是音乐卡片。此时必须如实告诉用户收到的是卡片，不要谎称已发文件。"
        ),
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="歌曲名或「歌名 歌手」关键词",
                required=True,
            ),
            ToolParameterInfo(
                name="send_as",
                param_type=ToolParamType.STRING,
                description=(
                    "一般留空。留空=按插件配置的默认形态发送；"
                    "仅当用户明确要求「发文件/无损/好音质」时才填 file"
                ),
                required=False,
            ),
            ToolParameterInfo(
                name="platform",
                param_type=ToolParamType.STRING,
                description=(
                    "一般留空。仅当用户本条消息明确指定平台时才填："
                    "bili（B站/哔哩哔哩）、163（网易云）、qq（QQ音乐）"
                ),
                required=False,
            ),
        ],
        # MaiSaka 1.4.x 的 Planner 只把 visibility=visible 的工具写进请求的
        # tools 数组（reasoning_engine._build_action_tool_definitions）；插件工具
        # 默认 deferred，只经 tool_search 以**上下文文本**形式出现，模型手里没有
        # 可调用的 function，于是反复 tool_search 却始终不调用。
        # 2026-11-28 真机实锤：连续 11 轮空转后由 reply 编造「这次是真放上了」。
        visibility="visible",
        # 多平台换源 + 音频下载上传可能超过宿主默认 60s RPC 预算；显式声明 180s。
        timeout_ms=180_000,
    )
    async def search_and_play_music(
        self, query: str = "", send_as: str = "", platform: str = "", **kwargs: Any
    ) -> Dict[str, Any]:
        """LLM 点歌：直发最佳匹配，失败自动换平台。"""
        stream_id = self._extract_stream_id(kwargs)
        self._remember_qq_target(stream_id, kwargs.get("message"))

        # 类型归一：@Tool 参数由 Host 注入，理论上都是 str，但非 str 会让
        # (query or "").strip() 直接抛 AttributeError（QA 实锤：query=123）。
        keyword = query.strip() if isinstance(query, str) else ("" if query is None else str(query).strip())
        if not keyword:
            return {"content": "请提供歌曲名或关键词"}
        if not stream_id:
            return {"content": "当前会话缺少 stream_id，无法发送歌曲"}

        mode = self._resolve_send_as(send_as)
        trigger_text = self._extract_text(kwargs)
        # 纯占位文本（[voiceurl消息] / [music消息]）是 Host 生成的载荷占位符，
        # 不含用户表达，按「拿不到触发文本」处理，从而尊重调用方入参
        if trigger_text and _RE_PLACEHOLDER_ONLY.match(trigger_text.strip()):
            trigger_text = ""
        # 工具载荷里通常**没有**用户原话（只有 query/send_as/platform/stream_id），
        # 而参数可信度校验必须以原话为基准——回退到入站钩子登记的最近一条文本。
        # 真机 2026-10-22 22:27：这里一直是空，导致 platform 与歌手校验全部静默失效。
        if not trigger_text:
            trigger_text = self._inbound_text.get(stream_id)
        # 代码层兜底（双向）：
        # 1) 触发消息明确要「文件/无损/好音质」→ 强制 file，
        #    不依赖 LLM 自觉传 send_as（LongCat 实测会漏传）；
        # 2) 反过来，LLM 自作主张传了 file、但用户根本没提 → 回落配置默认形态。
        #    真机实锤（2026-09-12）：用户配置 tool_default_mode=voice，
        #    只说「放一首万能处方」却收到了文件——模型被工具描述里的「音频文件」诱导了。
        # 否定/反问语境的过滤在 _has_file_intent 内（逐小句判断）。
        has_file_intent = _has_file_intent(trigger_text)
        if mode != "file" and has_file_intent:
            mode = "file"
            self.ctx.logger.info(
                "触发消息含「发文件」意图，强制 file 形态: %.60s", trigger_text
            )
        elif mode == "file" and trigger_text and not has_file_intent:
            fallback = str(self.config.music.tool_default_mode).strip().lower()
            mode = fallback if fallback in ("voice", "file") else "voice"
            self.ctx.logger.info(
                "LLM 传了 send_as=file 但触发消息无此意图，回落默认形态 %s: %.60s",
                mode, trigger_text,
            )
        # 记录形态决策，便于排查「用户没要求却发了文件」这类问题
        self.ctx.logger.info(
            "工具形态决策: send_as=%r -> mode=%s（tool_default_mode=%s 意图=%s）",
            send_as, mode, self.config.music.tool_default_mode, has_file_intent,
        )

        # ── 本地歌曲库优先 ──
        # 库开着且开了 tool_prefer_local、关键词强匹配时直接发本地文件；
        # 未命中或发送失败（如 NapCat 不可用）都继续走下面的平台搜索，不留死路。
        library = self._get_library()
        if library is not None and self.config.library.tool_prefer_local:
            tracks = library.search(keyword, limit=1)
            if tracks and self._local_strong_match(keyword, tracks[0].name):
                # 本地形态决策：显式 send_as > 「发文件」意图 > 库配置 send_mode。
                # 全局 tool_default_mode（默认 voice）不适用于本地文件——
                # 语音会打到 SILK 音质，库配置 file 的本意就是保真。
                requested = send_as.strip().lower() if isinstance(send_as, str) else ""
                explicit = requested if requested in ("file", "voice") else ""
                local_mode = explicit or ("file" if has_file_intent else str(self.config.library.send_mode))
                local_song = SongInfo(**track_to_song_info_fields(tracks[0]))
                local_outcome: Dict[str, str] = {}
                if await self._send_song(
                    local_song, stream_id, silent=True, mode=local_mode, outcome=local_outcome,
                    upload_timeout_seconds=_TOOL_NAPCAT_UPLOAD_BUDGET,
                ):
                    kind = local_outcome.get("kind") or local_mode
                    self.ctx.logger.info(
                        "本地歌曲库优先命中并发送: %s（%s）", local_song.display(), kind
                    )
                    if kind == "file":
                        return {
                            "content": f"已发送文件: {local_song.display()}（来自本地歌曲库）"
                        }
                    return {"content": f"已播放: {local_song.display()}（来自本地歌曲库）"}
                if is_unconfirmed_outcome(local_outcome):
                    return unconfirmed_tool_reply(local_song.display())
                self.ctx.logger.warning(
                    "本地库命中但发送失败，转平台搜索: %s（原因=%s）",
                    tracks[0].name, local_outcome.get("reason", "未知"),
                )

        # ── VCPedia 原曲优先 ──
        # 产品决策（2026-10-22，用户确认「翻唱版也算放错歌」）：曲库命中就直连
        # 原曲投稿，不让网易云/QQ 的翻唱版抢在前面。这是**纠错**而非兜底——
        # 如果放在平台链末尾，用户听到的永远是平台给的第一条。
        #
        # 触发条件收紧（都不是默认成立，需要逐条满足）：
        #   1. `bilibili.enabled` 且 `bilibili.vcpedia_lookup` 开着；
        #   2. 曲库确实收录了这首且已采集 B站标识（否则返回 None，走平台链）；
        #   3. 只接受 exact / base 命中——带歌手的多 token 查询不算
        #      （见 _vcpedia_pinned_song 的 prefix 过滤）。
        # 用户是否**显式**指定了平台（「用B站放」「去网易云搜」）。
        # 这是 LLM 工具新增 platform 参数的原因：真机 2026-10-22 用户说
        # 「用b站放世末积雨云」，工具没有表达平台的入口，平台意图被整个丢掉，
        # 结果在网易云播了「洛天依ACE Studio Cover」翻唱版。
        explicit = self._try_explicit_platform(platform)
        # 参数可信度校验：LLM 可能在没有依据的情况下自己填 platform。
        # 有用户原话时以原话为准——原话没提平台，这个参数就是幻觉，忽略它
        # （忽略后会走完整平台链 + VCPedia 优先，比被绑死在单一平台上更安全）。
        # 拿不到原话（非聊天触发的直接调用）时信任显式参数。
        if explicit and trigger_text and not _platform_alias_in_text(trigger_text, explicit):
            self.ctx.logger.info(
                "工具传了 platform=%r 但用户原话未提及平台，忽略该参数: %.60s",
                platform, trigger_text,
            )
            explicit = ""
        if explicit == PLATFORM_BILI and not self.config.bilibili.enabled:
            return {"content": "B站平台未启用（配置 bilibili.enabled 后需完整重启），本次没有播放"}
        if explicit:
            self.ctx.logger.info("工具入参指定平台: %r -> %s", platform, explicit)

        if self.config.bilibili.enabled and explicit in ("", PLATFORM_BILI):
            pinned = await self._vcpedia_pinned_song(keyword, trigger_text)
            if pinned is not None:
                pinned_outcome: Dict[str, str] = {}
                if await self._send_song(
                    pinned, stream_id, silent=True, mode=mode, outcome=pinned_outcome,
                    upload_timeout_seconds=_TOOL_NAPCAT_UPLOAD_BUDGET,
                ):
                    self.ctx.logger.info(
                        "工具点歌命中 VCPedia 原曲并发送: %s", pinned.display()
                    )
                    return {"content": self._describe_outcome(pinned, mode, pinned_outcome)}
                if is_unconfirmed_outcome(pinned_outcome):
                    return unconfirmed_tool_reply(pinned.display())
                # 取流/下载失败不能断死路：继续走平台链兜底
                self.ctx.logger.warning(
                    "VCPedia 原曲发送失败，回退平台链: %s（%s）",
                    pinned.display(), pinned_outcome.get("reason") or "未知",
                )

        if explicit:
            # 用户点名了平台：只走它。跨平台重试等于违抗指令——
            # 「用B站放」却在网易云播出来，比放不出来更糟。
            platforms = [explicit]
        else:
            default = self._resolve_platform("")
            platforms = [default, PLATFORM_QQ if default == PLATFORM_NETEASE else PLATFORM_NETEASE]
            # B站永远排在最后当兜底：视频搜索噪音高于专业音乐平台，主攻版权缺口
            # （中V 曲目很多 B站有投稿）；显式指定 bili 时不受此序约束。
            if self.config.bilibili.enabled:
                platforms.append(PLATFORM_BILI)
        failures: List[str] = []

        for platform in platforms:
            try:
                # 搜索 → 歌手校验 →（必要时按歌名重搜）→ 相关度排序，
                # 全链路见 _search_ranked；宁可报失败也不要放错歌。
                ranked = await self._search_ranked(keyword, platform)
            except MusicAPIResponseError as exc:
                failures.append(f"{self._platform_name(platform)}: {exc}")
                self.ctx.logger.warning("工具搜索失败(%s): %s", platform, exc)
                continue
            except Exception:
                self.ctx.logger.exception("工具搜索异常(%s): %s", platform, keyword)
                failures.append(f"{self._platform_name(platform)}: 异常")
                continue

            for song in ranked:
                outcome: Dict[str, str] = {}
                if await self._send_song(song, stream_id, silent=True, mode=mode, outcome=outcome):
                    return {"content": self._describe_outcome(song, mode, outcome)}
                if is_unconfirmed_outcome(outcome):
                    return unconfirmed_tool_reply(song.display())
            # 搜到了但一首都没发出去：必须记进明细。此前只记「搜索抛异常」，
            # 于是真机日志里只剩 qq 一条错误（2026-10-22 21:48），
            # 163 与 B站 明明也参与了却完全不可见，排查只能靠猜。
            if ranked:
                failures.append(
                    f"{self._platform_name(platform)}: 搜到 {len(ranked)} 首但均无法发送"
                )
            else:
                failures.append(
                    f"{self._platform_name(platform)}: 无搜索结果或候选全被过滤"
                )

        self.ctx.logger.warning("工具点歌全部失败: query=%r 明细=%s", keyword, failures)
        # 返回给模型的文案**不再罗列平台名**：这句话会进入下一轮上下文，而
        # `已在网易云音乐、QQ音乐、B站搜索…` 会让模型误以为「用户在某个平台」，
        # 于是下一轮主动填 platform。真机 2026-10-22 连续三次都传了 platform='qq'，
        # 很可能就是这个文案在自我强化。平台明细留在上面的 warning 日志里。
        return {
            "content": (
                f"「{keyword}」在所有可用平台均未取到可播放音频。"
                "请不要重复调用本工具，直接告知用户当前无法播放即可。"
            )
        }

    @Tool(
        "play_local_music",
        description=(
            "播放本地歌曲库（磁盘音频文件）里的歌。"
            "仅当用户明确想听本地/离线歌曲库里的歌时使用（如「从本地库放一首」「放本地的夜曲」）；"
            "普通点歌请用 search_and_play_music。"
            "返回文本以「已发送文件」/「已播放本地歌曲」开头表示成功；失败时不要重复调用。\n\n"
            # 同 search_and_play_music：SDK 2.22+ 会丢弃 detailed_description，
            # 参数指导并进 description。
            "参数 query 为歌名或「歌名 歌手」关键词，只在本机歌曲库目录内匹配，"
            "搜不到网络平台上的歌。\n"
            "参数 send_as：留空时按库配置的默认形态发送（通常为音频文件，保留原始音质）；"
            "voice = 语音消息。本地文件构不了音乐卡片，不要传 card。\n"
            "发送需要 NapCat HTTP API 可用；失败原因会写在返回文本里。"
        ),
        parameters=[
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="歌名或「歌名 歌手」关键词（只匹配本地库文件名）",
                required=True,
            ),
            ToolParameterInfo(
                name="send_as",
                param_type=ToolParamType.STRING,
                description="一般留空。留空=按库配置默认形态；voice=语音消息。不要传 card",
                required=False,
            ),
        ],
    )
    async def play_local_music(
        self, query: str = "", send_as: str = "", **kwargs: Any
    ) -> Dict[str, Any]:
        """LLM 播放本地歌曲：库内搜索最佳匹配并直发。"""
        stream_id = self._extract_stream_id(kwargs)
        self._remember_qq_target(stream_id, kwargs.get("message"))

        keyword = query.strip() if isinstance(query, str) else ("" if query is None else str(query).strip())
        if not keyword:
            return {"content": "请提供歌名或关键词"}
        if not stream_id:
            return {"content": "当前会话缺少 stream_id，无法发送歌曲"}

        library = self._get_library()
        if library is None:
            return {
                "content": "本地歌曲库未启用。请告知用户需要在插件配置里开启本地歌曲库并配置歌曲目录。"
            }

        tracks = library.search(keyword, limit=int(self.config.library.search_limit))
        if not tracks:
            return {
                "content": f"本地歌曲库里没有找到「{keyword}」。请不要重复调用本工具，"
                "可改用普通点歌（search_and_play_music）从音乐平台搜索。"
            }

        # send_as 归一：本地文件构不了卡片；留空时用库配置形态（默认 file 保真）
        requested = send_as.strip().lower() if isinstance(send_as, str) else ""
        mode = requested if requested in ("file", "voice") else str(self.config.library.send_mode)
        self.ctx.logger.info(
            "本地库工具形态决策: send_as=%r -> mode=%s", send_as, mode
        )

        song = SongInfo(**track_to_song_info_fields(tracks[0]))
        outcome: Dict[str, str] = {}
        sent = await self._send_song(
            song, stream_id, silent=True, mode=mode, outcome=outcome,
            upload_timeout_seconds=_TOOL_NAPCAT_UPLOAD_BUDGET,
        )
        if sent:
            kind = outcome.get("kind") or mode
            if kind == "file":
                return {"content": f"已发送文件: {song.display()}（来自本地歌曲库）"}
            return {"content": f"已播放本地歌曲: {song.display()}"}
        if is_unconfirmed_outcome(outcome):
            return unconfirmed_tool_reply(song.display())
        reason = outcome.get("reason") or "发送失败"
        return {
            "content": f"本地歌曲「{song.display()}」发送失败（{reason}）。"
            "不要重复调用本工具，直接告知用户即可。"
        }

    async def _hook_send_result(self, sent: bool, stream_id: str, label: str) -> Dict[str, Any]:
        """入站解析的发送收尾：已发拦截；投递未确认提示一次并拦截；其余未发送放行。"""
        if sent:
            return {"action": "abort"}
        if delivery_unconfirmed_seen():
            await self.ctx.send.text(unconfirmed_notice(label), stream_id)
            return {"action": "abort"}
        return {"action": "continue"}

    async def _parse_music_link_inner(
        self, target: Dict[str, Any], stream_id: str, text: str
    ) -> Dict[str, Any]:
        """在 run_auto_parse_budget 内执行实际的卡片与链接解析。"""
        # ── 1. 分享卡片 ──
        if self.config.music.auto_parse_card:
            card = parse_music_card_text(text)
            if card is not None and card.query:
                ref = await self._ref_from_message_raw(str(target.get("message_id") or ""))
                if ref is None and card.url:
                    ref = await self._ref_from_url(card.url)

                if ref is not None:
                    sent = await self._send_by_ref(ref, stream_id, card=card)
                    self.ctx.logger.info(
                        "已解析音乐卡片: %s → %s %s", card.query, ref.platform, ref.song_id
                    )
                    return await self._hook_send_result(sent, stream_id, card.query)

                # 精确解析失败：正文里有音乐链接就交给第 2 步，否则按歌名搜索
                has_link = any(parse_music_url(url) is not None for url in extract_urls(text))
                if not (has_link and self.config.music.auto_parse_url):
                    platform = card.platform or self._resolve_platform("")
                    try:
                        results = await self._search(card.query, platform)
                    except MusicAPIResponseError as exc:
                        self.ctx.logger.warning("卡片搜索失败: %s", exc)
                        results = []
                    except Exception:
                        self.ctx.logger.exception("卡片搜索异常: %r", card.query)
                        results = []
                    # 卡片解析失败后退化成「按歌名搜索」，同样要过相关度过滤，
                    # 否则会把不相关的搜索首条当成用户分享的那首
                    ranked = self._rank_results(card.query, results)
                    if ranked:
                        sent = await self._send_song(ranked[0], stream_id, silent=True)
                        self.ctx.logger.info("已按卡片歌名搜索发送: %s", ranked[0].display())
                        return await self._hook_send_result(sent, stream_id, ranked[0].display())
                    self.ctx.logger.info("卡片歌名搜索无结果: %r", card.query)
                    return {"action": "continue"}

        # ── 2. 纯链接 ──
        if not self.config.music.auto_parse_url:
            return {"action": "continue"}

        # 卡片解析关闭时，只认「用户自己打进来的链接」。
        # 统一 QQ 连接器会把卡片的 jumpUrl 拼回正文，直接 extract_urls 会把卡片内附
        # 链接当成用户输入解析（真机 2026-11-04 报障），故先剥离卡片注入段。
        link_text = text
        if not self.config.music.auto_parse_card:
            link_text = strip_card_injected_text(text)
            if link_text != text:
                self.ctx.logger.info(
                    "auto_parse_card=off，已忽略卡片内附链接；用户正文=%r", link_text
                )

        for url in extract_urls(link_text):
            ref = await self._ref_from_url(url)
            if ref is None:
                continue
            sent = await self._send_by_ref(ref, stream_id)
            self.ctx.logger.info("已解析音乐链接: %s %s", ref.platform, ref.song_id)
            # 只处理第一个命中的音乐链接
            return await self._hook_send_result(sent, stream_id, f"{ref.platform} {ref.song_id}")

        return {"action": "continue"}

    # ---------- @HookHandler ----------

    @HookHandler(
        "chat.receive.after_process",
        name="parse_music_link",
        description="解析入站消息里的音乐链接与分享卡片并发送",
        mode=HookMode.BLOCKING,
        order=HookOrder.NORMAL,
        # 内部预算 20s + 取消回收缓冲，硬超时留到 25s，保证超时分支由内部接管
        timeout_ms=AUTO_PARSE_HOOK_TIMEOUT_MS,
        # 解析类钩子出错不应阻断聊天主流程
        error_policy=ErrorPolicy.SKIP,
    )
    async def parse_music_link(self, message: Any = None, **kwargs: Any) -> Dict[str, Any]:
        """入站解析：带 20s 总预算；超时未确认发送则放行原消息，已确认发送则拦截。"""
        target = message if isinstance(message, dict) else kwargs.get("message")
        if not isinstance(target, dict):
            return {"action": "continue"}

        stream_id = str(target.get("session_id") or target.get("stream_id") or "")
        text = self._extract_text({"message": target})
        if not stream_id or not text:
            return {"action": "continue"}

        self._remember_qq_target(stream_id, target)
        # 登记原话：工具调用载荷里没有用户消息，参数可信度校验要靠这份缓存
        self._inbound_text.remember(stream_id, text)

        return await run_auto_parse_budget(
            lambda: self._parse_music_link_inner(target, stream_id, text),
            remaining=remaining_auto_parse_seconds(target),
            logger=self.ctx.logger,
        )


# ================================================================ WebUI 显示层补丁
#
# 可视化模式的 FieldRenderer（dashboard/src/routes/plugin-config.tsx，
# MaiBot v1.4.4 复核）按 ui_type 渲染控件时只输出 label / hint / placeholder，
# **从不渲染 description**；本插件字段的填法说明都写在 description 里，
# 不搬进 hint，用户在配置页上一个字都看不到（源代码模式才见得到）。
# 这里只改展示元数据，不碰任何配置键与校验语义。

#: 默认收起的 section：凭据 / 高级可选功能节。收起后标题与说明仍可见，
#: 点开即可配置，避免整页卡片全开淹没常用配置。
#: qq 不在此列——uin + qqmusic_key 是 QQ音乐搜索必需项，新用户第一个要配；
#: plugin / music 是主配置，前端恒展开 plugin。
_WEBUI_COLLAPSED_SECTIONS: frozenset = frozenset(
    {"netease", "napcat", "cache", "library", "bilibili"}
)

#: 手工指定的 section 标题（键 = section 名）；仅在 SDK 输出标题等于
#: 节名（未配置 __ui_label__）时采用。
_WEBUI_SECTION_TITLES: dict = {}

#: 手工指定的字段 label（键 = (节名, 字段名)）；自动推导从 description
#: 第一小句截取，CJK 没有词边界，硬切容易出「uin——QQ音乐登录账」这类
#: 半句话 label，这些字段一律手工指定；其余字段仍走自动推导。
#: napcat_dir 在 cache / library 两节里各有一个，语义不同，必须按节区分。
_WEBUI_LABEL_OVERRIDES: dict = {
    ("music", "tool_default_mode"): "工具默认发送形态",
    ("qq", "uin"): "登录账号 uin",
    ("qq", "qqmusic_key"): "登录凭证 qqmusic_key",
    ("netease", "music_u"): "MUSIC_U Cookie",
    ("netease", "csrf_token"): "__csrf Cookie",
    ("napcat", "http_url"): "HTTP API 地址",
    ("napcat", "http_token"): "访问令牌",
    ("cache", "storage_dir"): "缓存目录（MaiBot 侧）",
    ("cache", "napcat_dir"): "缓存目录（NapCat 侧）",
    ("cache", "expire_hours"): "缓存过期时间（小时）",
    ("library", "music_dir"): "歌曲库目录（MaiBot 侧）",
    ("library", "napcat_dir"): "歌曲库目录（NapCat 侧）",
    ("library", "tool_prefer_local"): "工具优先查本地库",
    ("bilibili", "sessdata"): "SESSDATA Cookie",
    # "buvid3 Cookie" 截断后回退成字段名本身，必须手工指定
    ("bilibili", "buvid3"): "buvid3 Cookie",
    ("bilibili", "vcpedia_lookup"): "优先查 VCPedia 曲库",
}

#: 格式敏感字段的占位提示（可视化模式输入框灰字，不改校验语义）。
_WEBUI_FIELD_PLACEHOLDERS: dict = {
    ("music", "command_prefix"): "如：/ 或 #",
    ("netease", "music_u"): "如：MUSIC_U=001AbCd…（浏览器 Cookie 里复制）",
    ("netease", "csrf_token"): "如：1a2b3c4d5e（与 MUSIC_U 配对）",
    ("qq", "uin"): "如：123456789（QQ 号）",
    ("qq", "qqmusic_key"): "如：qm_keystore 里的长串凭证",
    ("napcat", "http_url"): "如：http://127.0.0.1:9999",
    ("napcat", "http_token"): "留空 = 不鉴权",
    ("cache", "storage_dir"): "留空 = 插件数据目录下的 audio_cache",
    ("cache", "napcat_dir"): "如：/app/audio（Docker 挂载路径）；留空 = 同上",
    ("library", "music_dir"): "如：D:/Music",
    ("library", "napcat_dir"): "如：/music（Docker 挂载路径）；留空 = 同上",
    ("bilibili", "sessdata"): "留空 = 匿名可用（音质上限 64k）",
    ("bilibili", "buvid3"): "留空 = 自动获取",
}

#: 可视化模式的页签分组（layout.type = tabs）。
#: 前端只渲染 tab.sections 里列出的节，**没列进任何页签的节会整块消失**，
#: 所以未知/新增的节一律追加到最后一个页签（见 _apply_webui_tabs）。
#: 宿主不认识 layout.tabs 时会走 auto 分支按 section.order 平铺，
#: 不会丢内容——页签是渐进增强，不是硬依赖。
_WEBUI_TABS: tuple = (
    {"id": "play", "title": "点歌行为", "sections": ("plugin", "music", "qq")},
    {"id": "platform", "title": "平台与登录", "sections": ("netease", "napcat", "bilibili")},
    {"id": "local", "title": "本地与缓存", "sections": ("cache", "library")},
)

#: 节内字段分组（键 = 节名，值 = 字段名 → 组名）。前端按 order 排序后
#: 依 group 首次出现顺序分块渲染 h3 小标题；未分组字段落在最前的无标题块。
_WEBUI_FIELD_GROUPS: dict = {
    "music": {
        "search_limit": "搜索与选歌",
        "relevance_floor": "搜索与选歌",
        "auto_select_first": "搜索与选歌",
        "select_timeout_seconds": "搜索与选歌",
        "auto_parse_url": "链接与卡片解析",
        "auto_parse_card": "链接与卡片解析",
        "play_mode": "发送形态",
        "tool_default_mode": "发送形态",
        "voice_source": "发送形态",
    },
    "cache": {
        "max_size_mb": "容量与清理",
        "expire_hours": "容量与清理",
        "cleanup_interval_hours": "容量与清理",
        "max_file_size_mb": "容量与清理",
        "download_timeout_seconds": "容量与清理",
    },
    "library": {
        "music_dir": "目录",
        "napcat_dir": "目录",
        "send_mode": "发送与检索",
        "tool_prefer_local": "发送与检索",
        "refresh_minutes": "发送与检索",
        "search_limit": "发送与检索",
    },
}

#: 安全可加的步进提示（只影响数字输入框的步进按钮，与 min/max 校验无关）。
_WEBUI_FIELD_STEPS: dict = {
    ("music", "relevance_floor"): 0.05,
}


#: 推导 label 用的中文分隔符（取最靠左的一个）
_WEBUI_CJK_SEPS = "。！？；，：（(、"


def _webui_label_from_description(description: str) -> str:
    """从中文 description 里取第一小句当显示标题（取不到返回空串）。

    在中英文标点里找**最靠左**的分隔符，取它前面的短语——通常是字段
    本身的名字；超长时截到 12 字符并避免把英文单词截一半。
    """
    text = (description or "").strip()
    if not text:
        return ""
    cut = len(text)
    for sep in _WEBUI_CJK_SEPS:
        idx = text.find(sep)
        if 0 < idx < cut:
            cut = idx
    text = text[:cut].strip()
    if len(text) > 12:
        text = text[:12]
        if " " in text[4:]:
            text = text[: text.rfind(" ")].rstrip() or text
    while text and text[-1] in "（(\"“：:，,；;、":
        text = text[:-1].rstrip()
    return text if len(text) >= 2 else ""


def _apply_webui_tabs(schema: dict) -> dict:
    """把 section 分组到页签（layout.type = tabs）。

    前端（``routes/plugin-config.tsx``）在 tabs 布局下**只渲染 tab.sections 里
    列出的节**，没被任何页签引用的节会整块消失。所以这里做两件事：
    ① 只保留实际存在的节；② 把所有未归类的节追加到最后一个页签。
    宿主不支持 tabs 时会退回 auto 平铺，内容不丢。
    """

    sections = schema.get("sections")
    if not isinstance(sections, dict) or not sections:
        return schema
    tabs: list = []
    grouped: list = []
    for spec in _WEBUI_TABS:
        names = [name for name in spec["sections"] if name in sections]
        if not names:
            continue
        tabs.append({"id": spec["id"], "title": spec["title"], "sections": names})
        grouped.extend(names)
    leftover = [name for name in sections if name not in grouped]
    if not tabs:
        return schema
    tabs[-1]["sections"].extend(leftover)
    schema["layout"] = {"type": "tabs", "tabs": tabs}
    return schema


def _apply_webui_display_polish(schema: dict) -> dict:
    """把 description 抄进 hint、补中文 label / 节标题、收起可选节、分组页签。"""
    if not isinstance(schema, dict):
        return schema
    sections = schema.get("sections")
    if not isinstance(sections, dict):
        return schema
    for name, section in sections.items():
        if not isinstance(section, dict):
            continue
        if name in _WEBUI_COLLAPSED_SECTIONS:
            section["collapsed"] = True
        title = section.get("title")
        if not title or title == name:
            new_title = _WEBUI_SECTION_TITLES.get(name) or _webui_label_from_description(
                section.get("description") or ""
            )
            if new_title and new_title != name:
                section["title"] = new_title
        groups = _WEBUI_FIELD_GROUPS.get(name) or {}
        for fname, field in (section.get("fields") or {}).items():
            if not isinstance(field, dict):
                continue
            if fname == "config_version":
                field["hidden"] = True  # 插件自维护字段：可视化模式不渲染，源代码模式仍可见
            if not field.get("hint") and field.get("description"):
                field["hint"] = field["description"]
            key = (name, fname)
            if not field.get("placeholder") and key in _WEBUI_FIELD_PLACEHOLDERS:
                field["placeholder"] = _WEBUI_FIELD_PLACEHOLDERS[key]
            if key in _WEBUI_FIELD_STEPS and not field.get("step"):
                field["step"] = _WEBUI_FIELD_STEPS[key]
            if fname in groups and not field.get("group"):
                field["group"] = groups[fname]
            # 手工 label 优先：自动推导只在前者缺席时兜底
            if key in _WEBUI_LABEL_OVERRIDES:
                field["label"] = _WEBUI_LABEL_OVERRIDES[key]
            else:
                label = field.get("label")
                if (not label or label == fname) and field.get("description"):
                    new_label = _webui_label_from_description(field["description"])
                    if new_label and new_label != fname:
                        field["label"] = new_label
    return _apply_webui_tabs(schema)


def create_plugin() -> MusicRequestPlugin:
    """Runner 加载入口。"""
    return MusicRequestPlugin()
