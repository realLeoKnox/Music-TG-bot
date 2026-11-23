import asyncio
import html
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import httpx
import yt_dlp

from config import (
    SOURCE_LABELS,
    mask_proxy_url,
    runtime_config,
    sanitize_error,
)

logger = logging.getLogger("ytmusic_bot.sources")

T = TypeVar("T")

TEMP_EXTENSIONS = {".part", ".ytdl", ".temp", ".tmp", ".webp", ".jpg", ".jpeg", ".png", ".json"}
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
HTML_TAG_RE = re.compile(r"<[^>]+>")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

SOURCE_ALIASES = {
    "yt": "yt",
    "ytm": "yt",
    "youtube": "yt",
    "bili": "bili",
    "bilibili": "bili",
    "b站": "bili",
    "sc": "sc",
    "soundcloud": "sc",
}

ROUTE_LABELS = {
    "proxy": "代理",
    "direct": "本机直连",
    "cache": "本地缓存",
}

CONNECTIVITY_TARGETS = [
    ("youtube", "YouTube", "https://www.youtube.com/generate_204"),
    ("bilibili", "Bilibili", "https://api.bilibili.com/x/web-interface/nav"),
    ("soundcloud", "SoundCloud", "https://soundcloud.com"),
    ("telegram", "Telegram", "https://api.telegram.org"),
]

# 路由短期熔断参数：某路由连续失败 >= 2 次时，在 120 秒内自动把另一条健康路由排在前面
CIRCUIT_FAIL_THRESHOLD = 2
CIRCUIT_COOLDOWN_SECONDS = 120.0


@dataclass
class TrackItem:
    source: str  # "yt" | "bili" | "sc"
    track_id: str
    url: str
    title: str
    artist: str
    duration: int  # seconds

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source)

    @property
    def safe_cache_key(self) -> str:
        cleaned = SAFE_ID_RE.sub("", self.track_id)[:40] or "track"
        return f"{self.source}_{cleaned}"


class TrackRegistry:
    """短令牌注册表：把跨平台 TrackItem 映射为短 callback token，规避 Telegram 64 字节限制。"""

    def __init__(self, max_items: int = 1000, ttl_seconds: float = 3600.0) -> None:
        self._max_items = max_items
        self._ttl_seconds = ttl_seconds
        self._store: OrderedDict[str, tuple[float, TrackItem]] = OrderedDict()

    def register(self, item: TrackItem) -> str:
        self._prune()
        token = secrets.token_urlsafe(8)
        self._store[token] = (time.time(), item)
        while len(self._store) > self._max_items:
            self._store.popitem(last=False)
        return token

    def get(self, token: str) -> TrackItem | None:
        self._prune()
        entry = self._store.get(token)
        if not entry:
            return None
        return entry[1]

    def _prune(self) -> None:
        now = time.time()
        expired = [k for k, (ts, _) in self._store.items() if now - ts > self._ttl_seconds]
        for k in expired:
            self._store.pop(k, None)


track_registry = TrackRegistry()


class RouteHealthTracker:
    """跟踪直连/代理路由的近期失败状态，用于自动回退优化与面板展示。"""

    def __init__(self) -> None:
        self._failures: dict[str, int] = {"proxy": 0, "direct": 0}
        self._last_fail_ts: dict[str, float] = {"proxy": 0.0, "direct": 0.0}
        self.last_check_summary: str = "尚未检测"
        self.last_check_ts: float = 0.0

    def record_success(self, route: str) -> None:
        self._failures[route] = 0

    def record_failure(self, route: str) -> None:
        self._failures[route] = self._failures.get(route, 0) + 1
        self._last_fail_ts[route] = time.time()

    def is_degraded(self, route: str) -> bool:
        fails = self._failures.get(route, 0)
        if fails < CIRCUIT_FAIL_THRESHOLD:
            return False
        if time.time() - self._last_fail_ts.get(route, 0.0) > CIRCUIT_COOLDOWN_SECONDS:
            self._failures[route] = 0
            return False
        return True

    def reset(self) -> None:
        self._failures = {"proxy": 0, "direct": 0}
        self._last_fail_ts = {"proxy": 0.0, "direct": 0.0}


route_health = RouteHealthTracker()


def format_duration(seconds: int | float | None) -> str:
    total = int(seconds or 0)
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def parse_duration_str(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    if isinstance(raw, str) and ":" in raw:
        parts = raw.strip().split(":")
        try:
            nums = [int(p) for p in parts]
            total = 0
            for n in nums:
                total = total * 60 + n
            return max(0, total)
        except ValueError:
            return 0
    return 0


def parse_source_query(raw_query: str) -> tuple[str | None, str]:
    """解析可选的平台前缀（如 `bili:稻香` / `sc:faded` / `yt:稻香`）。"""
    text = raw_query.strip()
    for sep in (":", "："):
        if sep in text:
            prefix, rest = text.split(sep, 1)
            key = SOURCE_ALIASES.get(prefix.strip().lower())
            if key and rest.strip():
                return key, rest.strip()
    return None, text


def get_route_candidates() -> list[tuple[str, str | None]]:
    """根据当前路由模式与代理健康状况生成尝试顺序。"""
    mode = runtime_config.route_mode
    proxy = runtime_config.proxy_url

    if mode == "direct_only":
        return [("direct", None)]

    if mode == "proxy_only":
        if not proxy:
            raise RuntimeError("当前为「仅代理」模式，但尚未配置代理地址。请在 /admin 中设置代理或切换路由模式。")
        return [("proxy", proxy)]

    if not proxy:
        return [("direct", None)]

    if mode == "direct_first":
        routes = [("direct", None), ("proxy", proxy)]
    else:
        routes = [("proxy", proxy), ("direct", None)]

    # 自动回退模式下：若首选路由处于短期熔断状态且备用路由健康，则临时对调优先级
    first_name, second_name = routes[0][0], routes[1][0]
    if route_health.is_degraded(first_name) and not route_health.is_degraded(second_name):
        routes = [routes[1], routes[0]]

    return routes


def _run_with_route_fallback(
    action_label: str,
    fn: Callable[[str | None], T],
) -> tuple[T, str, list[str]]:
    """按路由候选顺序执行操作，失败时自动回退到下一条路由。"""
    candidates = get_route_candidates()
    notes: list[str] = []
    last_error: Exception | None = None

    for idx, (route_name, proxy_url) in enumerate(candidates):
        try:
            result = fn(proxy_url)
            route_health.record_success(route_name)
            return result, route_name, notes
        except Exception as exc:
            last_error = exc
            route_health.record_failure(route_name)
            err_clean = sanitize_error(exc)
            logger.warning("%s 通过 [%s] 失败: %s", action_label, route_name, err_clean)
            if idx + 1 < len(candidates):
                next_name = candidates[idx + 1][0]
                notes.append(f"{ROUTE_LABELS[route_name]}失败，已回退至{ROUTE_LABELS[next_name]}")

    raise RuntimeError(sanitize_error(last_error or "所有可用路由均失败"))


# --- 连通性检测 ---
async def _probe_one_target(
    url: str,
    proxy: str | None,
    timeout: float = 6.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            headers=BROWSER_HEADERS,
            timeout=timeout,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url)
            ms = int((time.perf_counter() - t0) * 1000)
            ok = resp.status_code < 500
            return {"ok": ok, "status": resp.status_code, "ms": ms, "error": None}
    except Exception as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "status": None,
            "ms": ms,
            "error": f"{type(exc).__name__}: {sanitize_error(exc)[:80]}",
        }


async def probe_route(proxy: str | None, timeout: float = 6.0) -> dict[str, dict[str, Any]]:
    tasks = [
        _probe_one_target(url, proxy, timeout=timeout)
        for _, _, url in CONNECTIVITY_TARGETS
    ]
    results = await asyncio.gather(*tasks)
    return {
        CONNECTIVITY_TARGETS[i][0]: results[i]
        for i in range(len(CONNECTIVITY_TARGETS))
    }


async def run_connectivity_check() -> dict[str, Any]:
    """并发检测本机直连与当前代理的各平台连通性，并刷新路由健康记忆。"""
    route_health.reset()
    proxy = runtime_config.proxy_url

    coros = [probe_route(None)]
    if proxy:
        coros.append(probe_route(proxy))
    res = await asyncio.gather(*coros)

    direct_res = res[0]
    proxy_res = res[1] if proxy else None

    # 根据探测结果更新摘要
    d_ok = sum(1 for v in direct_res.values() if v["ok"])
    summary_parts = [f"直连 {d_ok}/{len(CONNECTIVITY_TARGETS)}"]
    if proxy_res is not None:
        p_ok = sum(1 for v in proxy_res.values() if v["ok"])
        summary_parts.append(f"代理 {p_ok}/{len(CONNECTIVITY_TARGETS)}")
    else:
        summary_parts.append("代理 未配置")

    route_health.last_check_summary = " | ".join(summary_parts)
    route_health.last_check_ts = time.time()

    return {
        "direct": direct_res,
        "proxy": proxy_res,
        "proxy_masked": mask_proxy_url(proxy),
    }


def format_connectivity_report(report: dict[str, Any]) -> str:
    """将连通性检测结果格式化为 HTML 文本。"""
    lines = ["🩺 <b>网络连通性检测结果</b>\n"]

    def _fmt_section(title: str, data: dict[str, dict[str, Any]] | None) -> None:
        lines.append(f"<b>{html.escape(title)}</b>")
        if data is None:
            lines.append("  ⚪ 未配置代理\n")
            return
        for key, label, _ in CONNECTIVITY_TARGETS:
            item = data[key]
            if item["ok"]:
                lines.append(f"  🟢 {label}: <code>{item['ms']} ms</code> (HTTP {item['status']})")
            else:
                lines.append(f"  🔴 {label}: 不可达 ({html.escape(item['error'] or 'timeout')})")
        lines.append("")

    _fmt_section("🌐 本机直连", report["direct"])
    _fmt_section(f"🛰 当前代理 ({report['proxy_masked']})", report["proxy"])
    lines.append(f"🔀 当前路由策略：<code>{html.escape(runtime_config.route_mode_label())}</code>")
    return "\n".join(lines)


# --- 各平台搜索实现 ---
def _base_ydl_opts(proxy: str | None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
    }
    if proxy:
        opts["proxy"] = proxy
    return opts


def _search_youtube(query: str, limit: int, proxy: str | None) -> list[TrackItem]:
    opts = {**_base_ydl_opts(proxy), "extract_flat": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        res = ydl.extract_info(f"ytsearch{limit}:{query} music", download=False) or {}
        entries = res.get("entries") or []

    tracks: list[TrackItem] = []
    for item in entries:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        vid = str(item["id"])
        tracks.append(
            TrackItem(
                source="yt",
                track_id=vid,
                url=f"https://www.youtube.com/watch?v={vid}",
                title=str(item.get("title") or "Unknown Title"),
                artist=str(item.get("channel") or item.get("uploader") or "YouTube"),
                duration=parse_duration_str(item.get("duration")),
            )
        )
    return tracks


def _search_bilibili(query: str, limit: int, proxy: str | None) -> list[TrackItem]:
    """使用标准浏览器会话先获取 buvid3 Cookie，再调用 Bilibili 搜索接口避免 412 风控。"""
    headers = {**BROWSER_HEADERS, "Referer": "https://www.bilibili.com/"}
    with httpx.Client(
        proxy=proxy,
        headers=headers,
        timeout=12.0,
        follow_redirects=True,
    ) as client:
        client.get("https://www.bilibili.com/")
        resp = client.get(
            "https://api.bilibili.com/x/web-interface/search/type",
            params={
                "search_type": "video",
                "keyword": query,
                "page": 1,
                "page_size": max(limit, 5),
            },
        )
        resp.raise_for_status()
        payload = resp.json()

    if payload.get("code") != 0:
        raise RuntimeError(f"Bilibili 搜索返回异常 code={payload.get('code')}")

    items = (payload.get("data") or {}).get("result") or []
    tracks: list[TrackItem] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        bvid = item.get("bvid")
        if not bvid:
            continue
        raw_title = HTML_TAG_RE.sub("", str(item.get("title") or ""))
        title = html.unescape(raw_title).strip() or "Unknown Title"
        tracks.append(
            TrackItem(
                source="bili",
                track_id=str(bvid),
                url=f"https://www.bilibili.com/video/{bvid}",
                title=title,
                artist=str(item.get("author") or "Bilibili"),
                duration=parse_duration_str(item.get("duration")),
            )
        )
        if len(tracks) >= limit:
            break
    return tracks


def _search_soundcloud(query: str, limit: int, proxy: str | None) -> list[TrackItem]:
    opts = {**_base_ydl_opts(proxy), "extract_flat": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        res = ydl.extract_info(f"scsearch{limit}:{query}", download=False) or {}
        entries = res.get("entries") or []

    tracks: list[TrackItem] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        url = item.get("webpage_url") or item.get("url")
        tid = item.get("id")
        if not url or not tid:
            continue
        tracks.append(
            TrackItem(
                source="sc",
                track_id=str(tid),
                url=str(url),
                title=str(item.get("title") or "Unknown Title"),
                artist=str(item.get("uploader") or "SoundCloud"),
                duration=parse_duration_str(item.get("duration")),
            )
        )
    return tracks


_SOURCE_SEARCH_FUNCS: dict[str, Callable[[str, int, str | None], list[TrackItem]]] = {
    "yt": _search_youtube,
    "bili": _search_bilibili,
    "sc": _search_soundcloud,
}


def search_music(
    raw_query: str,
    limit: int = 5,
) -> tuple[list[TrackItem], str, str, list[str]]:
    """
    多平台 + 多路由自动回退搜索。
    返回: (tracks, used_source, used_route, fallback_notes)
    """
    explicit_source, clean_query = parse_source_query(raw_query)
    if not clean_query:
        raise ValueError("歌曲名称不能为空。")

    sources_to_try = [explicit_source] if explicit_source else list(runtime_config.source_order)
    all_notes: list[str] = []
    last_err: str | None = None

    for idx, source in enumerate(sources_to_try):
        search_fn = _SOURCE_SEARCH_FUNCS[source]
        try:
            tracks, used_route, route_notes = _run_with_route_fallback(
                f"搜索[{source}]",
                lambda proxy, fn=search_fn: fn(clean_query, limit, proxy),
            )
            all_notes.extend(route_notes)
            if tracks:
                return tracks, source, used_route, all_notes
            last_err = f"{SOURCE_LABELS[source]} 未找到匹配曲目"
        except Exception as exc:
            last_err = f"{SOURCE_LABELS[source]} 异常：{sanitize_error(exc)}"
            logger.warning("平台 [%s] 搜索失败: %s", source, last_err)

        if idx + 1 < len(sources_to_try):
            next_src = sources_to_try[idx + 1]
            all_notes.append(f"{SOURCE_LABELS[source]} 不可用，已切换备用源 {SOURCE_LABELS[next_src]}")

    if last_err:
        raise RuntimeError(last_err)
    return [], sources_to_try[0], "direct", all_notes


# --- 缓存查找与下载（带路由回退） ---
def find_cached_audio(cache_key: str, directory: str) -> str | None:
    if not os.path.isdir(directory):
        return None
    marker = f"_{cache_key}"
    for filename in os.listdir(directory):
        filepath = os.path.join(directory, filename)
        if not os.path.isfile(filepath):
            continue
        stem, ext = os.path.splitext(filename)
        if ext.lower() in TEMP_EXTENSIONS:
            continue
        if stem.endswith(marker) and os.path.getsize(filepath) > 0:
            try:
                os.utime(filepath, None)
            except OSError:
                pass
            return filepath
    return None


def clean_audio_title(filename: str, cache_key: str) -> str:
    stem = os.path.splitext(filename)[0]
    suffix = f"_{cache_key}"
    if stem.endswith(suffix):
        stem = stem[: -len(suffix)]
    return stem or filename


def _download_via_ytdlp(track: TrackItem, output_dir: str, proxy: str | None) -> dict[str, Any]:
    cache_key = track.safe_cache_key
    ydl_opts = {
        **_base_ydl_opts(proxy),
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
        "outtmpl": os.path.join(output_dir, f"%(title).60B_{cache_key}.%(ext)s"),
        "noplaylist": True,
        "http_chunk_size": 1048576,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(track.url, download=True)
        if not info:
            raise RuntimeError("未能获取音频元数据。")

        filepath = None
        requested = info.get("requested_downloads") or []
        if requested and isinstance(requested[0], dict):
            filepath = requested[0].get("filepath")
        if not filepath:
            filepath = ydl.prepare_filename(info)

        if not os.path.isfile(filepath):
            fallback = find_cached_audio(cache_key, output_dir)
            if fallback:
                filepath = fallback
            else:
                raise FileNotFoundError("下载完成但未找到本地音频文件。")

        return {
            "filepath": filepath,
            "title": track.title or info.get("track") or info.get("title") or clean_audio_title(os.path.basename(filepath), cache_key),
            "performer": track.artist or info.get("artist") or info.get("uploader") or info.get("channel"),
            "duration": track.duration or (int(info["duration"]) if info.get("duration") else None),
            "from_cache": False,
            "source": track.source,
        }


def download_track(
    track: TrackItem,
    output_dir: str,
    use_cache: bool = True,
) -> dict[str, Any]:
    """下载音频（优先命中缓存，否则按路由策略自动回退下载）。"""
    os.makedirs(output_dir, exist_ok=True)
    cache_key = track.safe_cache_key

    if use_cache:
        cached = find_cached_audio(cache_key, output_dir)
        if cached:
            return {
                "filepath": cached,
                "title": track.title or clean_audio_title(os.path.basename(cached), cache_key),
                "performer": track.artist or None,
                "duration": track.duration or None,
                "from_cache": True,
                "source": track.source,
                "route": "cache",
                "fallback_notes": [],
            }

    result, used_route, route_notes = _run_with_route_fallback(
        f"下载[{track.source}:{track.track_id}]",
        lambda proxy: _download_via_ytdlp(track, output_dir, proxy),
    )
    result["route"] = used_route
    result["fallback_notes"] = route_notes
    return result
