from __future__ import annotations

import os
from datetime import timedelta, timezone
from typing import Any

VN_TZ = timezone(timedelta(hours=7))

GAME_KIND = os.environ.get("GAME_KIND", "lc79").strip().lower()
if GAME_KIND not in ("lc79", "betvip"):
    GAME_KIND = "lc79"
IS_BETVIP = (GAME_KIND == "betvip")
BOT_BRAND = "BETVIP" if IS_BETVIP else "LC79"

BOT_TOKEN = (
    (os.environ.get("BETVIP_TOKEN") or "") if IS_BETVIP
    else (os.environ.get("LC79_TOKEN") or os.environ.get("TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "")
).strip()
LC79_BOT_USERNAME = os.environ.get("LC79_BOT_USERNAME", "").strip().lstrip("@")
TG_API_ID = int((os.environ.get("API_ID") or os.environ.get("TG_API_ID", "0")).strip() or "0")
TG_API_HASH = (os.environ.get("API_HASH") or os.environ.get("TG_API_HASH", "")).strip()
ALLOWED_IDS_RAW = os.environ.get("ALLOWED_TELEGRAM_IDS", "").strip()
ALLOWED_TELEGRAM_IDS: set[int] = {
    int(x.strip()) for x in ALLOWED_IDS_RAW.split(",") if x.strip().lstrip("-").isdigit()
}
POLL_TIMEOUT = max(10, min(int(os.environ.get("TG_POLL_TIMEOUT", "30")), 50))

VIP_IDS_RAW = os.environ.get("VIP_TELEGRAM_IDS", "").strip()
VIP_TELEGRAM_IDS: set[int] = {
    int(x.strip()) for x in VIP_IDS_RAW.split(",") if x.strip().lstrip("-").isdigit()
}
ADMIN_IDS_RAW = (os.environ.get("ADMIN") or os.environ.get("ADMIN_TELEGRAM_IDS", "")).strip()
ADMIN_TELEGRAM_IDS: set[int] = {
    int(x.strip()) for x in ADMIN_IDS_RAW.split(",") if x.strip().lstrip("-").isdigit()
}

# Dynamic Admin username lookup by numeric ADMIN Telegram ID (auto-updates if admin changes username)
_ADMIN_USERNAME_CACHE: dict[str, Any] = {"value": "", "ts": 0.0}
_ADMIN_USERNAME_TTL = 600.0


def set_admin_username(username: str) -> None:
    u = str(username or "").strip().lstrip("@")
    if u:
        _ADMIN_USERNAME_CACHE["value"] = f"@{u}"
        _ADMIN_USERNAME_CACHE["ts"] = __import__("time").time()


def get_primary_admin_id() -> int | None:
    for raw in ADMIN_IDS_RAW.split(","):
        raw = raw.strip()
        if raw.lstrip("-").isdigit():
            return int(raw)
    return min(ADMIN_TELEGRAM_IDS) if ADMIN_TELEGRAM_IDS else None


def get_admin_username(force_refresh: bool = False) -> str:
    import json as _json
    import time as _time
    import urllib.request as _req

    now = _time.time()
    cached = str(_ADMIN_USERNAME_CACHE.get("value") or "")
    if not force_refresh and cached and (now - float(_ADMIN_USERNAME_CACHE.get("ts") or 0.0)) < _ADMIN_USERNAME_TTL:
        return cached

    admin_id = get_primary_admin_id()
    token = (os.environ.get("TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if admin_id and token:
        try:
            url = f"https://api.telegram.org/bot{token}/getChat?chat_id={admin_id}"
            with _req.urlopen(url, timeout=4) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok"):
                res = data.get("result") or {}
                uname = str(res.get("username") or "").strip().lstrip("@")
                if uname:
                    _ADMIN_USERNAME_CACHE["value"] = f"@{uname}"
                    _ADMIN_USERNAME_CACHE["ts"] = now
                    return _ADMIN_USERNAME_CACHE["value"]
                fname = str(res.get("first_name") or "").strip()
                if fname:
                    _ADMIN_USERNAME_CACHE["value"] = fname
                    _ADMIN_USERNAME_CACHE["ts"] = now
                    return fname
        except Exception:
            pass

    if cached:
        return cached
    return f"ID:{admin_id}" if admin_id else "Admin"

GIF_COOLDOWN_ROUNDS = max(1, int(os.environ.get("GIF_COOLDOWN_ROUNDS", "3")))
WELCOME_REPEAT_INTERVAL = max(60, int(os.environ.get("WELCOME_REPEAT_INTERVAL", "18000")))

if IS_BETVIP:
    DATA_DIR = os.environ.get("BETVIP_DATA_DIR") or os.environ.get("LC79_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    DB_PATH = os.environ.get("BETVIP_DB_PATH") or os.path.join(DATA_DIR, "betvip_bot.sqlite3")
    CREDENTIAL_KEY = (os.environ.get("BETVIP_CREDENTIAL_KEY") or os.environ.get("LC79_CREDENTIAL_KEY", "")).strip()
else:
    DATA_DIR = os.environ.get("LC79_DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    DB_PATH = os.environ.get("LC79_DB_PATH", os.path.join(DATA_DIR, "lc79_bot.sqlite3"))
    CREDENTIAL_KEY = os.environ.get("LC79_CREDENTIAL_KEY", "").strip()

if IS_BETVIP:
    LC79_ORIGIN = os.environ.get("BETVIP_ORIGIN", "https://play.betvip01.skin").rstrip("/")
    LC79_LOGIN_URL = os.environ.get("BETVIP_LOGIN_URL", "https://apifo88.macminim6.online/api")
    BETVIP_PORTAL_API = os.environ.get("BETVIP_PORTAL_API_URL", "https://papi.macminim6.online")
    LC79_WLB = os.environ.get("BETVIP_WLB_URL", "https://wlb.macminim6.online")
    LC79_GAMEAPI = os.environ.get("BETVIP_GAMEAPI_URL", "https://gameapi.macminim6.online")
    LC79_WSSLOT = os.environ.get("BETVIP_WSSLOT_URL", "https://wsslot.macminim6.online")
else:
    LC79_ORIGIN = os.environ.get("LC79_ORIGIN", "https://play.lc79.bet").rstrip("/")
    LC79_LOGIN_URL = os.environ.get("LC79_LOGIN_URL", "https://apifo88daigia.tele68.com/api")
    LC79_WLB = os.environ.get("LC79_WLB_URL", "https://wlb.tele68.com")
    LC79_GAMEAPI = os.environ.get("LC79_GAMEAPI_URL", "https://gameapi.tele68.com")
    LC79_WSSLOT = os.environ.get("LC79_WSSLOT_URL", "https://wsslot.tele68.com")

LC79_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.7.8 Mobile/15E148 Safari/604.1"
    ),
    "Origin": LC79_ORIGIN,
    "Referer": LC79_ORIGIN + "/",
}

ACCOUNT_URL = LC79_WLB + "/v1/minigame/user/detail-info"
PROFILE_BALANCE_URL = LC79_GAMEAPI + "/v1/profile/balance"
JACKPOT_REST_URL = LC79_GAMEAPI + "/v1/top-jack-pot/data-update"
CHANGE_PASSWORD_URL = LC79_WLB + "/v1/minigame/user/change-password"
SECURITY_INFO_URL = LC79_WLB + "/v1/minigame/user/security-info"
REGISTER_BANK_URL = LC79_GAMEAPI + "/v1/xmnh/register"
TELEGRAM_LINK_VERIFY_URL = LC79_GAMEAPI + "/v1/telegram-link/verify-code"
SECURITY_CHANGE_PRIORITY_URL = LC79_GAMEAPI + "/v1/security/change-priority"
OTP_TELEGRAM_BOT_URL = (
    os.environ.get("BETVIP_OTP_BOT_URL", "") if IS_BETVIP
    else os.environ.get("LC79_OTP_BOT_URL", "https://t.me/otp_laucuagame_bot")
).strip()

CASH_IN_BANK_URL = LC79_GAMEAPI + "/v1/payment-app/cash-in/bank"
CASH_OUT_BANK_URL = LC79_GAMEAPI + "/v1/payment-app/cash-out/bank"
WALLET_USED_URL = LC79_GAMEAPI + "/v1/payment-app/wallet-used"
OTP_CASH_OUT_URL = LC79_GAMEAPI + "/v1/payment-app/otp-cash-out"
LIST_BANK_CASHOUT_URL = LC79_WLB + "/v1/lobby/payment-info/list-bank/cashout"
PAYMENT_CONFIG_URL = LC79_WLB + "/v1/lobby/payment-info/configuration"

MIN_DEPOSIT_BANK = 50_000 if IS_BETVIP else 20_000
MAX_DEPOSIT_BANK = 300_000_000
MIN_WITHDRAW_BANK = 200_000
MAX_WITHDRAW_BANK = 101_000_000

if IS_BETVIP:
    TABLES = {
        "md5": {
            "key": "txmd5",
            "kind": "tx",
            "label": "TÀI XỈU MD5",
            "short": "MD5",
            "icon": "🔐",
            "duration_ms": 31000,
            "bet_delay_sec": 5,
            "has_md5": True,
            "history": os.environ.get("BETVIP_MD5_HISTORY_API_URL", "https://wtxmd52.macminim6.online/v1/txmd5/sessions"),
            "fallback": os.environ.get("BETVIP_MD5_HISTORY_API_FALLBACK", ""),
            "ws_url": os.environ.get("BETVIP_MD5_WS_URL", "https://wtxmd52.macminim6.online"),
            "ws_path": os.environ.get("BETVIP_MD5_WS_PATH", "txmd5/"),
            "namespace": os.environ.get("BETVIP_MD5_WS_NAMESPACE", "/txmd5"),
            "origin": os.environ.get("BETVIP_MD5_WS_ORIGIN", "https://play.betvip01.skin"),
        },
        "tx": {
            "key": "tx",
            "kind": "tx",
            "label": "BÀN HŨ",
            "short": "HŨ",
            "icon": "🏺",
            "duration_ms": 70000,
            "bet_delay_sec": 20,
            "has_md5": False,
            "history": os.environ.get("BETVIP_TX_HISTORY_API_URL", "https://wtx.macminim6.online/v1/tx/sessions"),
            "fallback": os.environ.get("BETVIP_TX_HISTORY_API_FALLBACK", ""),
            "ws_url": os.environ.get("BETVIP_TX_WS_URL", "https://wtx.macminim6.online"),
            "ws_path": os.environ.get("BETVIP_TX_WS_PATH", "tx/"),
            "namespace": os.environ.get("BETVIP_TX_WS_NAMESPACE", "/tx"),
            "origin": os.environ.get("BETVIP_TX_WS_ORIGIN", "https://play.betvip01.skin"),
        },
    }
else:
    TABLES = {
        "md5": {
            "key": "txmd5",
            "kind": "tx",
            "label": "TÀI XỈU MD5",
            "short": "MD5",
            "icon": "🔐",
            "duration_ms": 50000,
            "bet_delay_sec": 10,
            "has_md5": True,
            "history": os.environ.get("LC79_MD5_HISTORY_API_URL", "https://wtxmd52.tele68.com/v1/txmd5/sessions"),
            "fallback": os.environ.get("LC79_MD5_HISTORY_API_FALLBACK", ""),
            "ws_url": os.environ.get("LC79_MD5_WS_URL", "wss://wtxmd52.tele68.com"),
            "ws_path": os.environ.get("LC79_MD5_WS_PATH", "txmd5/"),
            "namespace": os.environ.get("LC79_MD5_WS_NAMESPACE", "/txmd5"),
            "origin": os.environ.get("LC79_MD5_WS_ORIGIN", "https://lc79b.bet"),
        },
        "tx": {
            "key": "tx",
            "kind": "tx",
            "label": "BÀN HŨ",
            "short": "HŨ",
            "icon": "🏺",
            "duration_ms": 70000,
            "bet_delay_sec": 20,
            "has_md5": False,
            "history": os.environ.get("LC79_TX_HISTORY_API_URL", "https://wtx.tele68.com/v1/tx/sessions"),
            "fallback": os.environ.get("LC79_TX_HISTORY_API_FALLBACK", ""),
            "ws_url": os.environ.get("LC79_TX_WS_URL", "wss://wtx.tele68.com"),
            "ws_path": os.environ.get("LC79_TX_WS_PATH", "tx/"),
            "namespace": os.environ.get("LC79_TX_WS_NAMESPACE", "/tx"),
            "origin": os.environ.get("LC79_TX_WS_ORIGIN", "https://lc79c.vin"),
        },
    }

DEFAULT_TABLE = "md5"
MAX_HISTORY = max(120, min(int(os.environ.get("LC79_MAX_HISTORY", "2000")), 15000))
SYNC_INTERVAL = max(6, int(os.environ.get("LC79_SYNC_INTERVAL", "12")))
BALANCE_SYNC_INTERVAL = max(2, int(os.environ.get("LC79_BALANCE_SYNC_INTERVAL", "3")))

WIN_NET_RATE = 0.98
LOSE_RATE = 1.0

TAI, XIU = "TAI", "XIU"

DEFAULT_BASE_BET = 1000

PLAY_MODES = {
    "ai": {
        "label": "Cược cố định theo mức gốc",
        "short": "AI",
        "desc": "Đánh cố định đúng mức cược gốc đã cài",
    },
    "flat": {
        "label": "⚖️ Cược đều theo mức đã cài",
        "short": "Cược đều",
        "desc": "Cược đúng mức vốn gốc đã cài mỗi phiên, dễ kiểm soát",
    },
}
DEFAULT_PLAY_MODE = "flat"


def normalize_play_mode(raw: str | None) -> str:
    return "flat"


DEPOSIT_PRESETS = [50_000, 100_000, 200_000, 500_000, 1_000_000, 2_000_000]
WITHDRAW_PRESETS = [200_000, 500_000, 1_000_000, 2_000_000, 5_000_000, 10_000_000]
BET_PRESETS = [1_000, 5_000, 10_000, 20_000, 50_000, 100_000, 500_000]

CARD_EDIT_MIN_INTERVAL = 1.2
QR_CACHE_MIN_REMAINING = 45

# Optional Telegram Bot API 9.4+ custom emoji icon IDs for inline buttons
# (upload vector/SVG icons from lc79_svg_icons_pack.zip via @Stickers, then set env vars).
ICON_CUSTOM_EMOJI: dict[str, str] = {
    "auto_on": os.getenv("ICON_AUTO_ON", "").strip(),
    "auto_off": os.getenv("ICON_AUTO_OFF", "").strip(),
    "md5": os.getenv("ICON_MD5", "").strip(),
    "tx": os.getenv("ICON_TX", "").strip(),
    "stats": os.getenv("ICON_STATS", "").strip(),
    "util": os.getenv("ICON_UTIL", "").strip(),
    "deposit": os.getenv("ICON_DEPOSIT", "").strip(),
    "withdraw": os.getenv("ICON_WITHDRAW", "").strip(),
    "login": os.getenv("ICON_LOGIN", "").strip(),
    "logout": os.getenv("ICON_LOGOUT", "").strip(),
    "refresh": os.getenv("ICON_REFRESH", "").strip(),
    "help": os.getenv("ICON_HELP", "").strip(),
    "feedback": os.getenv("ICON_FEEDBACK", "").strip(),
    "back": os.getenv("ICON_BACK", "").strip(),
    "home": os.getenv("ICON_HOME", "").strip(),
    "code": os.getenv("ICON_CODE", "").strip(),
    "bet": os.getenv("ICON_BET", "").strip(),
    "risk": os.getenv("ICON_RISK", "").strip(),
    "autowd": os.getenv("ICON_AUTOWD", "").strip(),
    "lottery": os.getenv("ICON_LOTTERY", "").strip(),
    "admin": os.getenv("ICON_ADMIN", "").strip(),
    "bank": os.getenv("ICON_BANK", "").strip(),
    "check": os.getenv("ICON_CHECK", "").strip(),
    "warn": os.getenv("ICON_WARN", "").strip(),
}
