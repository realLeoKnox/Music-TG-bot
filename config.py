import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent

ROUTE_MODES = {
    "proxy_first": "代理优先 → 自动回退直连",
    "direct_first": "直连优先 → 自动回退代理",
    "proxy_only": "仅代理",
    "direct_only": "仅本机直连",
}

TEXT_TRIGGER_MODES = {
    "search": "搜索列表（选歌与切源）",
    "music": "一键直达（直接发送）",
}

SOURCE_LABELS = {
    "yt": "YouTube",
    "bili": "Bilibili",
    "sc": "SoundCloud",
}

SOURCE_PRESETS: list[tuple[str, list[str]]] = [
    ("YT → B站 → SC", ["yt", "bili", "sc"]),
    ("B站 → YT → SC", ["bili", "yt", "sc"]),
    ("YT → SC → B站", ["yt", "sc", "bili"]),
]

DEFAULT_SOURCE_ORDER = ["yt", "bili", "sc"]
PROXY_CRED_RE = re.compile(r"([a-zA-Z0-9+.-]+://)([^/\s@]+)@")
ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h", "socks4"}


def _clean_env_value(raw: str) -> str:
    """规范化环境变量值，兼容 docker --env-file 传入的引号或行内注释。"""
    value = raw.strip()
    if value and value[0] in ("'", '"'):
        quote = value[0]
        end_idx = value.find(quote, 1)
        if end_idx != -1:
            return value[1:end_idx]
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def _get_env(key: str, default: str = "") -> str:
    raw = os.getenv(key)
    if raw is None:
        return default
    return _clean_env_value(raw)


def load_dotenv_file(env_path: Path) -> None:
    """从 .env 文件加载环境变量（不覆盖系统已有环境变量，兼容引号与行内注释）。"""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            os.environ.setdefault(key, _clean_env_value(value))


load_dotenv_file(BASE_DIR / ".env")

BOT_TOKEN = _get_env("BOT_TOKEN")
_ADMIN_ID_RAW = _get_env("ADMIN_USER_ID")
ADMIN_USER_ID: int | None = int(_ADMIN_ID_RAW) if _ADMIN_ID_RAW.lstrip("-").isdigit() else None
TG_API_PROXY = _get_env("TG_API_PROXY") or None

CACHE_DIR = _get_env("CACHE_DIR", str(BASE_DIR / "cache"))
PERSISTENT_DIR = _get_env("PERSISTENT_DIR", str(BASE_DIR / "storage" / "music"))
ALLOWED_USERS_FILE = Path(
    _get_env("ALLOWED_USERS_FILE", str(BASE_DIR / "allowed_users.json"))
)
RUNTIME_CONFIG_FILE = Path(
    _get_env("RUNTIME_CONFIG_FILE", str(BASE_DIR / "runtime_config.json"))
)
REQUIRE_AUTH_FOR_ALL = _get_env("REQUIRE_AUTH_FOR_ALL", "false").lower() in {
    "1",
    "true",
    "yes",
    "on",
}

CACHE_TTL_SECONDS = 24 * 3600
TG_MAX_UPLOAD_MB = 49.5

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(PERSISTENT_DIR, exist_ok=True)


def validate_proxy_url(url: str) -> str:
    """校验并规范化代理 URL（支持 socks5/socks5h/socks4/http/https）。"""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("代理地址不能为空。")
    if "://" not in cleaned:
        cleaned = f"socks5://{cleaned}"
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(f"不支持的代理协议：{parsed.scheme}，请使用 socks5/http/https。")
    if not parsed.hostname or not parsed.port:
        raise ValueError("代理地址格式无效，示例：socks5://127.0.0.1:31000 或 socks5://user:pass@host:port")
    return cleaned


def mask_proxy_url(url: str | None) -> str:
    """脱敏显示代理 URL（隐藏认证凭据，仅保留协议与 host:port）。"""
    if not url:
        return "未配置"
    try:
        parsed = urlparse(url)
        auth = "***@" if (parsed.username or parsed.password) else ""
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{auth}{host}{port}"
    except Exception:
        return PROXY_CRED_RE.sub(r"\1***@", url)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class RuntimeConfig:
    """支持在 Bot 运行期间热修改并持久化的配置（代理、路由模式、源优先级）。"""

    def __init__(self) -> None:
        env_proxy = _get_env("YTDLP_PROXY") or None
        env_mode = _get_env("ROUTE_MODE").lower()
        if env_mode not in ROUTE_MODES:
            env_mode = "proxy_first" if env_proxy else "direct_first"

        env_sources_raw = _get_env("SOURCE_ORDER")
        env_sources = [
            s.strip().lower()
            for s in env_sources_raw.split(",")
            if s.strip().lower() in SOURCE_LABELS
        ] or list(DEFAULT_SOURCE_ORDER)

        env_trigger = _get_env("TEXT_TRIGGER_MODE", "search").lower()
        if env_trigger not in TEXT_TRIGGER_MODES:
            env_trigger = "search"

        self.proxy_url: str | None = env_proxy
        self.route_mode: str = env_mode
        self.source_order: list[str] = env_sources
        self.text_trigger_mode: str = env_trigger
        self._load_persisted()

    def _load_persisted(self) -> None:
        if not RUNTIME_CONFIG_FILE.is_file():
            return
        try:
            data = json.loads(RUNTIME_CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if "proxy_url" in data:
            val = data["proxy_url"]
            self.proxy_url = val.strip() if isinstance(val, str) and val.strip() else None
        if data.get("route_mode") in ROUTE_MODES:
            self.route_mode = data["route_mode"]
        if isinstance(data.get("source_order"), list):
            cleaned = [s for s in data["source_order"] if s in SOURCE_LABELS]
            for s in DEFAULT_SOURCE_ORDER:
                if s not in cleaned:
                    cleaned.append(s)
            if cleaned:
                self.source_order = cleaned
        if data.get("text_trigger_mode") in TEXT_TRIGGER_MODES:
            self.text_trigger_mode = data["text_trigger_mode"]

    def save(self) -> None:
        _atomic_write_json(
            RUNTIME_CONFIG_FILE,
            {
                "proxy_url": self.proxy_url,
                "route_mode": self.route_mode,
                "source_order": self.source_order,
                "text_trigger_mode": self.text_trigger_mode,
            },
        )

    def set_proxy(self, url: str | None) -> str | None:
        self.proxy_url = validate_proxy_url(url) if url else None
        self.save()
        return self.proxy_url

    def set_route_mode(self, mode: str) -> str:
        if mode not in ROUTE_MODES:
            raise ValueError(f"无效的路由模式：{mode}")
        self.route_mode = mode
        self.save()
        return self.route_mode

    def set_source_order(self, order: list[str]) -> list[str]:
        cleaned = [s for s in order if s in SOURCE_LABELS]
        if not cleaned:
            raise ValueError("至少需要一个有效平台源。")
        for s in DEFAULT_SOURCE_ORDER:
            if s not in cleaned:
                cleaned.append(s)
        self.source_order = cleaned
        self.save()
        return self.source_order

    def set_text_trigger_mode(self, mode: str) -> str:
        if mode not in TEXT_TRIGGER_MODES:
            raise ValueError(f"无效的文本触发模式：{mode}")
        self.text_trigger_mode = mode
        self.save()
        return self.text_trigger_mode

    def masked_proxy(self) -> str:
        return mask_proxy_url(self.proxy_url)

    def route_mode_label(self) -> str:
        return ROUTE_MODES.get(self.route_mode, self.route_mode)

    def text_trigger_mode_label(self) -> str:
        return TEXT_TRIGGER_MODES.get(self.text_trigger_mode, self.text_trigger_mode)


runtime_config = RuntimeConfig()


def load_allowed_users(admin_id: int | None) -> set[int]:
    users: set[int] = set()
    if ALLOWED_USERS_FILE.is_file():
        try:
            data = json.loads(ALLOWED_USERS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, int):
                        users.add(item)
        except Exception:
            pass
    if admin_id is not None:
        users.add(admin_id)
    return users


def save_allowed_users(users: set[int]) -> None:
    _atomic_write_json(ALLOWED_USERS_FILE, sorted(users))


def sanitize_error(err: Exception | str) -> str:
    """脱敏异常文本，防止代理账号密码或 Bot Token 泄露到聊天或日志。"""
    text = str(err)
    if runtime_config.proxy_url:
        text = text.replace(runtime_config.proxy_url, "[PROXY]")
    env_proxy = os.getenv("YTDLP_PROXY", "").strip()
    if env_proxy:
        text = text.replace(env_proxy, "[PROXY]")
    if BOT_TOKEN:
        text = text.replace(BOT_TOKEN, "[BOT_TOKEN]")
    text = PROXY_CRED_RE.sub(r"\1***@", text)
    return text


def validate_startup_config() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("缺少 BOT_TOKEN，请在 .env 或环境变量中配置。")
    if ADMIN_USER_ID is None:
        raise RuntimeError("缺少合法的整数 ADMIN_USER_ID，请在 .env 或环境变量中配置。")
