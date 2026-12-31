from __future__ import annotations

import os
import hashlib
import io
import json
import re
import logging
import signal
import sys
import threading
import time
from datetime import datetime
from typing import Any

import requests
import socketio

import config
import core as ui
from core import (
    LC79Client, Storage, UtilsManager,
    ai_advise_bet, ai_is_enabled, ai_record_outcome,
    build_qr_png, calc_ai_bet, fetch_history,
    normalize_table, parse_amount, parse_md5_raw_session,
    resolve_ai_bounds, verify_md5_pair,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("lc79.bot")
logging.getLogger("engineio").setLevel(logging.WARNING)
logging.getLogger("socketio").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)


class TelegramAPI:
    def __init__(self, token: str):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"
        self.session = requests.Session()
        self._strip_styles = False

    def _call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        files: dict[str, Any] | None = None,
        timeout: int = 25,
    ) -> dict[str, Any] | None:
        url = f"{self.base}/{method}"
        data = dict(payload or {})
        if self._strip_styles and "reply_markup" in data:
            rm = data["reply_markup"]
            if isinstance(rm, str):
                try:
                    data["reply_markup"] = json.dumps(ui.strip_button_styles(json.loads(rm)))
                except Exception:
                    pass
            elif isinstance(rm, dict):
                data["reply_markup"] = ui.strip_button_styles(rm)

        for attempt in range(2):
            try:
                if files:
                    form = {}
                    for k, v in data.items():
                        form[k] = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                    rewound = {}
                    for fk, fv in files.items():
                        if isinstance(fv, tuple) and len(fv) >= 2 and hasattr(fv[1], "seek"):
                            fv[1].seek(0)
                        rewound[fk] = fv
                    resp = self.session.post(url, data=form, files=rewound, timeout=timeout)
                else:
                    resp = self.session.post(url, json=data, timeout=timeout)
                body = resp.json()
            except Exception as exc:
                log.warning("TG %s network err: %s", method, str(exc)[:100])
                return None

            if body.get("ok"):
                return body.get("result")

            desc = str(body.get("description") or "")
            code = int(body.get("error_code") or 0)
            if code == 400 and "message is not modified" in desc.lower():
                return {}
            if code == 429:
                wait = min(8, int((body.get("parameters") or {}).get("retry_after", 2)))
                time.sleep(wait)
                continue
            if code == 400 and ("style" in desc.lower() or "unexpected field" in desc.lower()) and attempt == 0:
                log.warning("Telegram API không hỗ trợ style; tự động gỡ style.")
                self._strip_styles = True
                if "reply_markup" in data:
                    rm = data["reply_markup"]
                    if isinstance(rm, str):
                        data["reply_markup"] = json.dumps(ui.strip_button_styles(json.loads(rm)))
                    elif isinstance(rm, dict):
                        data["reply_markup"] = ui.strip_button_styles(rm)
                continue
            log.warning("TG %s failed (%s): %s", method, code, desc[:160])
            return None
        return None

    def get_updates(self, offset: int, timeout: int = 30) -> list[dict[str, Any]]:
        res = self._call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query", "chat_member", "my_chat_member"]},
            timeout=timeout + 10,
        )
        return res if isinstance(res, list) else []

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        disable_preview: bool = True,
    ) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": disable_preview},
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._call("sendMessage", payload)
        return int(res["message_id"]) if isinstance(res, dict) and "message_id" in res else None

    def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._call("editMessageText", payload)
        return res is not None

    def send_photo(
        self,
        chat_id: int,
        photo_bytes: bytes,
        caption: str,
        reply_markup: dict[str, Any] | None = None,
        filename: str = "qr_lc79.png",
    ) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        files = {"photo": (filename, io.BytesIO(photo_bytes), "image/png")}
        res = self._call("sendPhoto", payload, files=files, timeout=30)
        return int(res["message_id"]) if isinstance(res, dict) and "message_id" in res else None

    def send_photo_id(
        self,
        chat_id: int,
        file_id: str,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": file_id,
            "parse_mode": "HTML",
        }
        if caption:
            payload["caption"] = caption
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._call("sendPhoto", payload, timeout=20)
        return int(res["message_id"]) if isinstance(res, dict) and "message_id" in res else None

    def send_media_group(
        self,
        chat_id: int,
        media_items: list[dict[str, Any]],
    ) -> bool:
        if not media_items:
            return False
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "media": media_items,
        }
        res = self._call("sendMediaGroup", payload, timeout=30)
        return res is not None

    def send_video(
        self,
        chat_id: int,
        video_path: str,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        cache = getattr(self, "_video_file_ids", None)
        if cache is None:
            cache = {}
            self._video_file_ids = cache
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "parse_mode": "HTML",
            "supports_streaming": True,
        }
        if caption:
            payload["caption"] = caption
        if reply_markup:
            payload["reply_markup"] = reply_markup

        file_id = cache.get(video_path)
        if file_id:
            payload["video"] = file_id
            res = self._call("sendVideo", payload, timeout=25)
            if isinstance(res, dict) and "message_id" in res:
                return int(res["message_id"])
            cache.pop(video_path, None)

        if not os.path.exists(video_path):
            return None
        try:
            with open(video_path, "rb") as fh:
                raw = fh.read()
        except Exception:
            return None
        files = {"video": (os.path.basename(video_path), io.BytesIO(raw), "video/mp4")}
        res = self._call("sendVideo", payload, files=files, timeout=60)
        if isinstance(res, dict):
            vid_obj = res.get("video") or res.get("document") or {}
            fid = vid_obj.get("file_id")
            if fid:
                cache[video_path] = str(fid)
            if "message_id" in res:
                return int(res["message_id"])
        return None

    def send_animation(
        self,
        chat_id: int,
        anim_path: str,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        cache = getattr(self, "_anim_file_ids", None)
        if cache is None:
            cache = {}
            self._anim_file_ids = cache
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "parse_mode": "HTML",
        }
        if caption:
            payload["caption"] = caption
        if reply_markup:
            payload["reply_markup"] = reply_markup

        file_id = cache.get(anim_path)
        if file_id:
            payload["animation"] = file_id
            res = self._call("sendAnimation", payload, timeout=20)
            if isinstance(res, dict) and "message_id" in res:
                return int(res["message_id"])
            cache.pop(anim_path, None)

        if not os.path.exists(anim_path):
            return None
        try:
            with open(anim_path, "rb") as fh:
                raw = fh.read()
        except Exception:
            return None
        mime = "video/mp4" if anim_path.lower().endswith(".mp4") else "image/gif"
        files = {"animation": (os.path.basename(anim_path), io.BytesIO(raw), mime)}
        res = self._call("sendAnimation", payload, files=files, timeout=30)
        if isinstance(res, dict):
            anim_obj = res.get("animation") or res.get("document") or {}
            fid = anim_obj.get("file_id")
            if fid:
                cache[anim_path] = str(fid)
            if "message_id" in res:
                return int(res["message_id"])
        return None

    def send_document(
        self,
        chat_id: int,
        data: bytes,
        filename: str,
        caption: str = "",
    ) -> int | None:
        try:
            r = self.session.post(
                f"{self.base}/sendDocument",
                data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
                files={"document": (filename, data, "application/zip" if filename.endswith(".zip") else ("text/plain; charset=utf-8" if filename.endswith(".txt") else "text/csv"))},
                timeout=20.0,
            )
            res = r.json()
            if res.get("ok"):
                return int(res["result"]["message_id"])
        except Exception as exc:
            log.warning("send_document err: %s", str(exc)[:120])
        return None

    def download_file(self, file_id: str, max_bytes: int = 20 * 1024 * 1024) -> bytes | None:
        info = self._call("getFile", {"file_id": file_id}, timeout=20)
        if not isinstance(info, dict) or not info.get("file_path"):
            return None
        file_path = str(info["file_path"])
        url = f"https://api.telegram.org/file/bot{self.token}/{file_path}"
        try:
            r = self.session.get(url, timeout=60)
            r.raise_for_status()
            if len(r.content) > max_bytes:
                return None
            return r.content
        except Exception as exc:
            log.warning("download_file err: %s", exc)
            return None

    def answer_callback(self, cb_id: str, text: str = "", show_alert: bool = False) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": cb_id, "text": text[:190], "show_alert": show_alert})

    def delete_message(self, chat_id: int, message_id: int) -> None:
        self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    def get_chat(self, chat_id: int | str) -> dict[str, Any] | None:
        r = self._call("getChat", {"chat_id": chat_id}, timeout=10)
        return r.get("result") if r and r.get("ok") and isinstance(r.get("result"), dict) else None

    def get_chat_member(self, chat_id: int | str, user_id: int) -> dict[str, Any] | None:
        r = self._call("getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=10)
        return r.get("result") if r and r.get("ok") and isinstance(r.get("result"), dict) else None

    def get_me(self) -> dict[str, Any] | None:
        res = self._call("getMe", {})
        return res if isinstance(res, dict) else None

    def set_commands(self) -> None:
        cmds = [{"command": "start", "description": "Mở menu chính"}]
        self._call("setMyCommands", {"commands": cmds})
        for aid in sorted(config.ADMIN_TELEGRAM_IDS):
            self._call(
                "setMyCommands",
                {"commands": cmds, "scope": {"type": "chat", "chat_id": int(aid)}},
            )

def _vn_today() -> str:
    return datetime.now(config.VN_TZ).strftime("%Y-%m-%d")


def _new_table_state(table_key: str, saved: dict[str, Any] | None = None) -> dict[str, Any]:
    s = saved or {}
    return {
        "table": table_key,
        "engine": None,
        "auto": False,
        "running": False,
        "ws_connected": False,
        "gen": 0,
        "base_bet": int(s.get("base_bet") or config.DEFAULT_BASE_BET),
        "play_mode": config.normalize_play_mode(s.get("play_mode")),
        "mg_mode": "off",
        "mg_steps": [],
        "mg_step": 0,
        "ai_min_bet": int(s.get("ai_min_bet") or 0),
        "ai_max_bet": int(s.get("ai_max_bet") or 0),
        "lot_enabled": True,
        "lot_quad_enabled": True,
        "lot_ratio": int(s.get("lot_ratio") or 20),
        "round_idx": 0,
        "last_bet": 0,
        "recent_bets": [],
        "stop_loss": int(s.get("stop_loss") or 0),
        "stop_win": int(s.get("stop_win") or 0),
        "daily_limit": 0,
        "auto_withdraw": bool(s.get("auto_withdraw", False)),
        "day": _vn_today(),
        "day_bet": 0,
        "balance": 0,
        "initial_balance": 0,
        "total_win": 0,
        "total_lose": 0,
        "win_streak": 0,
        "lose_streak": 0,
        "session_id": None,
        "last_open_sid": None,
        "pending": None,
        "card": None,
        "card_msg_id": None,
        "card_sid": None,
        "card_last_edit": 0.0,
        "card_last_hash": "",
        "last_md5_seen": {},
    }


def _render_digest(text: str, kb: dict[str, Any]) -> str:
    raw = text + json.dumps(kb, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class LC79BotApp:
    def __init__(self, token: str):
        self.tg = TelegramAPI(token)
        self.storage = Storage()
        self.lock = threading.RLock()
        self.deposit_lock = threading.RLock()
        self.users: dict[int, dict[str, Any]] = {}
        self.sockets: dict[tuple[int, str], socketio.Client] = {}
        self.deposit_cache: dict[tuple[int, int], dict[str, Any]] = {}
        self.last_qr_msg: dict[int, int] = {}
        self.deposit_watch_gen: dict[int, int] = {}
        self.withdraw_watch_gen: dict[int, int] = {}
        self._spam_hits: dict[int, list[tuple[float, str]]] = {}
        self._spam_banned_until: dict[int, float] = {}
        self._gif_assets_dir = os.path.dirname(os.path.abspath(__file__))
        self._welcome_video_path = os.path.join(self._gif_assets_dir, "welcome.mp4")
        self._lc79_anim_path = os.path.join(self._gif_assets_dir, "lc79_anim.mp4")
        self._welcome_lock = threading.Lock()
        self.started_at = time.time()
        self.peer_bot: Any = None
        self.utils = UtilsManager(notify_fn=self.tg.send_message, edit_fn=self.tg.edit_message, delete_fn=self.tg.delete_message)
        self.running = True

    def _allowed(self, tg_id: int) -> bool:
        return True

    def _is_admin(self, tg_id: int) -> bool:
        return tg_id in config.ADMIN_TELEGRAM_IDS

    def collect_self_stats(self) -> dict[str, Any]:
        with self.lock:
            ctxs = list(self.users.values())
        known = len(ctxs)
        try:
            known = max(known, len(self.storage.list_welcome_users()))
        except Exception:
            pass
        logged_in = auto_active = wins = losses = total_bal = total_pnl = 0
        for c in ctxs:
            if c.get("client"):
                logged_in += 1
                bal = int(c.get("balance") or 0)
                init_bal = int(c.get("initial_balance") or 0)
                total_bal += bal
                if init_bal:
                    total_pnl += (bal - init_bal)
            tbls = c.get("tables") or {}
            if any(st.get("auto") for st in tbls.values()):
                auto_active += 1
            for st in tbls.values():
                wins += int(st.get("total_win") or 0)
                losses += int(st.get("total_lose") or 0)
        return {
            "enabled": True,
            "username": config.LC79_BOT_USERNAME,
            "known_users": known,
            "logged_in": logged_in,
            "auto_active": auto_active,
            "wins": wins,
            "losses": losses,
            "balance": total_bal,
            "pnl": total_pnl,
        }

    def collect_user_rows(self) -> list[dict[str, Any]]:
        rows = []
        with self.lock:
            ctxs = list(self.users.values())
        for c in ctxs:
            tbls = c.get("tables") or {}
            wins = sum(int(st.get("total_win") or 0) for st in tbls.values())
            losses = sum(int(st.get("total_lose") or 0) for st in tbls.values())
            bal = int(c.get("balance") or 0)
            init_bal = int(c.get("initial_balance") or 0)
            st_md5 = tbls.get("md5") or {}
            st_tx = tbls.get("tx") or {}
            rows.append({
                "bot": config.BOT_BRAND,
                "tg_id": c.get("tg_id"),
                "tg_name": c.get("tg_name") or c.get("nickname") or "",
                "tg_username": c.get("tg_username") or "",
                "game_nick": str(c.get("nickname") or c.get("username") or "").strip(),
                "bet_md5": int(st_md5.get("base_bet") or 0),
                "bet_tx": int(st_tx.get("base_bet") or 0),
                "auto_md5": bool(st_md5.get("auto")),
                "auto_tx": bool(st_tx.get("auto")),
                "logged_in": bool(c.get("client")),
                "auto": any(st.get("auto") for st in tbls.values()),
                "wins": wins,
                "losses": losses,
                "balance": bal,
                "pnl": (bal - init_bal) if init_bal else 0,
            })
        return rows

    def stop_all_auto(self) -> int:
        cnt = 0
        with self.lock:
            ctxs = list(self.users.values())
        for c in ctxs:
            for st in (c.get("tables") or {}).values():
                if st.get("auto"):
                    st["auto"] = False
                    cnt += 1
        return cnt

    def is_maintenance(self) -> bool:
        try:
            return bool(self.storage.get_maintenance())
        except Exception:
            return False

    def is_invert_mode(self) -> bool:
        try:
            return bool(self.storage.get_invert_mode())
        except Exception:
            return False

    def has_any_api(self) -> bool:
        return bool(self.storage.get_api_url("tx") or self.storage.get_api_url("md5"))

    @staticmethod
    def _normalize_group_url(raw: str) -> str:
        s = str(raw or "").strip()
        if s.startswith("@"):
            return f"https://t.me/{s[1:]}"
        if s.startswith("t.me/"):
            return "https://" + s
        return s

    @staticmethod
    def _extract_tme_username(url: str) -> str:
        u = str(url or "").strip().split("?", 1)[0].rstrip("/")
        if "t.me/" not in u:
            return ""
        tail = u.split("t.me/", 1)[1].strip()
        if not tail or tail.startswith("+") or tail.startswith("joinchat") or "/" in tail:
            return ""
        return tail

    def _add_required_group(self, raw_link: str, raw_chat_id: str = "") -> tuple[bool, str]:
        url = self._normalize_group_url(raw_link)
        if not (url.startswith("https://t.me/") or url.startswith("http://t.me/")):
            return False, "Link nhóm phải bắt đầu bằng https://t.me/... hoặc @username"
        chat_id: int | str | None = None
        title = ""
        if raw_chat_id.strip().lstrip("-").isdigit():
            chat_id = int(raw_chat_id.strip())
        uname = self._extract_tme_username(url)
        if chat_id is None and uname:
            info = self.tg.get_chat(f"@{uname}")
            if isinstance(info, dict) and info.get("id"):
                chat_id = int(info["id"])
                title = str(info.get("title") or "").strip()
        elif chat_id is not None:
            info = self.tg.get_chat(chat_id)
            if isinstance(info, dict):
                title = str(info.get("title") or "").strip()
        groups = self.storage.get_required_groups()
        groups.append({"url": url, "chat_id": chat_id, "title": title})
        self.storage.set_required_groups(groups)
        idx = len(groups)
        if chat_id:
            return True, f"Đã thêm <b>Nhóm {idx}</b> ({ui.esc(title or url)}) · ID <code>{chat_id}</code>"
        return True, (
            f"Đã thêm <b>Nhóm {idx}</b> ({ui.esc(url)}).\n"
            "<i>Link riêng tư: hãy thêm bot vào nhóm đó, bot sẽ tự nhận ID khi có cập nhật thành viên.</i>"
        )

    def _missing_required_groups(self, tg_id: int) -> list[dict[str, Any]]:
        groups = self.storage.get_required_groups()
        if not groups:
            return []
        missing: list[dict[str, Any]] = []
        for idx, g in enumerate(groups, 1):
            cid = g.get("chat_id")
            if not cid:
                continue
            member = self.tg.get_chat_member(cid, tg_id)
            status = str((member or {}).get("status") or "").lower()
            if status not in ("creator", "administrator", "member", "restricted"):
                missing.append({"index": idx, "url": g.get("url"), "chat_id": cid, "title": g.get("title", "")})
        return missing

    def _send_join_prompt(self, tg_id: int, missing: list[dict[str, Any]], reason: str = "missing") -> None:
        ctx = self._get_user(tg_id)
        old_mid = int(ctx.get("join_prompt_msg_id") or 0)
        if old_mid:
            try:
                self.tg.delete_message(tg_id, old_mid)
            except Exception:
                pass
        t, kb = ui.render_force_join_card(missing, reason=reason)
        mid = self.tg.send_message(tg_id, t, kb)
        if mid:
            ctx["join_prompt_msg_id"] = int(mid)

    def _clear_join_prompt_and_open_menu(self, tg_id: int) -> None:
        ctx = self._get_user(tg_id)
        old_mid = int(ctx.get("join_prompt_msg_id") or 0)
        if old_mid:
            try:
                self.tg.delete_message(tg_id, old_mid)
            except Exception:
                pass
            ctx["join_prompt_msg_id"] = 0
        if ctx.get("logged_in"):
            t, kb = ui.render_home(self._user_view(tg_id))
        else:
            t, kb = ui.render_welcome_logged_out(ctx.get("tg_info"))
        self.tg.send_message(tg_id, t, kb)

    def _bind_group_chat_id(self, chat: dict[str, Any]) -> None:
        cid = chat.get("id")
        if not cid:
            return
        uname = str(chat.get("username") or "").strip().lower()
        title = str(chat.get("title") or "").strip()
        groups = self.storage.get_required_groups()
        changed = False
        for g in groups:
            if str(g.get("chat_id") or "") == str(cid):
                if title and g.get("title") != title:
                    g["title"] = title
                    changed = True
                self.storage.set_required_groups(groups) if changed else None
                return
        # Match by username first
        if uname:
            for g in groups:
                if not g.get("chat_id") and self._extract_tme_username(str(g.get("url") or "")).lower() == uname:
                    g["chat_id"] = int(cid)
                    g["title"] = title
                    changed = True
                    break
        # Fallback: bind first unbound private link
        if not changed:
            for g in groups:
                if not g.get("chat_id") and not self._extract_tme_username(str(g.get("url") or "")):
                    g["chat_id"] = int(cid)
                    g["title"] = title
                    changed = True
                    break
        if changed:
            self.storage.set_required_groups(groups)

    def handle_my_chat_member(self, upd: dict[str, Any]) -> None:
        chat = upd.get("chat") or {}
        if chat.get("type") in ("group", "supergroup", "channel"):
            self._bind_group_chat_id(chat)

    def handle_chat_member(self, upd: dict[str, Any]) -> None:
        chat = upd.get("chat") or {}
        if chat.get("type") not in ("group", "supergroup", "channel"):
            return
        self._bind_group_chat_id(chat)
        new_m = upd.get("new_chat_member") or {}
        old_m = upd.get("old_chat_member") or {}
        user = new_m.get("user") or old_m.get("user") or {}
        uid = int(user.get("id") or 0)
        if not uid or user.get("is_bot") or self._is_admin(uid):
            return
        # Only track users who have already started the bot
        if uid not in self.users and not self.storage.has_started_user(uid):
            return
        groups = self.storage.get_required_groups()
        cid_str = str(chat.get("id") or "")
        if not any(str(g.get("chat_id") or "") == cid_str for g in groups):
            return
        new_status = str(new_m.get("status") or "").lower()
        old_status = str(old_m.get("status") or "").lower()
        if new_status in ("left", "kicked") and old_status in ("member", "administrator", "creator", "restricted"):
            missing = self._missing_required_groups(uid)
            if missing:
                self._send_join_prompt(uid, missing, reason="left")
        elif new_status in ("member", "administrator", "creator", "restricted"):
            missing = self._missing_required_groups(uid)
            if not missing:
                ctx = self._get_user(uid)
                if ctx.get("join_prompt_msg_id"):
                    self._clear_join_prompt_and_open_menu(uid)

    def _api_summary_label(self) -> str:
        tx_u = self.storage.get_api_url("tx")
        md5_u = self.storage.get_api_url("md5")
        if tx_u and md5_u:
            return tx_u.replace("https://", "").replace("http://", "").split("/")[0]
        return (tx_u or md5_u).replace("https://", "").replace("http://", "")

    @staticmethod
    def _parse_ext_api_json(payload: Any) -> dict[str, Any] | None:
        """Nhận mọi dạng JSON API ngoài chuẩn LC79 / BETVIP:
        - Dạng danh sách bọc trong dict: {"data": [...]} / {"items": [...]} / {"sessions": [...]}
        - Dạng mảng trực tiếp: [{...}, {...}]
        - Dạng object phẳng 1 phiên mặc định kiểu LC79: {"id": ..., "Phien": ..., "du_doan": ..., "ti_le": ...}
        """
        def _lk(d: dict[str, Any], *keys: str) -> Any:
            low_map = {str(k).strip().lower(): v for k, v in d.items()}
            for k in keys:
                if k.lower() in low_map and low_map[k.lower()] not in (None, ""):
                    return low_map[k.lower()]
            return None

        def _round_num(it: dict[str, Any]) -> int:
            for k in ("phien_hien_tai", "phien_sau", "next_session", "next_round", "round", "phien", "session", "sid", "id"):
                val = _lk(it, k)
                if val is not None:
                    s = str(val).strip().lstrip("#")
                    if s.isdigit():
                        return int(s)
            return 0

        def _norm_side(raw: Any) -> str | None:
            s = str(raw or "").strip().upper()
            if s in ("HIGH", "TAI", "TÀI", "T", "1"):
                return config.TAI
            if s in ("LOW", "XIU", "XỈU", "X", "0"):
                return config.XIU
            if "TÀI" in s or s.startswith("TAI"):
                return config.TAI
            if "XỈU" in s or s.startswith("XIU"):
                return config.XIU
            return None

        best: dict[str, Any] | None = None
        version = "EXT-API"

        if isinstance(payload, list):
            dicts = [x for x in payload if isinstance(x, dict)]
            best = max(dicts, key=_round_num, default=None) if dicts else None
        elif isinstance(payload, dict):
            version = str(_lk(payload, "version", "ver") or "EXT-API")
            items = _lk(payload, "data", "items", "sessions", "history", "results", "list")
            if isinstance(items, list) and items:
                dicts = [x for x in items if isinstance(x, dict)]
                best = max(dicts, key=_round_num, default=None) if dicts else None
            elif isinstance(items, dict):
                best = items
            else:
                # Object phẳng mặc định kiểu LC79 {"id": ..., "Phien": ..., "du_doan": ...}
                best = payload
        else:
            return None

        if not isinstance(best, dict):
            return None

        raw_pred = _lk(
            best,
            "du_doan",
            "prediction",
            "pred",
            "du_doan_tiep_theo",
            "ket_qua_du_doan",
            "du_doan_phien_tiep",
            "side",
        )
        side = _norm_side(raw_pred)
        if side is None:
            return None

        raw_rate = _lk(best, "ti_le", "ty_le", "confidence", "do_tin_cay", "prob", "rate", "p")
        try:
            p_val = float(str(raw_rate or "52%").replace("%", "").strip())
            if p_val > 1.0:
                p_val /= 100.0
            p_val = max(0.50, min(0.95, p_val))
        except Exception:
            p_val = 0.52

        rnum = _round_num(best)
        round_str = str(rnum) if rnum > 0 else str(_lk(best, "round", "phien", "session", "sid") or "")

        bridge_raw = _lk(best, "huong_danh", "cau", "loai_cau", "pattern", "bridge", "note")
        bridge = str(bridge_raw or "API").strip()

        return {
            "round": round_str,
            "side": side,
            "p": round(p_val, 4),
            "actual": str(_lk(best, "actual", "ket_qua", "result") or ""),
            "status": str(_lk(best, "status", "trang_thai") or ""),
            "bridge": bridge,
            "version": version,
            "skip": False,
        }

    def _fetch_external_prediction(self, table_key: str) -> dict[str, Any] | None:
        url = self.storage.get_api_url(table_key)
        if not url:
            return None
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4.5)
            if r.status_code != 200:
                return None
            return self._parse_ext_api_json(r.json())
        except Exception as exc:
            log.warning("EXT API %s err: %s", table_key, str(exc)[:80])
            return None

    def _apply_api_urls_from_text(self, raw_text: str) -> tuple[bool, str]:
        txt = raw_text.strip()
        if txt.lower() in ("off", "tat", "tắt", "clear", "none", "0"):
            self.storage.set_api_url("tx", "")
            self.storage.set_api_url("md5", "")
            return True, "⚪ Đã gỡ API ngoài — bot quay về dùng thuật toán nội bộ."
        if not txt.startswith(("http://", "https://")):
            return False, "❌ Link không hợp lệ. Vui lòng gửi link bắt đầu bằng <code>https://</code> hoặc gõ <code>off</code> để tắt."
        clean = txt.rstrip("/")
        if clean.endswith("/api/tx"):
            tx_url, md5_url = clean, self.storage.get_api_url("md5")
        elif clean.endswith("/api/md5"):
            tx_url, md5_url = self.storage.get_api_url("tx"), clean
        else:
            tx_url, md5_url = f"{clean}/api/tx", f"{clean}/api/md5"

        checked_lines: list[str] = []
        ok_any = False
        for tk, u in (("tx", tx_url), ("md5", md5_url)):
            if not u:
                continue
            try:
                r = requests.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
                if r.status_code != 200:
                    checked_lines.append(f"• {tk.upper()}: HTTP {r.status_code}")
                    continue
                parsed = self._parse_ext_api_json(r.json())
                if not parsed:
                    checked_lines.append(f"• {tk.upper()}: Sai định dạng JSON")
                    continue
                self.storage.set_api_url(tk, u)
                s_vn = "TÀI" if parsed["side"] == config.TAI else "XỈU"
                checked_lines.append(
                    f"• {tk.upper()}: ✅ OK · Phiên <code>#{parsed['round']}</code> → <b>{s_vn}</b> ({parsed['p']*100:.2f}%)"
                )
                ok_any = True
            except Exception as exc:
                checked_lines.append(f"• {tk.upper()}: Lỗi ({str(exc)[:60]})")
        if ok_any:
            return True, "✅ <b>ĐÃ KẾT NỐI API NGOÀI THÀNH CÔNG!</b>\n\n" + "\n".join(checked_lines)
        return False, "❌ <b>Không kết nối được API!</b>\n\n" + "\n".join(checked_lines)

    def _broadcast_maintenance(self, enabled: bool, notify_admin_id: int) -> None:
        if enabled:
            try:
                png = ui.build_maintenance_banner_png()
            except Exception as exc:
                log.warning("Maintenance banner error: %s", exc)
                png = b""
            cap = (
                "🛠️ <b>BẢO TRÌ BOT</b>\n\n"
                "Hệ thống đang tạm dừng để <b>bảo trì và nâng cấp thuật toán</b>.\n"
                "🚫 Mọi người dùng tạm thời chưa thể sử dụng bot.\n"
                "⏳ Khi hoàn tất, bot sẽ gửi thông báo ngay!"
            )
            self._start_broadcast(notify_admin_id, photo_bytes=png, raw_body=cap, filename="bao_tri_bot.png")
        else:
            msg = (
                "✅ <b>BOT ĐÃ HOẠT ĐỘNG TRỞ LẠI!</b>\n\n"
                "Quá trình bảo trì & nâng cấp đã hoàn tất.\n"
                "Bấm /start để tiếp tục sử dụng bot nhé!"
            )
            self._start_broadcast(notify_admin_id, raw_body=msg)

    def collect_admin_stats(self) -> dict[str, Any]:
        return {
            "uptime_sec": int(time.time() - self.started_at),
            "lc79": self.collect_self_stats(),
            "maintenance": self.is_maintenance(),
            "invert_mode": self.is_invert_mode(),
            "api_label": self._api_summary_label(),
        }

    def collect_all_user_rows(self) -> list[dict[str, Any]]:
        rows = self.collect_user_rows()
        if self.peer_bot:
            rows.extend(self.peer_bot.collect_user_rows())
        rows.sort(key=lambda r: (not r.get("auto"), not r.get("logged_in"), -(r.get("wins") or 0)))
        return rows


    def _capture_tg_profile(self, ctx: dict[str, Any], from_user: dict[str, Any] | None) -> None:
        if not from_user:
            return
        first = str(from_user.get("first_name") or "").strip()
        last = str(from_user.get("last_name") or "").strip()
        full_name = f"{first} {last}".strip()
        uname = str(from_user.get("username") or "").strip()
        if full_name:
            ctx["tg_name"] = full_name
        if uname:
            ctx["tg_username"] = uname
        tid_i = int(ctx.get("tg_id") or 0)
        ctx["is_vip"] = True
        ctx["is_admin"] = self._is_admin(tid_i)

    def _send_lc79_intro_bundle(self, tg_id: int, *, repeat: bool = False) -> None:
        if os.path.exists(self._lc79_anim_path):
            cap_anim = (
                f"◈ <b>{config.BOT_BRAND} · AUTO 2 BÀN</b>\n<i>Nhanh gọn · Tự tính vốn · Bảo mật phiên</i>"
                if not repeat
                else f"◈ <b>{config.BOT_BRAND} · AUTO 2 BÀN</b>\n<i>Chào mừng quay lại — chúc phiên mới thuận lợi!</i>"
            )
            self.tg.send_animation(tg_id, self._lc79_anim_path, cap_anim)
        if os.path.exists(self._welcome_video_path):
            cap_vid = (
                f"◈ <b>{config.BOT_BRAND} · AUTO 2 BÀN</b>\n<i>Bấm /start để mở bảng điều khiển.</i>"
                if not repeat
                else f"◈ <b>{config.BOT_BRAND} · AUTO 2 BÀN</b>\n<i>Phiên mới sẵn sàng — bấm /start để điều khiển.</i>"
            )
            self.tg.send_video(tg_id, self._welcome_video_path, cap_vid)

    def _maybe_send_welcome_video(self, tg_id: int) -> None:
        if not os.path.exists(self._lc79_anim_path) and not os.path.exists(self._welcome_video_path):
            return
        now = time.time()
        with self._welcome_lock:
            last_sent = self.storage.get_welcome_last_sent(tg_id)
            if last_sent > 0 and (now - last_sent) < config.WELCOME_REPEAT_INTERVAL:
                return
            self.storage.set_welcome_last_sent(tg_id, now)
        threading.Thread(
            target=self._send_lc79_intro_bundle,
            kwargs={"tg_id": tg_id, "repeat": False},
            daemon=True,
        ).start()

    def _welcome_repeat_loop(self) -> None:
        while self.running:
            try:
                if os.path.exists(self._lc79_anim_path) or os.path.exists(self._welcome_video_path):
                    now = time.time()
                    for uid, last_sent in self.storage.list_welcome_users():
                        if not self._allowed(uid):
                            continue
                        if last_sent > 0 and (now - last_sent) >= config.WELCOME_REPEAT_INTERVAL:
                            with self._welcome_lock:
                                cur_last = self.storage.get_welcome_last_sent(uid)
                                if (now - cur_last) >= config.WELCOME_REPEAT_INTERVAL:
                                    self.storage.set_welcome_last_sent(uid, now)
                                else:
                                    continue
                            self._send_lc79_intro_bundle(uid, repeat=True)
            except Exception:
                pass
            time.sleep(60)

    def _check_spam(self, tg_id: int, action_key: str = "") -> tuple[bool, int]:
        now = time.time()
        window_sec = 8.0
        max_events = 10
        dup_window_sec = 2.5
        dup_max = 4
        ban_sec = 60

        with self.lock:
            until = float(self._spam_banned_until.get(tg_id) or 0.0)
            if now < until:
                return False, 0
            if until and now >= until:
                self._spam_banned_until.pop(tg_id, None)
                self._spam_hits.pop(tg_id, None)

            hits = [h for h in self._spam_hits.get(tg_id, []) if now - h[0] <= window_sec]
            hits.append((now, str(action_key or "")))
            self._spam_hits[tg_id] = hits

            dup_hits = sum(1 for ts, k in hits if action_key and k == str(action_key) and (now - ts) <= dup_window_sec)
            if len(hits) > max_events or dup_hits >= dup_max:
                self._spam_banned_until[tg_id] = now + ban_sec
                self._spam_hits.pop(tg_id, None)
                return False, ban_sec
            return True, 0

    def _get_user(self, tg_id: int) -> dict[str, Any]:
        with self.lock:
            if tg_id in self.users:
                return self.users[tg_id]
            saved_user = self.storage.load_user(tg_id)
            client: LC79Client | None = None
            if saved_user and saved_user.get("jwt"):
                client = LC79Client(
                    username=saved_user["username"],
                    nickname=saved_user["nickname"],
                    access_token=saved_user["access_token"],
                    jwt=saved_user["jwt"],
                    password_md5=saved_user.get("password_md5") or "",
                )
                client.on_auth_rotated = lambda u, n, a, j, tid=tg_id: self._on_auth_rotated(tid, u, n, a, j)
            tables = {
                tk: _new_table_state(tk, self.storage.load_table_settings(tg_id, tk))
                for tk in ("md5", "tx")
            }
            bal = int((saved_user or {}).get("last_balance") or 0)
            init_bal = int((saved_user or {}).get("initial_balance") or bal)
            for st in tables.values():
                st["balance"] = bal
                st["initial_balance"] = init_bal
            ctx = {
                "tg_id": tg_id,
                "username": (saved_user or {}).get("username", ""),
                "nickname": (saved_user or {}).get("nickname", ""),
                "balance": bal,
                "initial_balance": init_bal,
                "client": client,
                "tables": tables,
                "reserved_bets": 0,
                "input_state": None,
                "last_bal_sync": 0.0,
            }
            self.users[tg_id] = ctx
            return ctx

    def _on_auth_rotated(self, tg_id: int, username: str, nickname: str, access: str, jwt: str) -> None:
        with self.lock:
            ctx = self.users.get(tg_id)
            bal = int(ctx["balance"]) if ctx else 0
            if ctx:
                ctx["nickname"] = nickname
        self.storage.save_user_auth(
            tg_id, username=username, nickname=nickname, access_token=access, jwt=jwt, balance=bal
        )

    def _apply_balance(self, ctx: dict[str, Any], new_bal: int) -> bool:
        with self.lock:
            old_bal = int(ctx["balance"])
            val = int(new_bal)
            ctx["balance"] = val
            ctx["last_bal_sync"] = time.time()
            if not ctx.get("initial_balance"):
                ctx["initial_balance"] = val
            for st in ctx["tables"].values():
                st["balance"] = val
                st["initial_balance"] = int(ctx["initial_balance"])
        self.storage.update_balance(ctx["tg_id"], val)
        return val != old_bal

    def _sync_balance(self, ctx: dict[str, Any], force: bool = False, min_age: float = 8.0) -> int | None:
        client: LC79Client | None = ctx.get("client")
        if not client:
            return None
        now = time.time()
        if not force and (now - ctx.get("last_bal_sync", 0.0) < min_age):
            return int(ctx["balance"])
        bal = client.get_balance()
        if bal is not None:
            with self.lock:
                has_unacked = any(
                    bool((st.get("pending") or {}).get("sent"))
                    and not bool((st.get("pending") or {}).get("placed"))
                    and not bool((st.get("pending") or {}).get("done"))
                    for st in (ctx.get("tables") or {}).values()
                )
                if not has_unacked:
                    ctx["reserved_bets"] = 0
            self._apply_balance(ctx, int(bal))
        return bal

    def _auto_withdraw_full_on_tp(self, tg_id: int, table_key: str) -> None:
        with self.lock:
            ctx = self.users.get(tg_id)
            if not ctx:
                return
            client = ctx.get("client")
            st = ctx["tables"][table_key]
            if not client or not st.get("auto_withdraw", False) or int(st.get("stop_win") or 0) < 200_000:
                return
        try:
            bal = self._sync_balance(ctx, force=True)
            if bal is None:
                bal = int(ctx.get("balance") or 0)
            banks = client.get_linked_banks()
            if not banks:
                self.tg.send_message(tg_id, "⚠️ <b>Auto rút TP</b> tạm bỏ qua: tài khoản chưa có ngân hàng liên kết.")
                return
            if int(bal) < 200_000:
                self.tg.send_message(
                    tg_id,
                    f"ℹ️ <b>Auto rút TP</b> tạm bỏ qua: số dư hiện tại <code>{ui.fmt(int(bal))}đ</code> dưới mức rút tối thiểu 200.000đ.",
                )
                return
            res = client.withdraw(int(bal), bank_index=banks[0]["index"])
            if res.get("current_money") is not None:
                self._apply_balance(ctx, int(res["current_money"]))
            else:
                self._sync_balance(ctx, force=True)
            sent_wd_id = self.tg.send_message(
                tg_id,
                f"💸 <b>ĐÃ GỬI LỆNH AUTO RÚT FULL (CHẠM TP)</b>\n"
                f"• Số tiền: <b><code>{ui.fmt(res['amount'])}đ</code></b>\n"
                f"• Ngân hàng: <b>{ui.esc(res['bank'])}</b> (••••{ui.esc(res['account_tail'])})\n"
                f"• Trạng thái: <i>{ui.esc(res['message'])} (tự kiểm tra mỗi 15s)</i>",
            )
            self._start_withdraw_watcher(tg_id, res, sent_wd_id)
        except Exception as exc:
            self.tg.send_message(tg_id, f"⚠️ <b>Auto rút TP thất bại:</b> {ui.esc(str(exc)[:180])}")

    def _risk_block(self, ctx: dict[str, Any], st: dict[str, Any], amount: int) -> str | None:
        today = _vn_today()
        if st["day"] != today:
            st["day"], st["day_bet"] = today, 0
        pnl = int(ctx["balance"]) - int(ctx["initial_balance"] or ctx["balance"])
        if st["stop_loss"] and pnl <= -int(st["stop_loss"]):
            return f"Chạm dừng lỗ ({ui.signed(pnl)})"
        if st["stop_win"] and pnl >= int(st["stop_win"]):
            return f"Chạm chốt lãi ({ui.signed(pnl)})"
        available = int(ctx["balance"]) - int(ctx.get("reserved_bets") or 0)
        if amount > available:
            return f"Số dư không đủ ({ui.fmt(available)}đ)"
        return None

    def _push_live_card(
        self,
        tg_id: int,
        table_key: str,
        *,
        force_new: bool = False,
        force_edit: bool = False,
        keep_old: bool = False,
    ) -> None:
        with self.lock:
            ctx = self.users.get(tg_id)
            if not ctx:
                return
            st = ctx["tables"][table_key]
            card = st.get("card") or {
                "sid": st.get("session_id") or "—",
                "phase": "BETTING",
                "pred": None,
                "p_side": 0.5,
                "status_note": "Đang chờ phiên mới...",
            }
            now = time.time()
            msg_id = st.get("card_msg_id")
            cur_sid = str(card.get("sid") or st.get("session_id") or "")
            same_sid = bool(msg_id and cur_sid and str(st.get("card_sid") or "") == cur_sid)
            if not force_new and not force_edit and msg_id and (now - st.get("card_last_edit", 0.0) < config.CARD_EDIT_MIN_INTERVAL):
                return
            text, kb = ui.render_live_card(table_key, st, card)
            digest = _render_digest(text, kb)
            if not force_new and msg_id and digest == st.get("card_last_hash"):
                return
            if force_new and same_sid:
                force_new = False

        if force_new or not msg_id:
            if msg_id and not keep_old:
                self.tg.delete_message(tg_id, int(msg_id))
            new_id = self.tg.send_message(tg_id, text, kb)
            if new_id:
                with self.lock:
                    st["card_msg_id"] = new_id
                    st["card_sid"] = cur_sid
                    st["card_last_edit"] = time.time()
                    st["card_last_hash"] = digest
            return

        ok = self.tg.edit_message(tg_id, int(msg_id), text, kb)
        if ok:
            with self.lock:
                st["card_last_edit"] = time.time()
                st["card_last_hash"] = digest
        else:
            new_id = self.tg.send_message(tg_id, text, kb)
            if new_id:
                with self.lock:
                    st["card_msg_id"] = new_id
                    st["card_last_edit"] = time.time()
                    st["card_last_hash"] = digest

    def _ensure_table_running(self, tg_id: int, table_key: str) -> tuple[bool, str]:
        ctx = self._get_user(tg_id)
        client: LC79Client | None = ctx.get("client")
        if not client:
            return False, f"Bạn chưa đăng nhập {config.BOT_BRAND}"
        st = ctx["tables"][table_key]
        if st.get("running"):
            return True, "Bàn đang chạy"

        self._ensure_bg_learner()
        bg_eng = self._bg_engines.get(table_key)
        if bg_eng and len(bg_eng.recs) >= 20:
            with self.lock:
                st["engine"].recs = dict(bg_eng.recs)
                st["engine"]._sub_scores = dict(bg_eng._sub_scores)
                st["engine"]._warm_trained_len = int(getattr(bg_eng, "_warm_trained_len", 0) or 0)
                st["engine"]._error_memory = type(st["engine"]._error_memory)(list(getattr(bg_eng, "_error_memory", ())), maxlen=48)
        else:
            records = fetch_history(table_key, config.MAX_HISTORY)
            if records:
                with self.lock:
                    st["engine"].ingest(records)

        with self.lock:
            st["running"] = True
            st["gen"] += 1
            gen = st["gen"]

        threading.Thread(target=self._ws_worker, args=(tg_id, table_key, gen), daemon=True).start()
        threading.Thread(target=self._sync_worker, args=(tg_id, table_key, gen), daemon=True).start()
        return True, f"Đã kết nối {config.TABLES[table_key]['short']}"

    def _stop_table_socket(self, tg_id: int, table_key: str) -> None:
        with self.lock:
            ctx = self.users.get(tg_id)
            if ctx:
                st = ctx["tables"][table_key]
                self._release_reservation(ctx, st.get("pending"))
                st["auto"] = False
                st["running"] = False
                st["ws_connected"] = False
                st["gen"] += 1
            sock = self.sockets.pop((tg_id, table_key), None)
        if sock:
            try:
                sock.disconnect()
            except Exception:
                pass

    def _release_reservation(self, ctx: dict[str, Any], pend: dict[str, Any] | None) -> None:
        if not pend or not pend.get("reserved"):
            return
        ctx["reserved_bets"] = max(0, int(ctx.get("reserved_bets") or 0) - int(pend.get("bet") or 0))
        pend["reserved"] = False

    def _open_round(self, tg_id: int, table_key: str, sid: Any, md5_before: str = "") -> None:
        if sid is None:
            return
        ctx = self._get_user(tg_id)
        self._sync_balance(ctx, force=True, min_age=0.0)

        with self.lock:
            st = ctx["tables"][table_key]
            sid_str = str(sid)
            if md5_before:
                st["last_md5_seen"][sid_str] = md5_before
                if len(st["last_md5_seen"]) > 100:
                    st["last_md5_seen"].pop(next(iter(st["last_md5_seen"])), None)
            if str(st.get("last_open_sid")) == sid_str:
                if md5_before and st.get("card"):
                    st["card"]["md5_before"] = md5_before
                return
            st["session_id"] = sid
            st["last_open_sid"] = sid

            self._ensure_bg_learner()
            bg_eng = self._bg_engines.get(table_key)
            ext_info = self._fetch_external_prediction(table_key)
            if ext_info and ext_info.get("side") in (config.TAI, config.XIU):
                info = ext_info
            else:
                info = {
                    "side": None,
                    "p": 0.5,
                    "bridge": "Chưa có API",
                    "skip": True,
                    "status_note": "Chưa cài / lỗi API",
                }
            pred = info["side"]
            if self.is_invert_mode() and pred in (config.TAI, config.XIU):
                pred = config.XIU if pred == config.TAI else config.TAI
                info = dict(info)
                info["side"] = pred
                info["bridge"] = f"{info.get('bridge') or 'API'} (đảo)"
            p_side = float(info.get("p") or 0.51)

            pend = {
                "sid": sid,
                "table": table_key,
                "pred": pred,
                "p_side": p_side,
                "pred_info": info,
                "bridge": info.get("bridge", "—"),
                "md5_before": md5_before or st["last_md5_seen"].get(sid_str, ""),
                "sent": False,
                "placed": False,
                "bet": 0,
                "legs": [],
                "reserved": False,
                "balance_before": int(ctx["balance"]),
                "skipped": bool(info.get("skip")),
                "done": False,
            }
            st["pending"] = pend
            st["card"] = {
                "sid": sid,
                "phase": "BETTING",
                "pred": pred,
                "p_side": p_side,
                "bridge": info.get("bridge", "theo anh metsi"),
                "balance": int(ctx["balance"]),
                "md5_before": pend["md5_before"],
                "md5_raw": "",
                "md5_after": "",
                "md5_match": None,
                "placed": False,
                "skipped": bool(info.get("skip")),
                "bet": 0,
                "status_note": "",
            }

        with self.lock:
            st["card_msg_id"] = None
            st["card_sid"] = None
            st["card_last_hash"] = ""

    def _try_place_bet(self, tg_id: int, table_key: str, sio: socketio.Client) -> None:
        cfg = config.TABLES[table_key]
        ai_req: dict[str, Any] | None = None
        with self.lock:
            ctx = self.users.get(tg_id)
            if not ctx:
                return
            st = ctx["tables"][table_key]
            pend = st.get("pending")
            if not st["auto"] or not pend or pend["pred"] is None or pend["sent"] or pend["done"]:
                return
            if pend.get("skipped"):
                if st.get("card"):
                    st["card"]["placed"] = False
                    st["card"]["skipped"] = True
                return
            if pend.get("ai_busy"):
                return
            delay_sec = float(cfg.get("bet_delay_sec") or 0)
            last_settle_ts = float(st.get("last_settle_ts") or 0.0)
            if delay_sec > 0 and last_settle_ts > 0:
                elapsed = time.time() - last_settle_ts
                if elapsed < delay_sec:
                    rem_f = delay_sec - elapsed
                    rem_i = max(1, int(rem_f + 0.999))
                    if st.get("card"):
                        st["card"]["status_note"] = f"⏳ Chờ {rem_i}s sau kết quả rồi mới đặt cược"
                    pend_sid = pend.get("sid")
                    if st.get("bet_timer_sid") != pend_sid:
                        st["bet_timer_sid"] = pend_sid
                        def _delayed_retry(_tg=tg_id, _tk=table_key, _sio=sio):
                            try:
                                self._try_place_bet(_tg, _tk, _sio)
                            except Exception:
                                pass
                        _t = threading.Timer(rem_f + 0.25, _delayed_retry)
                        _t.daemon = True
                        _t.start()
                    return
                if st.get("card") and str(st["card"].get("status_note") or "").startswith("⏳ Chờ "):
                    st["card"]["status_note"] = ""

            _mg_mode = str(st.get("mg_mode") or "off")
            _mg_steps = list(st.get("mg_steps") or [])
            if _mg_mode in ("win", "lose") and _mg_steps:
                _mg_idx = max(0, min(int(st.get("mg_step") or 0), len(_mg_steps) - 1))
                main_amt = int(_mg_steps[_mg_idx])
                _bal_now = int(ctx["balance"])
                if _bal_now > 0 and main_amt > (_bal_now // 1000) * 1000:
                    main_amt = max(1000, (_bal_now // 1000) * 1000)
            else:
                main_amt = calc_ai_bet(
                    balance=int(ctx["balance"]),
                    base_bet=int(st.get("base_bet") or config.DEFAULT_BASE_BET),
                    p_side=float(pend.get("p_side") or 0.5),
                    win_streak=int(st.get("win_streak") or 0),
                    lose_streak=int(st.get("lose_streak") or 0),
                    play_mode=st.get("play_mode") or config.DEFAULT_PLAY_MODE,
                    ai_min_bet=int(st.get("ai_min_bet") or 0),
                    ai_max_bet=int(st.get("ai_max_bet") or 0),
                    round_idx=int(st.get("round_idx") or 0),
                    last_bet=int(st.get("last_bet") or 0),
                    recent_bets=list(st.get("recent_bets") or []),
                    pnl=int(ctx["balance"]) - int(ctx["initial_balance"] or ctx["balance"]),
                    stop_win=int(st.get("stop_win") or 0),
                    stop_loss=int(st.get("stop_loss") or 0),
                )
            pm_now = config.normalize_play_mode(st.get("play_mode"))
            if ai_is_enabled() and not pend.get("ai_done"):
                bal_now = int(ctx["balance"])
                ai_base = max(1000, int(round(bal_now * 0.035 / 1000.0)) * 1000) if bal_now > 0 else 5000
                ai_lo, ai_hi = resolve_ai_bounds(bal_now, ai_base, 0, 0)
                pend["ai_busy"] = True
                ai_req = {
                    "table_key": table_key,
                    "sid": pend.get("sid"),
                    "recent_road": [],
                    "quant_side": str(pend["pred"]),
                    "quant_p": float(pend.get("p_side") or 0.5),
                    "balance": bal_now,
                    "low": ai_lo,
                    "high": ai_hi,
                    "fallback_amount": main_amt,
                    "win_streak": int(st.get("win_streak") or 0),
                    "lose_streak": int(st.get("lose_streak") or 0),
                    "pnl": bal_now - int(ctx["initial_balance"] or bal_now),
                    "stop_win": int(st.get("stop_win") or 0),
                    "stop_loss": int(st.get("stop_loss") or 0),
                    "prev_bet": int(st.get("last_bet") or 0),
                }

        adv = None
        if ai_req is not None:
            try:
                adv = ai_advise_bet(**ai_req)
            except Exception:
                adv = None

        with self.lock:
            ctx = self.users.get(tg_id)
            if not ctx:
                return
            st = ctx["tables"][table_key]
            pend = st.get("pending")
            if ai_req is not None and pend:
                pend["ai_busy"] = False
                pend["ai_done"] = True
            if not st["auto"] or not pend or pend["pred"] is None or pend["sent"] or pend["done"]:
                return
            if adv:
                pend["pred"] = adv["side"]
                if st.get("card"):
                    st["card"]["pred"] = adv["side"]
                    if adv.get("reason"):
                        st["card"]["status_note"] = f"AI: {adv['reason']}"
            legs = [{"type": pend["pred"], "amount": main_amt, "role": "main"}]
            total_amt = sum(int(x["amount"]) for x in legs)
            block = self._risk_block(ctx, st, total_amt)
            notify_low_bal = False
            if st.get("low_bal_locked") or (block and block.startswith("Số dư không đủ")):
                # Once low balance hits during an auto session, stay prediction-only even if money arrives later!
                # User must turn Auto OFF and back ON to resume betting.
                st["low_bal_locked"] = True
                if st.get("card"):
                    st["card"]["status_note"] = "⚠️ Số dư không đủ — tắt rồi bật lại Auto để cược"
                if not st.get("low_bal_warned"):
                    st["low_bal_warned"] = True
                    notify_low_bal = True
                notify_block = ""
                pred = None
                legs_to_send = []
            elif block:
                st["auto"] = False
                if st.get("card"):
                    st["card"]["status_note"] = f"Tự dừng: {block}"
                notify_block = block
                pred = None
                legs_to_send = []
            else:
                st["low_bal_warned"] = False
                notify_block = ""
                pend["sent"] = True
                pend["bet"] = total_amt
                pend["legs"] = legs
                pend["reserved"] = True
                ctx["reserved_bets"] = int(ctx.get("reserved_bets") or 0) + total_amt
                st["round_idx"] = int(st.get("round_idx") or 0) + 1
                st["last_bet"] = main_amt
                rb = list(st.get("recent_bets") or [])
                rb.append(main_amt)
                st["recent_bets"] = rb[-6:]
                pred = pend["pred"]
                legs_to_send = list(legs)
                if st.get("card"):
                    st["card"]["bet"] = total_amt
                    st["card"]["legs"] = legs
                    st["card"]["status_note"] = "Đang gửi lệnh..."

        if notify_low_bal:
            self._push_live_card(tg_id, table_key, force_edit=True)
            self.tg.send_message(
                tg_id,
                f"⚠️ <b>{cfg['short']}</b>: Số dư không đủ — bot tạm <b>không vào tiền</b> và vẫn tiếp tục <b>dự đoán</b>.\n<i>Khi nạp thêm tiền, hãy <b>tắt rồi bật lại Auto</b> để bắt đầu cược lại.</i>",
            )
            return

        if notify_block:
            self._push_live_card(tg_id, table_key, force_edit=True)
            if notify_block.startswith("Chạm chốt lãi"):
                self.tg.send_message(
                    tg_id,
                    f"🏆 <b>CHỐT LÃI · {cfg['short']}</b>\n<i>{ui.esc(notify_block)}</i>",
                )
            elif notify_block.startswith("Chạm dừng lỗ"):
                self.tg.send_message(
                    tg_id,
                    f"🛡 <b>CHỐT LỖ · {cfg['short']}</b>\n<i>{ui.esc(notify_block)}</i>",
                )
            else:
                self.tg.send_message(tg_id, f"🛑 <b>Dừng {cfg['short']}</b>: {ui.esc(notify_block)}")
            if (
                notify_block.startswith("Chạm chốt lãi")
                and st.get("auto_withdraw", False)
                and int(st.get("stop_win") or 0) >= 200_000
                and ctx.get("client")
            ):
                threading.Thread(
                    target=self._auto_withdraw_full_on_tp,
                    args=(tg_id, table_key),
                    daemon=True,
                ).start()
            return

        if pred and legs_to_send:
            def _ack(*args: Any) -> None:
                data = args[0] if args else None
                rejected = isinstance(data, dict) and (
                    bool(data.get("error"))
                    or data.get("success") is False
                    or data.get("status") in (False, 0, "error", "fail", "failed")
                )
                with self.lock:
                    if pend.get("done"):
                        return
                    if rejected:
                        self._release_reservation(ctx, pend)
                        if st.get("card"):
                            st["card"]["placed"] = False
                            st["card"]["status_note"] = "Server từ chối lệnh"
                    else:
                        if not pend["placed"]:
                            pend["placed"] = True
                            st["day_bet"] += pend["bet"]
                        if st.get("card"):
                            st["card"]["placed"] = True
                            st["card"]["status_note"] = ""
                self._push_live_card(tg_id, table_key, force_edit=True, keep_old=True)
                if not rejected:
                    def _reload_after_bet() -> None:
                        time.sleep(0.4)
                        self._sync_balance(ctx, force=True)
                        self._push_live_card(tg_id, table_key, force_edit=True, keep_old=True)
                    threading.Thread(target=_reload_after_bet, daemon=True).start()

            try:
                for leg in legs_to_send:
                    sio.emit(
                        "bet",
                        {"type": leg["type"], "amount": int(leg["amount"])},
                        namespace=cfg["namespace"],
                        callback=_ack if leg.get("role") == "main" else None,
                    )
            except Exception as exc:
                with self.lock:
                    self._release_reservation(ctx, pend)
                    pend["placed"] = False
                    if st.get("card"):
                        st["card"]["placed"] = False
                        st["card"]["status_note"] = f"Lỗi gửi: {str(exc)[:30]}"
                self._push_live_card(tg_id, table_key, force_edit=True, keep_old=True)

    def _settle_round(self, tg_id: int, table_key: str, res_data: dict[str, Any], pend: dict[str, Any] | None) -> None:
        actual = str(res_data.get("resultTruyenThong") or "").strip()
        if actual not in (config.TAI, config.XIU):
            return
        dice = res_data.get("dices") or []
        try:
            dice = [int(x) for x in dice]
        except Exception:
            dice = []
        total_pt = sum(dice) if len(dice) == 3 else None
        result_vi = ""
        md5_raw = str(res_data.get("md5Raw") or "").strip()
        valid_sides = (config.TAI, config.XIU)

        with self.lock:
            ctx = self.users.get(tg_id)
            if not ctx:
                return
            st = ctx["tables"][table_key]
            st["last_settle_ts"] = time.time()
            sid = (pend or {}).get("sid") or (parse_md5_raw_session(md5_raw) if md5_raw else None) or st.get("session_id") or "?"
            sid_str = str(sid)
            md5_before = str((pend or {}).get("md5_before") or st["last_md5_seen"].get(sid_str, "") or "")
            md5_after, md5_match = verify_md5_pair(md5_before, md5_raw) if md5_raw else ("", None)

            pass
            pred = (pend or {}).get("pred")
            p_side = float((pend or {}).get("p_side") or 0.5)
            if pred in valid_sides:
                pass

            placed = bool((pend or {}).get("placed"))
            bet_amt = int((pend or {}).get("bet") or 0)
            legs_done = list((pend or {}).get("legs") or [])
            pred_ok = None if pred not in valid_sides else (pred == actual)
            bal_before = int((pend or {}).get("balance_before") or ctx["balance"])

            if placed:
                _mg_mode = str(st.get("mg_mode") or "off")
                _mg_steps = list(st.get("mg_steps") or [])
                if pred_ok:
                    st["total_win"] += 1
                    st["win_streak"] += 1
                    st["lose_streak"] = 0
                    if _mg_mode == "win" and _mg_steps:
                        st["mg_step"] = (int(st.get("mg_step") or 0) + 1) if (int(st.get("mg_step") or 0) + 1 < len(_mg_steps)) else 0
                    elif _mg_mode == "lose":
                        st["mg_step"] = 0
                else:
                    st["total_lose"] += 1
                    st["lose_streak"] += 1
                    st["win_streak"] = 0
                    if _mg_mode == "lose" and _mg_steps:
                        st["mg_step"] = min(int(st.get("mg_step") or 0) + 1, len(_mg_steps) - 1)
                    elif _mg_mode == "win":
                        st["mg_step"] = 0

            self._release_reservation(ctx, pend)
            if pend:
                pend["done"] = True

        real_bal = self._sync_balance(ctx, force=True, min_age=0.0)
        post_bet_bal = (pend or {}).get("post_bet_balance")
        est_settled_bal = None
        if placed and bet_amt > 0:
            base_post = int(post_bet_bal) if post_bet_bal is not None else max(0, bal_before - bet_amt)
            if pred_ok:
                est_settled_bal = base_post + int(round(bet_amt * (1.0 + config.WIN_NET_RATE)))
            else:
                est_settled_bal = base_post
        if placed and real_bal is not None and (
            int(real_bal) == bal_before or (pred_ok and post_bet_bal is not None and int(real_bal) <= int(post_bet_bal))
        ):
            time.sleep(1.0)
            real_bal_2 = self._sync_balance(ctx, force=True, min_age=0.0)
            if real_bal_2 is not None:
                real_bal = real_bal_2
        if placed and est_settled_bal is not None and (
            real_bal is None or (pred_ok and post_bet_bal is not None and int(real_bal) <= int(post_bet_bal))
        ):
            real_bal = est_settled_bal
            with self.lock:
                ctx["balance"] = int(est_settled_bal)
        is_no_hu = (table_key == "tx") and (len(dice) == 3) and (dice == [1, 1, 1] or dice == [6, 6, 6])
        jackpot_won = 0
        delta: int | None = None
        if placed and real_bal is not None:
            delta = int(real_bal) - bal_before
            if is_no_hu and pred_ok and bet_amt > 0:
                payout_amt = int(round(bet_amt * (1.0 + config.WIN_NET_RATE)))
                post_bet_ref = (pend or {}).get("post_bet_balance")
                old_bal_ref = int(post_bet_ref) if post_bet_ref is not None else (bal_before - bet_amt)
                jackpot_won = max(0, int(real_bal) - payout_amt - old_bal_ref)
        elif placed:
            delta = int(round(bet_amt * config.WIN_NET_RATE)) if pred_ok else -bet_amt

        self.storage.save_bet_record(tg_id, table_key, {
            "sid": sid,
            "pred": pred,
            "res": actual,
            "dice": dice,
            "total": total_pt,
            "pred_ok": pred_ok,
            "placed": placed,
            "bet": bet_amt,
            "delta": delta,
            "md5_before": md5_before,
            "md5_raw": md5_raw,
            "md5_after": md5_after,
            "md5_match": md5_match,
            "confidence": p_side,
            "reason": (pend or {}).get("bridge", ""),
            "ts": time.time(),
        })

        with self.lock:
            st["card"] = {
                "sid": sid,
                "phase": "SETTLED",
                "pred": pred,
                "p_side": p_side,
                "actual": actual,
                "dice": dice,
                "total": total_pt,
                "pred_ok": pred_ok,
                "placed": placed,
                "bet": bet_amt,
                "legs": legs_done,
                "delta": delta,
                "md5_before": md5_before,
                "md5_raw": md5_raw,
                "md5_after": md5_after,
                "md5_match": md5_match,
                "jackpot_won": jackpot_won,
                "balance": int(real_bal if real_bal is not None else ctx["balance"]),
            }

        try:
            ai_record_outcome(table_key, sid, actual)
        except Exception:
            pass

        should_send_settle = False
        with self.lock:
            if st.get("auto") and st.get("sent_settle_sid") != sid_str:
                st["sent_settle_sid"] = sid_str
                should_send_settle = True
        if should_send_settle:
            text_s, kb_s = ui.render_live_card(table_key, st, st["card"])
            with self.lock:
                _open_mid = st.get("open_msg_id") if str(st.get("open_msg_sid") or "") == sid_str else None
                st["open_msg_id"] = None
                st["open_msg_sid"] = ""
            edited = False
            if _open_mid:
                try:
                    edited = bool(self.tg.edit_message(tg_id, int(_open_mid), text_s, kb_s))
                except Exception:
                    edited = False
            if not edited:
                self.tg.send_message(tg_id, text_s, kb_s)

    def _ws_worker(self, tg_id: int, table_key: str, gen: int) -> None:
        cfg = config.TABLES[table_key]
        ctx = self._get_user(tg_id)
        st = ctx["tables"][table_key]
        client: LC79Client | None = ctx.get("client")
        if not client or not client.jwt:
            return

        http_url = cfg["ws_url"].replace("wss://", "https://").replace("ws://", "http://")
        sio = socketio.Client(
            reconnection=True,
            reconnection_attempts=99999,
            reconnection_delay=2,
            logger=False,
            engineio_logger=False,
        )
        with self.lock:
            self.sockets[(tg_id, table_key)] = sio

        @sio.event(namespace=cfg["namespace"])
        def connect() -> None:
            with self.lock:
                if st["gen"] != gen:
                    return
                st["ws_connected"] = True
            try:
                sio.emit("get-current-my-info", namespace=cfg["namespace"])
            except Exception:
                pass

        @sio.event(namespace=cfg["namespace"])
        def disconnect() -> None:
            with self.lock:
                if st["gen"] == gen:
                    st["ws_connected"] = False

        @sio.on("new-session", namespace=cfg["namespace"])
        def on_new_session(d: dict[str, Any]) -> None:
            if st["gen"] != gen:
                return
            self._open_round(tg_id, table_key, d.get("id"), str(d.get("md5") or "").strip())

        @sio.on("tick-update", namespace=cfg["namespace"])
        def on_tick(d: dict[str, Any]) -> None:
            if st["gen"] != gen:
                return
            state_str = str(d.get("state") or "").upper()
            with self.lock:
                card = st.get("card")
                phase_changed = False
                raw_jp = d.get("jackpot")
                if raw_jp is not None:
                    try:
                        jp_val = int(float(raw_jp))
                        if jp_val > 0:
                            st["jackpot"] = jp_val
                    except Exception:
                        pass
                if card and str(card.get("sid")) == str(d.get("id") or card.get("sid")):
                    raw_tk = d.get("tick")
                    card["tick"] = raw_tk
                    if raw_tk is not None:
                        try:
                            close_tk = 19 if table_key == "tx" else (12 if table_key == "md5" else 0)
                            card["bet_remaining"] = max(0, int(raw_tk) - close_tk) if state_str == "BETTING" else 0
                        except Exception:
                            pass
                    if st.get("jackpot"):
                        card["jackpot"] = int(st["jackpot"])
                    if state_str in ("REFUNDING", "SHOW_RESULT") and card.get("phase") != state_str:
                        card["phase"] = state_str
                        phase_changed = True
            if state_str == "BETTING":
                new_sid = d.get("id")
                cur_pend = st.get("pending")
                if new_sid and (not cur_pend or str(cur_pend.get("sid")) != str(new_sid)):
                    self._open_round(tg_id, table_key, new_sid)
                self._try_place_bet(tg_id, table_key, sio)
                # Strict anti-spam: send EXACTLY 1 open-round message per session (no 2.5s tick edits!)
                should_send_open = False
                with self.lock:
                    pend_now = st.get("pending")
                    card_now = st.get("card")
                    sid_now = str((card_now or {}).get("sid") or "")
                    already_sent = (st.get("sent_open_sid") == sid_now)
                    waiting_delay = bool(card_now) and "chờ " in str(card_now.get("status_note") or "").lower()
                    # Send immediately when bet is placed, skipped, low-bal locked, or not waiting on bet delay
                    ready_to_send = bool(pend_now) and (
                        bool(pend_now.get("placed"))
                        or bool(pend_now.get("skipped"))
                        or bool(st.get("low_bal_locked"))
                        or (not waiting_delay and bool(pend_now.get("sent")))
                    )
                    if st.get("auto") and card_now and sid_now and not already_sent and ready_to_send:
                        st["sent_open_sid"] = sid_now
                        st["open_msg_id"] = None
                        st["open_msg_sid"] = sid_now
                        _cur_bal = int(ctx["balance"])
                        if pend_now and int(pend_now.get("bet") or 0) > 0 and (pend_now.get("sent") or pend_now.get("placed")):
                            _bet_now = int(pend_now["bet"])
                            _bal_ref = int(pend_now.get("balance_before") or _cur_bal)
                            card_now["balance_before"] = _bal_ref
                            if pend_now.get("post_bet_balance") is not None:
                                _cur_bal = int(pend_now["post_bet_balance"])
                            else:
                                _cur_bal = max(0, _bal_ref - _bet_now)
                                ctx["balance"] = _cur_bal
                            card_now["placed"] = True
                            card_now["bet"] = _bet_now
                        card_now["balance"] = _cur_bal
                        should_send_open = True
                if should_send_open:
                    text_msg, kb_msg = ui.render_live_card(table_key, st, st["card"])
                    _osid = str((st.get("card") or {}).get("sid") or "")

                    def _send_and_track_open(t_msg: str = text_msg, k_msg: Any = kb_msg, s_id: str = _osid) -> None:
                        mid = self.tg.send_message(tg_id, t_msg, k_msg)
                        if mid:
                            with self.lock:
                                st["open_msg_id"] = mid
                                st["open_msg_sid"] = s_id

                    threading.Thread(target=_send_and_track_open, daemon=True).start()

        @sio.on("jackpot-update", namespace=cfg["namespace"])
        def on_jackpot(d: dict[str, Any]) -> None:
            if st["gen"] != gen or not isinstance(d, dict):
                return
            try:
                val = int(float(d.get("amount") or 0))
                if val > 0:
                    with self.lock:
                        st["jackpot"] = val
                        if st.get("card"):
                            st["card"]["jackpot"] = val
                    # Jackpot updated silently in memory (no spam edits)
            except Exception:
                pass

        @sio.on("your-info", namespace=cfg["namespace"])
        def on_your_info(d: dict[str, Any]) -> None:
            if st["gen"] != gen or not isinstance(d, dict):
                return
            if "balance" in d and d["balance"] is not None:
                try:
                    self._apply_balance(ctx, int(float(d["balance"])))
                except Exception:
                    pass

        @sio.on("won-jackpot", namespace=cfg["namespace"])
        def on_won_jackpot(d: dict[str, Any]) -> None:
            if st["gen"] != gen or not isinstance(d, dict):
                return
            if "balance" in d and d["balance"] is not None:
                try:
                    self._apply_balance(ctx, int(float(d["balance"])))
                except Exception:
                    pass

        @sio.on("your-current-session-info", namespace=cfg["namespace"])
        def on_cur_sess_info(d: dict[str, Any]) -> None:
            if st["gen"] != gen or not isinstance(d, dict):
                return
            bal_v = d.get("balance")
            if bal_v is not None:
                try:
                    self._apply_balance(ctx, int(float(bal_v)))
                except Exception:
                    pass

        @sio.on("exception", namespace=cfg["namespace"])
        def on_ws_exception(e: Any) -> None:
            if st["gen"] != gen:
                return
            msg = str(e.get("message") if isinstance(e, dict) else e or "").strip()
            code = e.get("status") if isinstance(e, dict) else None
            with self.lock:
                pend = st.get("pending")
                if pend and pend.get("sent") and not pend.get("placed"):
                    self._release_reservation(ctx, pend)
                    pend["sent"] = False
                    if st.get("card"):
                        if "insufficient" in msg.lower() or code == 412:
                            st["card"]["status_note"] = "Không đủ số dư để đặt cược"
                        else:
                            st["card"]["status_note"] = (msg or "Lỗi đặt cược")[:60]

        @sio.on("won-session", namespace=cfg["namespace"])
        def on_won_session(d: dict[str, Any]) -> None:
            if st["gen"] != gen or not isinstance(d, dict):
                return
            if "balance" in d and d["balance"] is not None:
                try:
                    self._apply_balance(ctx, int(float(d["balance"])))
                except Exception:
                    pass

        @sio.on("bet-result", namespace=cfg["namespace"])
        def on_bet_result(d: dict[str, Any]) -> None:
            if st["gen"] != gen or not isinstance(d, dict):
                return
            if "postBalance" in d:
                try:
                    bal = int(float(d["postBalance"]))
                    self._apply_balance(ctx, bal)
                    with self.lock:
                        pend = st.get("pending")
                        if pend:
                            self._release_reservation(ctx, pend)
                            if pend.get("sent") and not pend.get("placed"):
                                pend["placed"] = True
                                pend["post_bet_balance"] = bal
                                st["day_bet"] += pend["bet"]
                            if st.get("card"):
                                st["card"]["placed"] = True
                                if pend and int(pend.get("bet") or 0) > 0:
                                    st["card"]["bet"] = int(pend["bet"])
                                st["card"]["balance"] = bal
                                st["card"]["status_note"] = ""
                except Exception:
                    pass
                should_send_bet_msg = False
                edit_open_mid = None
                _bsid = ""
                with self.lock:
                    card_now = st.get("card")
                    sid_now = str((card_now or {}).get("sid") or "")
                    _bsid = sid_now
                    if st.get("auto") and card_now and sid_now:
                        card_now["balance"] = int(ctx["balance"])
                        if st.get("sent_open_sid") != sid_now:
                            st["sent_open_sid"] = sid_now
                            st["open_msg_id"] = None
                            st["open_msg_sid"] = sid_now
                            should_send_bet_msg = True
                        elif st.get("open_msg_id") and st.get("open_msg_sid") == sid_now:
                            edit_open_mid = int(st["open_msg_id"])
                if should_send_bet_msg:
                    text_msg, kb_msg = ui.render_live_card(table_key, st, st["card"])

                    def _send_and_track_bet(t_msg: str = text_msg, k_msg: Any = kb_msg, s_id: str = _bsid) -> None:
                        mid = self.tg.send_message(tg_id, t_msg, k_msg)
                        if mid:
                            with self.lock:
                                st["open_msg_id"] = mid
                                st["open_msg_sid"] = s_id

                    threading.Thread(target=_send_and_track_bet, daemon=True).start()
                elif edit_open_mid:
                    text_msg, kb_msg = ui.render_live_card(table_key, st, st["card"])
                    threading.Thread(
                        target=self.tg.edit_message,
                        args=(tg_id, edit_open_mid, text_msg, kb_msg),
                        daemon=True,
                    ).start()

        @sio.on("session-result", namespace=cfg["namespace"])
        def on_result(d: dict[str, Any]) -> None:
            if st["gen"] != gen:
                return
            with self.lock:
                pend = st.get("pending")
                st["pending"] = None
            threading.Thread(
                target=self._settle_round, args=(tg_id, table_key, d, pend), daemon=True
            ).start()

        try:
            sio.connect(
                http_url,
                socketio_path=cfg["ws_path"],
                namespaces=[cfg["namespace"]],
                transports=["websocket"],
                auth={"token": client.jwt},
                headers={
                    "User-Agent": config.LC79_HEADERS["User-Agent"],
                    "Origin": cfg["origin"],
                    "Referer": cfg["origin"] + "/",
                },
            )
            sio.wait()
        except Exception as exc:
            log.warning("WS %s err: %s", table_key, str(exc)[:100])
            with self.lock:
                if st["gen"] == gen:
                    st["ws_connected"] = False

    def _sync_worker(self, tg_id: int, table_key: str, gen: int) -> None:
        ctx = self._get_user(tg_id)
        st = ctx["tables"][table_key]
        last_hist = 0.0
        while self.running and st["running"] and st["gen"] == gen:
            try:
                now = time.time()
                old_bal = int(ctx["balance"])
                new_bal = self._sync_balance(ctx, force=True)
                if new_bal is not None and int(new_bal) != old_bal:
                    if st.get("card_msg_id"):
                        self._push_live_card(tg_id, table_key, force_edit=True)

                if now - last_hist >= config.SYNC_INTERVAL:
                    rows = fetch_history(table_key, config.MAX_HISTORY)
                    if rows:
                        with self.lock:
                            pass
                    last_hist = now
            except Exception:
                pass
            time.sleep(config.BALANCE_SYNC_INTERVAL)

    def _send_deposit_qr(self, tg_id: int, amount: int) -> None:
        ctx = self._get_user(tg_id)
        client: LC79Client | None = ctx.get("client")
        if not client:
            self.tg.send_message(tg_id, "⚠️ Vui lòng /login trước.")
            return

        key = (tg_id, int(amount))
        with self.deposit_lock:
            cached = self.deposit_cache.get(key)
        now = time.time()
        if cached:
            dep = cached["deposit"]
            remain = (float(dep["created_at"]) + int(dep["expired"])) - now
            if remain >= config.QR_CACHE_MIN_REMAINING:
                with self.deposit_lock:
                    old_qr_id = self.last_qr_msg.pop(tg_id, None)
                if old_qr_id:
                    self.tg.delete_message(tg_id, old_qr_id)
                caption, kb = ui.render_deposit_qr_caption(dep)
                sent_id = self.tg.send_photo(tg_id, cached["png"], caption, kb, filename=f"qr_{amount}.png")
                if sent_id:
                    with self.deposit_lock:
                        self.last_qr_msg[tg_id] = sent_id
                else:
                    sent_id = self.tg.send_message(tg_id, caption, kb)
                self._start_deposit_watcher(tg_id, dep, sent_id)
                return

        wait_id = self.tg.send_message(tg_id, f"⏳ Đang tạo QR <code>{ui.fmt(amount)}đ</code>...")
        try:
            deposit = client.create_deposit(amount)
            png = build_qr_png(deposit)
            caption, kb = ui.render_deposit_qr_caption(deposit)
            with self.deposit_lock:
                self.deposit_cache[key] = {"deposit": deposit, "png": png}
                old_qr_id = self.last_qr_msg.pop(tg_id, None)
            if wait_id:
                self.tg.delete_message(tg_id, wait_id)
            if old_qr_id:
                self.tg.delete_message(tg_id, old_qr_id)
            sent_id = self.tg.send_photo(tg_id, png, caption, kb, filename=f"qr_nap_{amount}.png")
            if sent_id:
                with self.deposit_lock:
                    self.last_qr_msg[tg_id] = sent_id
            else:
                self.tg.send_message(tg_id, caption, kb)
            self._start_deposit_watcher(tg_id, deposit, sent_id)
        except Exception as exc:
            msg = f"❌ <b>Lỗi tạo QR:</b> {ui.esc(str(exc)[:180])}"
            kb = ui.markup([[ui.btn("🔄 Thử lại", "wallet:deposit", style=ui.BLUE), ui.btn("🏠 Menu", "menu:home", style=ui.RED)]])
            if wait_id:
                self.tg.edit_message(tg_id, wait_id, msg, kb)
            else:
                self.tg.send_message(tg_id, msg, kb)

    @staticmethod
    def _is_deposit_success(status: str) -> bool:
        s = str(status or "").strip().lower()
        return any(k in s for k in ("thành công", "thanh cong", "success", "hoàn tất", "completed"))

    @staticmethod
    def _match_deposit_record(rec: dict[str, Any], deposit: dict[str, Any], seen_ids: set[str]) -> bool:
        if not LC79BotApp._is_deposit_success(rec.get("status", "")):
            return False
        rid = str(rec.get("id") or "")
        rec_amt = int(rec.get("amount") or 0)
        dep_amt = int(deposit.get("amount") or 0)
        rec_content = str(rec.get("content") or "").strip().upper().replace(" CK", "").strip()
        dep_content = str(deposit.get("content") or deposit.get("msg") or "").strip().upper().replace(" CK", "").strip()
        if rec_content and dep_content and (rec_content in dep_content or dep_content in rec_content):
            return True
        if rid and rid not in seen_ids and dep_amt > 0 and rec_amt == dep_amt:
            return True
        return False

    def _start_deposit_watcher(self, tg_id: int, deposit: dict[str, Any], qr_msg_id: int | None) -> None:
        with self.lock:
            gen = int(self.deposit_watch_gen.get(tg_id) or 0) + 1
            self.deposit_watch_gen[tg_id] = gen
        threading.Thread(
            target=self._watch_deposit_qr,
            args=(tg_id, dict(deposit), qr_msg_id, gen),
            daemon=True,
        ).start()

    def _watch_deposit_qr(self, tg_id: int, deposit: dict[str, Any], qr_msg_id: int | None, gen: int) -> None:
        ctx = self.users.get(tg_id)
        if not ctx:
            return
        client: LC79Client | None = ctx.get("client")
        if not client:
            return

        seen_ids: set[str] = set()
        try:
            for r in client.get_deposit_history(limit=10):
                if self._is_deposit_success(r.get("status", "")) and r.get("id"):
                    seen_ids.add(str(r["id"]))
        except Exception:
            pass

        deadline = float(deposit.get("created_at") or time.time()) + int(deposit.get("expired") or 300)
        dep_amt = int(deposit.get("amount") or 0)

        while self.running and time.time() < deadline:
            time.sleep(15)
            with self.lock:
                if self.deposit_watch_gen.get(tg_id) != gen:
                    return
                ctx = self.users.get(tg_id)
                if not ctx or ctx.get("client") is not client:
                    return
            try:
                rows = client.get_deposit_history(limit=10)
            except Exception:
                continue
            matched = next((r for r in rows if self._match_deposit_record(r, deposit, seen_ids)), None)
            if matched:
                with self.deposit_lock:
                    if qr_msg_id:
                        self.tg.delete_message(tg_id, int(qr_msg_id))
                    if self.last_qr_msg.get(tg_id) == qr_msg_id:
                        self.last_qr_msg.pop(tg_id, None)
                    self.deposit_cache.pop((tg_id, dep_amt), None)
                bal = self._sync_balance(ctx, force=True)
                bal_txt = f"{ui.fmt(int(bal))}đ" if bal is not None else f"{ui.fmt(int(ctx.get('balance') or 0))}đ"
                amt_ok = int(matched.get("amount") or dep_amt)
                content_ok = str(matched.get("content") or deposit.get("content") or "").strip()
                self.tg.send_message(
                    tg_id,
                    f"✅ <b>NẠP TIỀN THÀNH CÔNG</b>\n"
                    f"• Số tiền: <b><code>+{ui.fmt(amt_ok)}đ</code></b>\n"
                    + (f"• Nội dung: <code>{ui.esc(content_ok)}</code>\n" if content_ok else "")
                    + f"• Số dư mới: <b><code>{bal_txt}</code></b>",
                )
                return

        with self.deposit_lock:
            if self.deposit_watch_gen.get(tg_id) == gen:
                self.deposit_cache.pop((tg_id, dep_amt), None)

    @staticmethod
    def _classify_withdraw_status(status: str) -> str | None:
        s = str(status or "").strip().lower()
        if any(k in s for k in ("thành công", "thanh cong", "success", "hoàn tất", "completed")):
            return "success"
        if any(k in s for k in ("thất bại", "that bai", "từ chối", "tu choi", "hủy", "huy", "fail", "reject", "cancel")):
            return "failed"
        return None

    @staticmethod
    def _match_withdraw_record(rec: dict[str, Any], amount: int, seen_ids: set[str]) -> str | None:
        rid = str(rec.get("id") or "")
        if not rid or rid in seen_ids:
            return None
        if int(rec.get("amount") or 0) != int(amount):
            return None
        return LC79BotApp._classify_withdraw_status(rec.get("status", ""))

    def _start_withdraw_watcher(self, tg_id: int, res: dict[str, Any], pending_msg_id: int | None = None) -> None:
        with self.lock:
            gen = int(self.withdraw_watch_gen.get(tg_id) or 0) + 1
            self.withdraw_watch_gen[tg_id] = gen
        threading.Thread(
            target=self._watch_withdraw,
            args=(tg_id, dict(res), pending_msg_id, gen),
            daemon=True,
        ).start()

    def _watch_withdraw(self, tg_id: int, res: dict[str, Any], pending_msg_id: int | None, gen: int) -> None:
        ctx = self.users.get(tg_id)
        if not ctx:
            return
        client: LC79Client | None = ctx.get("client")
        if not client:
            return

        wd_amt = int(res.get("amount") or 0)
        seen_ids: set[str] = set()
        try:
            for r in client.get_withdraw_history(limit=10):
                if r.get("id") and self._classify_withdraw_status(r.get("status", "")) is not None:
                    seen_ids.add(str(r["id"]))
        except Exception:
            pass

        deadline = time.time() + 900
        while self.running and time.time() < deadline:
            time.sleep(15)
            with self.lock:
                if self.withdraw_watch_gen.get(tg_id) != gen:
                    return
                ctx = self.users.get(tg_id)
                if not ctx or ctx.get("client") is not client:
                    return
            try:
                rows = client.get_withdraw_history(limit=10)
            except Exception:
                continue
            for r in rows:
                outcome = self._match_withdraw_record(r, wd_amt, seen_ids)
                if outcome is None:
                    continue
                if pending_msg_id:
                    self.tg.delete_message(tg_id, int(pending_msg_id))
                bal = self._sync_balance(ctx, force=True)
                bal_txt = f"{ui.fmt(int(bal))}đ" if bal is not None else f"{ui.fmt(int(ctx.get('balance') or 0))}đ"
                bank_lbl = f"{ui.esc(res.get('bank') or '')} ••••{ui.esc(res.get('account_tail') or '')}"
                if outcome == "success":
                    self.tg.send_message(
                        tg_id,
                        f"✅ <b>RÚT TIỀN THÀNH CÔNG</b>\n"
                        f"• Số tiền: <b><code>{ui.fmt(wd_amt)}đ</code></b>\n"
                        f"• Ngân hàng: <b>{bank_lbl}</b>\n"
                        f"• Số dư hiện tại: <b><code>{bal_txt}</code></b>",
                    )
                else:
                    reason = str(r.get("reason") or r.get("status") or "Bị từ chối").strip()
                    self.tg.send_message(
                        tg_id,
                        f"❌ <b>RÚT TIỀN THẤT BẠI</b>\n"
                        f"• Số tiền: <b><code>{ui.fmt(wd_amt)}đ</code></b>\n"
                        f"• Lý do: <i>{ui.esc(reason[:160])}</i>\n"
                        f"• Số dư hiện tại: <b><code>{bal_txt}</code></b>",
                    )
                return

    def _show_home(self, tg_id: int, msg_id: int | None = None, *, refresh_api: bool = False) -> None:
        ctx = self._get_user(tg_id)
        ctx["is_vip"] = True
        ctx["is_admin"] = self._is_admin(tg_id)
        if not ctx.get("client"):
            tg_info = {
                "id": tg_id,
                "name": ctx.get("tg_name") or "",
                "username": ctx.get("tg_username") or "",
                "is_vip": True,
                "is_admin": ctx.get("is_admin", False),
            }
            text, kb = ui.render_welcome_logged_out(tg_info)
        else:
            if refresh_api:
                try:
                    self._sync_balance(ctx, force=True)
                except Exception:
                    pass
            text, kb = ui.render_home(ctx)
        if msg_id:
            ok = self.tg.edit_message(tg_id, msg_id, text, kb)
            if ok:
                ctx["home_msg_id"] = msg_id
                return
        sent_id = self.tg.send_message(tg_id, text, kb)
        if sent_id:
            ctx["home_msg_id"] = sent_id

    def _show_withdraw(self, tg_id: int, msg_id: int | None = None) -> None:
        ctx = self._get_user(tg_id)
        client: LC79Client | None = ctx.get("client")
        if not client:
            self._show_home(tg_id, msg_id)
            return
        try:
            self._sync_balance(ctx, force=True)
            banks = client.get_linked_banks()
            wcfg = client.get_withdraw_config()
            try:
                hist = client.get_withdraw_history(4)
            except Exception:
                hist = []
            text, kb = ui.render_withdraw_menu(ctx["balance"], banks, wcfg, hist)
        except Exception as exc:
            text = f"❌ <b>Lỗi tải rút tiền:</b> {ui.esc(str(exc)[:180])}"
            kb = ui.markup([[ui.btn("🔄 Thử lại", "wallet:withdraw", style=ui.BLUE), ui.btn("🏠 Menu", "menu:home", style=ui.RED)]])
        if msg_id:
            self.tg.edit_message(tg_id, msg_id, text, kb)
        else:
            self.tg.send_message(tg_id, text, kb)


    def _parse_manual_bet_cmd(self, raw_text: str) -> tuple[str, int, str] | None:
        m = re.match(
            r"^/?(t|tai|tài|x|xiu|xỉu)\s+"
            r"([0-9][0-9.,]*\s*(?:k|m|tr|b|đ|d|vnd)?)"
            r"(?:\s+(md5|txmd5|tx|thuong|thường))?$",
            str(raw_text or "").strip().lower(),
        )
        if not m:
            return None
        side_raw, amt_raw, tbl_raw = m.group(1), m.group(2), (m.group(3) or "").replace(" ", "")
        side_map = {
            "t": "TAI", "tai": "TAI", "tài": "TAI",
            "x": "XIU", "xiu": "XIU", "xỉu": "XIU",
        }
        side = side_map[side_raw]
        try:
            amt = parse_amount(amt_raw)
        except Exception:
            return None
        if tbl_raw in ("tx", "thuong", "thường"):
            tbl = "tx"
        else:
            tbl = "md5"
        return side, int(amt), tbl

    def _handle_manual_bet(self, tg_id: int, side: str, amt: int, table_key: str) -> None:
        ctx = self._get_user(tg_id)
        if not ctx.get("client"):
            self.tg.send_message(tg_id, f"🔐 Bạn chưa đăng nhập {config.BOT_BRAND}. Bấm /start để đăng nhập.")
            return
        if amt < 1000:
            self.tg.send_message(tg_id, "⚠️ Mức cược tối thiểu là <code>1.000 VNĐ</code> (ví dụ: <code>t 1k md5</code>).")
            return
        avail = int(ctx.get("balance") or 0) - int(ctx.get("reserved_bets") or 0)
        if avail > 0 and amt > avail:
            self.tg.send_message(
                tg_id,
                f"⚠️ Số dư khả dụng không đủ (còn <code>{ui.fmt(avail)} VNĐ</code>).",
            )
            return
        cfg = config.TABLES[table_key]
        st = ctx["tables"][table_key]
        prev_auto = bool(st.get("auto"))
        if not st.get("running"):
            ok_run, err_run = self._ensure_table_running(tg_id, table_key)
            if not ok_run:
                self.tg.send_message(tg_id, f"❌ Không kết nối được bàn <b>{cfg['label']}</b>: {ui.esc(err_run)}")
                return
            st["auto"] = prev_auto

        sio = None
        for _ in range(25):
            sio = self.sockets.get((tg_id, table_key))
            if sio is not None and getattr(sio, "connected", False):
                break
            time.sleep(0.1)
        if sio is None or not getattr(sio, "connected", False):
            self.tg.send_message(tg_id, f"⚠️ Bàn <b>{cfg['label']}</b> đang kết nối, thử gửi lại sau 1 giây nhé.")
            return

        side_lbl = {"TAI": "TÀI", "XIU": "XỈU", "CHAN": "CHẴN", "LE": "LẺ"}.get(side, side)
        sid = st.get("session_id") or "?"
        done_ev = threading.Event()
        result: dict[str, Any] = {"ok": True, "msg": ""}

        def _ack(*args: Any) -> None:
            data = args[0] if args else None
            if isinstance(data, dict) and (
                bool(data.get("error"))
                or data.get("success") is False
                or data.get("status") in (False, 0, "error", "fail", "failed")
            ):
                result["ok"] = False
                result["msg"] = str(data.get("message") or data.get("error") or "Server từ chối lệnh")[:80]
            done_ev.set()

        try:
            sio.emit(
                "bet",
                {"type": side, "amount": int(amt)},
                namespace=cfg["namespace"],
                callback=_ack,
            )
            done_ev.wait(timeout=3.5)
        except Exception as exc:
            self.tg.send_message(tg_id, f"❌ Lỗi đặt cược: <code>{ui.esc(str(exc)[:120])}</code>")
            return

        if result["ok"]:
            time.sleep(0.4)
            real_bal = self._sync_balance(ctx, force=True)
            bal_now = int(real_bal) if real_bal is not None else int(ctx.get("balance") or 0)
            self.tg.send_message(
                tg_id,
                f"✅ <b>ĐẶT TAY THÀNH CÔNG</b>\n"
                f"• Bàn: <b>{cfg['label']}</b> (Phiên <code>#{sid}</code>)\n"
                f"• Cửa: <b>{side_lbl}</b> · Tiền: <code>{ui.fmt(amt)} VNĐ</code>\n"
                f"• 💰 Số dư thực: <code>{ui.fmt(bal_now)} VNĐ</code>",
            )
        else:
            self.tg.send_message(
                tg_id,
                f"❌ <b>Đặt tay thất bại</b> ({cfg['label']} · {side_lbl} {ui.fmt(amt)} VNĐ): {ui.esc(result['msg'])}",
            )

    def handle_message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        # Im lặng tuyệt đối trong nhóm / kênh — không hiện hay phản hồi lệnh
        if str(chat.get("type") or "private") != "private":
            return
        tg_id = int(chat.get("id") or 0)
        if not tg_id or not self._allowed(tg_id):
            return
        text = str(msg.get("text") or "").strip()
        caption = str(msg.get("caption") or "").strip()
        photos = msg.get("photo") or []
        msg_id = int(msg.get("message_id") or 0)
        ctx = self._get_user(tg_id)
        _from_user = msg.get("from") or chat
        self._capture_tg_profile(ctx, _from_user)
        if self._is_admin(tg_id) and _from_user.get("username"):
            config.set_admin_username(str(_from_user.get("username")))
        if not self.has_any_api() and not self._is_admin(tg_id):
            self.tg.send_message(
                tg_id,
                "🛠️ <b>Bot đang bảo trì API, xin vui lòng thử lại sau.</b>",
            )
            return
        if not self._is_admin(tg_id):
            missing = self._missing_required_groups(tg_id)
            if missing:
                self._send_join_prompt(tg_id, missing, reason="missing")
                return
        if self.is_maintenance() and not self._is_admin(tg_id):
            self.tg.send_message(
                tg_id,
                "🛠️ <b>BẢO TRÌ BOT</b>\n\n"
                "Hệ thống đang tạm dừng để bảo trì và nâng cấp.\n"
                "⏳ Vui lòng quay lại sau khi bot thông báo mở lại!",
            )
            return
        cur_state = ctx.get("input_state") or {}
        doc = msg.get("document") or None
        if doc and cur_state.get("kind") == "admin_restore" and self._is_admin(tg_id):
            ctx["input_state"] = None
            fid = str(doc.get("file_id") or "")
            fname = str(doc.get("file_name") or "backup.zip")
            self._handle_restore_upload(tg_id, fid, fname)
            return
        if photos:
            best_fid = str(photos[-1].get("file_id") or "")
            if best_fid and cur_state.get("kind") == "fb_photos":
                with self.lock:
                    cur_photos = list(cur_state.get("photos") or [])
                    cur_photos.append(best_fid)
                    cur_state["photos"] = cur_photos
                    cnt = len(cur_photos)
                    status_mid = cur_state.get("status_msg_id")
                ack_txt = (
                    f"⭐ <b>GỬI FEEDBACK — BƯỚC 1/2</b>\n\n"
                    f"✅ Đã nhận <b>{cnt} ảnh</b>!\n"
                    f"Gửi thêm ảnh nếu muốn, hoặc bấm <b>➡️ Xong bước 1</b> để nhập mô tả."
                )
                ack_kb = ui.markup([
                    [ui.btn("➡️ Xong bước 1 (Nhập mô tả)", "fb:step2", style=ui.GREEN)],
                    [ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)],
                ])
                edited = False
                if status_mid:
                    edited = self.tg.edit_message(tg_id, int(status_mid), ack_txt, ack_kb)
                if not edited:
                    new_mid = self.tg.send_message(tg_id, ack_txt, ack_kb)
                    if new_mid:
                        with self.lock:
                            cur_state["status_msg_id"] = int(new_mid)
                return
            if best_fid and cur_state.get("kind") == "admin_broadcast" and self._is_admin(tg_id):
                ctx["input_state"] = None
                self._start_broadcast(tg_id, text=caption, photo_file_id=best_fid)
                return
        if not text:
            return
        ok_spam, ban_s = self._check_spam(tg_id, f"msg:{text.split()[0].lower()[:24]}")
        if not ok_spam:
            if ban_s:
                self.tg.send_message(tg_id, f"🚫 Bạn thao tác quá nhanh, bot tạm khóa <b>{ban_s} giây</b> để tránh spam.")
            return

        if not text.startswith("/") and self.utils.has_pending_input(tg_id):
            self.utils.handle_input(
                tg_id, text,
                send_fn=self.tg.send_message,
                delete_msg_fn=self.tg.delete_message,
                msg_id=msg_id,
                prefix="ut",
            )
            return
        state = ctx.get("input_state")
        if state and not text.startswith("/"):
            self._handle_stateful_input(tg_id, msg_id, text, state)
            return

        low_txt = text.lower().strip()
        manual = self._parse_manual_bet_cmd(low_txt)
        if manual is not None:
            m_side, m_amt, m_tbl = manual
            self._handle_manual_bet(tg_id, m_side, m_amt, m_tbl)
            return
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in ("/start", "/menu"):
            ctx["input_state"] = None
            if cmd == "/start":
                self.storage.touch_user(tg_id)
            if not ctx.get("client") and msg_id:
                ctx.setdefault("auth_msg_ids", []).append(msg_id)
            self._show_home(tg_id, refresh_api=bool(ctx.get("client")))
        elif cmd in ("/stats", "/thongke"):
            stats = self.storage.get_bet_stats(tg_id, None)
            recent = self.storage.get_recent_bets(tg_id, None, limit=30)
            t, kb = ui.render_stats(stats, recent, scope="all")
            self.tg.send_message(tg_id, t, kb)
        elif cmd in ("/help", "/hdsd"):
            t, kb = ui.render_help()
            self.tg.send_message(tg_id, t, kb)
        elif cmd == "/login":
            ctx["input_state"] = {"kind": "login_user"}
            m_list = ctx.setdefault("auth_msg_ids", [])
            if msg_id:
                m_list.append(msg_id)
            if ctx.get("home_msg_id"):
                m_list.append(int(ctx["home_msg_id"]))
            pid = self.tg.send_message(
                tg_id,
                f"🔐 <b>ĐĂNG NHẬP {config.BOT_BRAND}</b>\n\nNhập <b>tên tài khoản</b>:",
                ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
            )
            if pid:
                m_list.append(pid)
        elif cmd == "/nap":
            if not ctx.get("client"):
                self._show_home(tg_id)
                return
            parts = text.split()
            if len(parts) >= 2:
                try:
                    amt = parse_amount(parts[1])
                    if amt >= config.MIN_DEPOSIT_BANK:
                        self._send_deposit_qr(tg_id, amt)
                        return
                except ValueError:
                    pass
            self._sync_balance(ctx)
            t, kb = ui.render_deposit_menu(ctx["balance"])
            self.tg.send_message(tg_id, t, kb)
        elif cmd == "/rut":
            self._show_withdraw(tg_id)
        elif low_txt in ("tx on", "/tx on", "md5 on", "/md5 on"):
            if not ctx.get("client"):
                self._show_home(tg_id)
                return
            tbl = "tx" if "tx" in low_txt else "md5"
            self._ensure_table_running(tg_id, tbl)
            self._push_live_card(tg_id, tbl, force_new=True)
            return
        elif low_txt in ("tx off", "/tx off", "md5 off", "/md5 off"):
            tbl = "tx" if "tx" in low_txt else "md5"
            ctx["tables"][tbl]["auto"] = False
            self.tg.send_message(tg_id, f"🛑 Đã tắt Auto bàn <b>{config.TABLES[tbl]['label']}</b>.")
            self._show_home(tg_id, refresh_api=True)
            return
        elif cmd in ("/md5", "/tx"):
            if not ctx.get("client"):
                self._show_home(tg_id)
                return
            tbl = cmd.lstrip("/")
            self._ensure_table_running(tg_id, tbl)
            self._push_live_card(tg_id, tbl, force_new=True)
        elif cmd == "/tienich":
            if self.utils.has_access(tg_id):
                t, kb = self.utils.render_utils_hub(prefix="ut")
            else:
                t, kb = self.utils.render_paywall_prompt(prefix="ut")
            self.tg.send_message(tg_id, t, kb)
            return
        elif cmd == "/logtele":
            if not self._is_admin(tg_id):
                return
            t, kb = self.utils.render_tg_accounts(prefix="ut")
            self.tg.send_message(tg_id, t, kb)
            return
        elif cmd == "/checkin":
            if not self._is_admin(tg_id):
                return
            self.tg.send_message(tg_id, "⏳ Đang chạy check-in tất cả TK Tele...")
            threading.Thread(target=self.utils.run_checkin_all, kwargs={"notify_chat": tg_id}, daemon=True).start()
            return
        elif cmd in ("/xs", "/xsmb", "/xsmt", "/xsmn"):
            self.tg.send_message(tg_id, "ℹ️ Chức năng xổ số đã được gỡ bỏ.")
            return
        elif cmd in ("/feedback", "/fb"):
            self._start_feedback(tg_id)
            return
        elif cmd == "/backup":
            self.tg.send_message(tg_id, "ℹ️ Đã gỡ chức năng sao lưu/xuất dữ liệu.")
            return
        elif False:
            if not self._is_admin(tg_id):
                return
            self._send_db_backup(tg_id)
            return
        elif cmd == "/restore":
            self.tg.send_message(tg_id, "ℹ️ Đã gỡ chức năng sao lưu/xuất dữ liệu.")
            return
        elif False:
            if not self._is_admin(tg_id):
                return
            self._prompt_restore(tg_id)
            return
        elif cmd == "/broadcast":
            if not self._is_admin(tg_id):
                return
            self._prompt_broadcast(tg_id)
            return
        elif cmd == "/apilink":
            if not self._is_admin(tg_id):
                return
            import os as _os
            base_url = (_os.environ.get("RENDER_EXTERNAL_URL") or "https://auto-ome0.onrender.com").rstrip("/")
            self.tg.send_message(
                tg_id,
                f"📡 <b>LINK JSON DỰ ĐOÁN NGẦM 24/7 (100 PHIÊN GẦN NHẤT)</b>\n\n"
                f"• <b>Bàn Hũ (TX):</b> <code>{base_url}/api/tx</code>\n"
                f"• <b>TX MD5:</b> <code>{base_url}/api/md5</code>\n"
                f"• <b>Gộp cả 2 bàn:</b> <code>{base_url}/api/all</code>",
            )
            return
        elif cmd in ("/setnhom", "/themnhom") and self._is_admin(tg_id):
            parts = text.split(maxsplit=2)
            if len(parts) < 2:
                self.tg.send_message(tg_id, "Cú pháp: <code>/setnhom &lt;link_nhóm&gt; [chat_id]</code>")
                return
            ok, note = self._add_required_group(parts[1], parts[2] if len(parts) > 2 else "")
            self.tg.send_message(tg_id, ("✅ " if ok else "⚠️ ") + note)
            t, kb = ui.render_admin_groups(self.storage.get_required_groups())
            self.tg.send_message(tg_id, t, kb)
            return
        elif cmd == "/delnhom" and self._is_admin(tg_id):
            parts = text.split(maxsplit=1)
            groups = self.storage.get_required_groups()
            if len(parts) < 2 or not parts[1].strip().isdigit():
                self.tg.send_message(tg_id, "Cú pháp: <code>/delnhom &lt;số_thứ_tự&gt;</code>")
                return
            idx = int(parts[1].strip())
            if 1 <= idx <= len(groups):
                groups.pop(idx - 1)
                self.storage.set_required_groups(groups)
                self.tg.send_message(tg_id, f"✅ Đã xoá Nhóm {idx}.")
            else:
                self.tg.send_message(tg_id, "⚠️ Số thứ tự nhóm không hợp lệ.")
            t, kb = ui.render_admin_groups(self.storage.get_required_groups())
            self.tg.send_message(tg_id, t, kb)
            return
        elif cmd == "/setapi":
            if not self._is_admin(tg_id):
                return
            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                cur_tx = self.storage.get_api_url("tx") or "chưa đặt"
                cur_md5 = self.storage.get_api_url("md5") or "chưa đặt"
                self.tg.send_message(
                    tg_id,
                    "🔗 <b>CÀI API NGOÀI</b>\n"
                    f"• TX: <code>{ui.esc(cur_tx)}</code>\n"
                    f"• MD5: <code>{ui.esc(cur_md5)}</code>\n\n"
                    "Gửi: <code>/setapi https://ten-server-cua-ban.onrender.com</code>\n"
                    "Hoặc gõ <code>/setapi off</code> để quay về thuật toán nội bộ.",
                )
                return
            wait_id = self.tg.send_message(tg_id, "⏳ Đang kiểm tra kết nối & định dạng JSON API...")
            _, reply_txt = self._apply_api_urls_from_text(parts[1])
            if wait_id:
                self.tg.edit_message(tg_id, wait_id, reply_txt)
            else:
                self.tg.send_message(tg_id, reply_txt)
            return
        elif cmd == "/dao":
            if not self._is_admin(tg_id):
                return
            new_inv = not self.is_invert_mode()
            self.storage.set_invert_mode(new_inv)
            self.tg.send_message(
                tg_id,
                f"{'🔁 <b>ĐÃ BẬT ĐẢO CẦU</b> (Tài ↔ Xỉu)' if new_inv else '➡️ <b>ĐÃ TẮT ĐẢO CẦU</b> (đánh thuận theo dự đoán)'}",
            )
            return
        elif cmd == "/admin":
            if not self._is_admin(tg_id):
                return
            t, kb = ui.render_admin_panel(self.collect_admin_stats())
            self.tg.send_message(tg_id, t, kb)
            return
        elif cmd == "/stop":
            parts = text.split()
            target = normalize_table(parts[1]) if len(parts) >= 2 else None
            if target:
                ctx["tables"][target]["auto"] = False
                self.tg.send_message(tg_id, f"🛑 Đã dừng Auto bàn <b>{config.TABLES[target]['label']}</b>.")
            else:
                for tk in ("md5", "tx"):
                    ctx["tables"][tk]["auto"] = False
                self.tg.send_message(tg_id, "🛑 Đã dừng Auto cả 2 bàn (TX & MD5).")
            self._show_home(tg_id, refresh_api=True)

    def _handle_stateful_input(self, tg_id: int, msg_id: int, text: str, state: dict[str, Any]) -> None:
        ctx = self._get_user(tg_id)
        kind = state.get("kind")

        if kind == "login_user":
            m_list = ctx.setdefault("auth_msg_ids", [])
            if msg_id:
                m_list.append(msg_id)
            ctx["input_state"] = {"kind": "login_pass", "username": text.strip()}
            pid = self.tg.send_message(
                tg_id,
                f"👤 <code>{ui.esc(text.strip())}</code>\n🔑 Nhập <b>mật khẩu</b> (sẽ tự xóa):",
                ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
            )
            if pid:
                m_list.append(pid)
            return

        if kind == "login_pass":
            username = state.get("username", "")
            ctx["input_state"] = None
            if msg_id:
                self.tg.delete_message(tg_id, msg_id)
            wait_id = self.tg.send_message(tg_id, f"⏳ Đang đăng nhập {config.BOT_BRAND}...")
            client, bal, err = LC79Client.login(username, text)
            if not client:
                kb = ui.markup([[ui.btn("🔄 Thử lại", "auth:login", style=ui.BLUE), ui.btn("🏠 Menu", "menu:home", style=ui.RED)]])
                if wait_id:
                    self.tg.edit_message(tg_id, wait_id, f"❌ {ui.esc(err)}", kb)
                return
            client.on_auth_rotated = lambda u, n, a, j, tid=tg_id: self._on_auth_rotated(tid, u, n, a, j)
            self.storage.save_user_auth(
                tg_id,
                username=client.username,
                nickname=client.nickname,
                access_token=client.access_token,
                jwt=client.jwt,
                balance=bal,
                password_md5=client.password_md5,
                reset_baseline=True,
            )
            with self.lock:
                ctx["client"] = client
                ctx["username"] = client.username
                ctx["nickname"] = client.nickname
                ctx["balance"] = bal
                ctx["initial_balance"] = bal
                for st in ctx["tables"].values():
                    st["balance"] = bal
                    st["initial_balance"] = bal
            to_del = list(dict.fromkeys([*(ctx.pop("auth_msg_ids", []) or []), *([wait_id] if wait_id else []), *([msg_id] if msg_id else [])]))
            if ctx.get("home_msg_id"):
                to_del.append(int(ctx["home_msg_id"]))
            for mid in dict.fromkeys(to_del):
                try:
                    self.tg.delete_message(tg_id, int(mid))
                except Exception:
                    pass
            ctx["home_msg_id"] = None
            self._show_home(tg_id, refresh_api=False)
            return


        if kind == "admin_set_api":
            if not self._is_admin(tg_id):
                return
            ctx["input_state"] = None
            wait_id = self.tg.send_message(tg_id, "⏳ Đang kiểm tra kết nối & định dạng JSON API...")
            _, reply_txt = self._apply_api_urls_from_text(text)
            if wait_id:
                self.tg.edit_message(tg_id, wait_id, reply_txt, ui.markup([[ui.btn("◀️ Bảng Admin", "admin:panel", style=ui.GREEN)]]))
            else:
                self.tg.send_message(tg_id, reply_txt, ui.markup([[ui.btn("◀️ Bảng Admin", "admin:panel", style=ui.GREEN)]]))
            return

        if kind == "admin_broadcast":
            if not self._is_admin(tg_id):
                ctx["input_state"] = None
                return
            ctx["input_state"] = None
            self._start_broadcast(tg_id, text=text)
            return

        if kind == "fb_photos":
            self.tg.send_message(
                tg_id,
                "📸 Bạn đang ở <b>Bước 1/2</b> — vui lòng gửi <b>ảnh</b> trước, rồi bấm <b>➡️ Xong bước 1</b> để nhập mô tả.",
                ui.markup([
                    [ui.btn("➡️ Xong bước 1 (Nhập mô tả)", "fb:step2", style=ui.GREEN)],
                    [ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)],
                ]),
            )
            return

        if kind == "fb_desc":
            photos = list(state.get("photos") or [])
            ctx["input_state"] = None
            tg_uname = str(ctx.get("tg_username") or "")
            tg_name = str(ctx.get("tg_name") or "")
            fb_id = self.storage.add_feedback(tg_id, tg_uname, tg_name, photos, text)
            self.tg.send_message(
                tg_id,
                f"✅ <b>Cảm ơn bạn đã gửi Feedback!</b>\n"
                f"Đã gửi <b>{len(photos)} ảnh</b> kèm mô tả tới Admin.",
                ui.markup([[ui.btn("🏠 Menu", "menu:home", style=ui.GREEN)]]),
            )
            threading.Thread(
                target=self._deliver_feedback_to_admins,
                args=(fb_id, tg_id, tg_uname, tg_name, photos, text),
                daemon=True,
            ).start()
            return

        if kind == "chpass_old":
            if msg_id:
                self.tg.delete_message(tg_id, msg_id)
            ctx["input_state"] = {"kind": "chpass_new", "old_pass": text}
            self.tg.send_message(
                tg_id,
                "🔑 Nhập <b>mật khẩu mới</b> (sẽ tự xóa):",
                ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
            )
            return

        if kind == "chpass_new":
            old_pass = state.get("old_pass", "")
            ctx["input_state"] = None
            if msg_id:
                self.tg.delete_message(tg_id, msg_id)
            client: LC79Client | None = ctx.get("client")
            if not client:
                self._show_home(tg_id)
                return
            try:
                new_md5 = client.change_password(old_pass, text)
                self.storage.update_user_password(tg_id, new_md5)
                self.tg.send_message(tg_id, "✅ <b>Đổi mật khẩu thành công!</b>", ui.markup([[ui.btn("🏠 Menu", "menu:home", style=ui.GREEN)]]))
            except Exception as exc:
                self.tg.send_message(
                    tg_id,
                    f"❌ <b>Đổi MK thất bại:</b> {ui.esc(str(exc)[:180])}",
                    ui.markup([[ui.btn("🏠 Menu", "menu:home", style=ui.RED)]]),
                )
            return

        if kind == "dep_custom":
            ctx["input_state"] = None
            try:
                amt = parse_amount(text)
                if amt < config.MIN_DEPOSIT_BANK:
                    raise ValueError("Nạp tối thiểu 10.000đ")
            except ValueError as exc:
                self.tg.send_message(tg_id, f"⚠️ {ui.esc(str(exc))}")
                return
            self._send_deposit_qr(tg_id, amt)
            return

        if kind == "bank_setup_code":
            code = text.strip().upper()
            if not code or len(code) < 2 or len(code) > 12:
                self.tg.send_message(tg_id, "⚠️ Nhập mã ngân hàng hợp lệ (vd: <code>TCB</code>, <code>VCB</code>, <code>MB</code>, <code>ACB</code>, <code>TPB</code>).")
                return
            ctx["input_state"] = {"kind": "bank_setup_num", "bank": code}
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(tg_id, f"🏦 Ngân hàng: <b>{ui.esc(code)}</b>\n🔢 Nhập <b>số tài khoản</b> (chỉ chữ số):", kb)
            return

        if kind == "bank_setup_num":
            acct_num = re.sub(r"\s+", "", text.strip())
            if not acct_num.isdigit() or len(acct_num) < 6:
                self.tg.send_message(tg_id, "⚠️ Số tài khoản chỉ gồm chữ số và tối thiểu 6 số.")
                return
            ctx["input_state"] = {"kind": "bank_setup_name", "bank": state["bank"], "num": acct_num}
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(
                tg_id,
                f"🏦 <b>{ui.esc(state['bank'])}</b> · <code>{ui.esc(acct_num)}</code>\n"
                "👤 Nhập <b>TÊN CHỦ TÀI KHOẢN</b> (viết HOA, không dấu, không số, vd: <code>NGUYEN VAN A</code>):",
                kb,
            )
            return

        if kind == "bank_setup_name":
            ctx["input_state"] = None
            try:
                res = ctx["client"].register_bank(state["bank"], state["num"], text.strip())
                self.tg.send_message(
                    tg_id,
                    f"✅ <b>Đã thiết lập Bank rút tiền!</b>\n"
                    f"• Ngân hàng: <b>{ui.esc(res['bank'])}</b>\n"
                    f"• STK: <code>{ui.esc(res['account_number'])}</code>\n"
                    f"• Chủ TK: <b>{ui.esc(res['account_name'])}</b>",
                )
                self._show_withdraw(tg_id)
            except Exception as exc:
                self.tg.send_message(tg_id, f"❌ Lỗi set bank: {ui.esc(str(exc))}")
            return

        if kind == "otp_tele_code":
            ctx["input_state"] = None
            try:
                ctx["client"].verify_telegram_otp(text.strip())
                self.tg.send_message(tg_id, "✅ <b>Liên kết OTP Telegram thành công!</b>")
                sec = ctx["client"].get_security_info()
                t, kb = ui.render_otp_tele_menu(ctx.get("username", ""), sec)
                self.tg.send_message(tg_id, t, kb)
            except Exception as exc:
                self.tg.send_message(tg_id, f"❌ {ui.esc(str(exc))}")
            return

        if kind == "wd_custom":
            ctx["input_state"] = None
            try:
                amt = parse_amount(text)
                if amt <= 0:
                    raise ValueError("Số tiền phải > 0")
            except ValueError as exc:
                self.tg.send_message(tg_id, f"⚠️ {ui.esc(str(exc))}")
                return
            self._ask_withdraw_confirm(tg_id, amt)
            return

        if kind == "set_bet":
            tbl = state["table"]
            ctx["input_state"] = None
            try:
                amt = parse_amount(text)
                if amt < 1000:
                    raise ValueError("Cược tối thiểu 1.000đ")
            except ValueError as exc:
                self.tg.send_message(tg_id, f"⚠️ {ui.esc(str(exc))}")
                return
            st = ctx["tables"][tbl]
            st["base_bet"] = amt
            self.storage.save_table_settings(tg_id, tbl, st)
            t, kb = ui.render_settings(tbl, st)
            self.tg.send_message(tg_id, t, kb)
            return

        if kind == "mg_seq":
            tbl = state["table"]
            mode = state.get("mode") if state.get("mode") in ("win", "lose") else "win"
            ctx["input_state"] = None
            try:
                steps = ui.parse_mg_steps(text)
            except ValueError as exc:
                self.tg.send_message(
                    tg_id,
                    f"⚠️ {ui.esc(str(exc))}",
                    ui.markup([[ui.btn("⬅️ Thử lại", f"mg:pick:{tbl}:{mode}", style=ui.BLUE)]]),
                )
                return
            st = ctx["tables"][tbl]
            st["mg_mode"] = mode
            st["mg_steps"] = steps
            st["mg_step"] = 0
            lbl = "Gấp khi thắng" if mode == "win" else "Gấp khi thua"
            self.tg.send_message(
                tg_id,
                f"✅ Đã bật <b>{lbl}</b>\n<blockquote>Dãy cược: <code>{ui.format_mg_steps_short(steps)}</code> ({len(steps)} tay · 1 = 1.000đ)</blockquote>",
            )
            t, kb = ui.render_settings(tbl, st)
            self.tg.send_message(tg_id, t, kb)
            return

        if kind == "admin_group_add" and self._is_admin(tg_id):
            ctx["input_state"] = None
            parts = text.split(maxsplit=1)
            ok, note = self._add_required_group(parts[0], parts[1] if len(parts) > 1 else "")
            self.tg.send_message(tg_id, ("✅ " if ok else "⚠️ ") + note)
            t, kb = ui.render_admin_groups(self.storage.get_required_groups())
            self.tg.send_message(tg_id, t, kb)
            return

        if kind == "set_airange":
            tbl = state["table"]
            ctx["input_state"] = None
            parts = text.split()
            st = ctx["tables"][tbl]
            try:
                mn = parse_amount(parts[0]) if len(parts) >= 1 else 0
                mx = parse_amount(parts[1]) if len(parts) >= 2 else 0
                if mn > 0 and mx > 0 and mx < mn:
                    mn, mx = mx, mn
                st["ai_min_bet"] = mn
                st["ai_max_bet"] = mx
            except ValueError:
                self.tg.send_message(tg_id, "⚠️ Nhập dạng: <code>2k 20k</code> (hoặc <code>0 0</code> để AI tự tính).")
                return
            self.storage.save_table_settings(tg_id, tbl, st)
            t, kb = ui.render_settings(tbl, st)
            self.tg.send_message(tg_id, t, kb)
            return

        if kind == "set_risk":
            tbl = state["table"]
            ctx["input_state"] = None
            parts = text.split()
            st = ctx["tables"][tbl]
            try:
                st["stop_loss"] = parse_amount(parts[0]) if len(parts) >= 1 else 0
                st["stop_win"] = parse_amount(parts[1]) if len(parts) >= 2 else 0
                st["daily_limit"] = 0
            except ValueError:
                self.tg.send_message(tg_id, "⚠️ Nhập dạng: <code>200k 500k</code> (Dừng lỗ và Chốt lãi, 0 để tắt).")
                return
            disabled_aw = False
            if int(st.get("stop_win") or 0) < 200_000 and st.get("auto_withdraw"):
                st["auto_withdraw"] = False
                disabled_aw = True
            self.storage.save_table_settings(tg_id, tbl, st)
            if disabled_aw:
                self.tg.send_message(tg_id, "ℹ️ Đã tự tắt <b>Auto Rút TP</b> vì mức chốt lãi dưới 200.000đ.")
            t, kb = ui.render_settings(tbl, st)
            self.tg.send_message(tg_id, t, kb)
            return

    def _ask_withdraw_confirm(self, tg_id: int, amount: int, msg_id: int | None = None) -> None:
        text = (
            "<b>⚠️ XÁC NHẬN RÚT TIỀN</b>\n\n"
            f"Rút <b><code>{ui.fmt(amount)}đ</code></b> về ngân hàng đã liên kết?"
        )
        kb = ui.markup([
            [
                ui.btn("✅ RÚT NGAY", f"wd:confirm:{amount}", style=ui.GREEN),
                ui.btn("✖ HỦY", "wallet:withdraw", style=ui.RED),
            ]
        ])
        if msg_id:
            self.tg.edit_message(tg_id, msg_id, text, kb)
        else:
            self.tg.send_message(tg_id, text, kb)


    def _send_db_backup(self, admin_id: int) -> None:
        import csv, io, sqlite3, tempfile, zipfile

        self.tg.send_message(admin_id, "⏳ Đang tạo bản sao lưu...")
        db_path = self.storage.db_path
        key_path = db_path + ".key"
        ts = datetime.now(config.VN_TZ).strftime("%Y%m%d_%H%M")
        counts: dict[str, int] = {}

        try:
            with tempfile.TemporaryDirectory() as td:
                snap_db = os.path.join(td, "lc79_bot.sqlite3")
                with self.storage._lock:
                    src = sqlite3.connect(db_path, timeout=15)
                    dst = sqlite3.connect(snap_db)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                        src.close()

                conn = sqlite3.connect(snap_db)
                conn.row_factory = sqlite3.Row
                try:
                    tables = [
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        ).fetchall()
                    ]
                    for tname in tables:
                        try:
                            counts[tname] = int(conn.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0])
                        except Exception:
                            pass

                    txt_users: list[dict] = []
                    csv_buf = io.StringIO()
                    w = csv.writer(csv_buf)
                    w.writerow([
                        "Loai", "TG_ID", "Username", "Nickname",
                        "So_Du_VND", "Password_Enc", "Password_MD5", "Access_Token",
                    ])
                    if "users" in tables:
                        for r in conn.execute("SELECT * FROM users").fetchall():
                            d = dict(r)
                            enc = str(d.get("password_enc") or "")
                            dec_md5 = self.storage.decrypt_secret(enc) if enc else ""
                            w.writerow([
                                "LC79_USER", d.get("tg_id", ""), d.get("username", ""),
                                d.get("nickname", ""), d.get("last_balance", 0),
                                enc, dec_md5, d.get("access_token", ""),
                            ])
                            txt_users.append({
                                "loai": config.BOT_BRAND,
                                "tg_id": d.get("tg_id", ""),
                                "username": d.get("username", ""),
                                "nickname": d.get("nickname", ""),
                                "balance": int(d.get("last_balance") or 0),
                                "enc": enc,
                                "md5": dec_md5,
                            })
                    if "redeem_accounts" in tables:
                        for r in conn.execute("SELECT * FROM redeem_accounts").fetchall():
                            d = dict(r)
                            w.writerow([
                                "REDEEM_ACC", d.get("owner_id", ""), d.get("username", ""),
                                d.get("nickname", ""), d.get("balance", 0),
                                "", d.get("password_md5", ""), d.get("access_token", ""),
                            ])
                            txt_users.append({
                                "loai": "REDEEM",
                                "tg_id": d.get("owner_id", ""),
                                "username": d.get("username", ""),
                                "nickname": d.get("nickname", ""),
                                "balance": int(d.get("balance") or 0),
                                "enc": "",
                                "md5": str(d.get("password_md5") or ""),
                            })
                finally:
                    conn.close()

                zip_buf = io.BytesIO()
                with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.write(snap_db, arcname="lc79_bot.sqlite3")
                    if os.path.exists(key_path):
                        zf.write(key_path, arcname="lc79_bot.sqlite3.key")
                    zf.writestr("accounts_export.csv", csv_buf.getvalue().encode("utf-8-sig"))
                    learned_payload: dict[str, Any] = {}
                    learned_counts: dict[str, int] = {}
                    try:
                        self._ensure_bg_learner()
                        with self.lock:
                            for _tk in ("md5", "tx"):
                                _eng = self._bg_engines.get(_tk)
                                if _eng is not None:
                                    _st = (
                                    _eng.export_learning_state()
                                    if hasattr(_eng, "export_learning_state")
                                    else {"recs": [[k, v[0], v[1], list(v[2])] for k, v in getattr(_eng, "recs", {}).items()]}
                                )
                                    learned_payload[_tk] = _st
                                    learned_counts[_tk] = len(_st.get("recs") or [])
                        zf.writestr("learned_engines.json", json.dumps(learned_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    except Exception as _lexc:
                        log.warning("Export learned_engines err: %s", str(_lexc)[:120])
                    meta = {
                        "created_at_vn": ts,
                        "tables": counts,
                        "learned_rounds": learned_counts,
                        "note": "Gui lai file .zip nay vao muc /admin -> Khoi phuc DB sau khi deploy moi.",
                    }
                    zf.writestr("meta.json", json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))

                summary = "\n".join(f"• <code>{k}</code>: <b>{v}</b>" for k, v in sorted(counts.items()))
                txt_lines = [
                    f"BAN SAO LUU HE THONG ({ts} VN)",
                    "=" * 42,
                    "",
                ]
                for idx, row in enumerate(txt_users, 1):
                    txt_lines.append(
                        f"{idx}. [{row['loai']}] ID: {row['tg_id']} | TK: {row['username']} | "
                        f"Ten: {row['nickname']} | So du: {row['balance']:,} VND | "
                        f"MK ma hoa: {row['enc'] or '-'} | MK MD5: {row['md5'] or '-'}"
                    )
                if not txt_users:
                    txt_lines.append("(Chua co tai khoan nao)")
                txt_lines += ["", "Tong hop so luong:"]
                for k, v in sorted(counts.items()):
                    txt_lines.append(f"- {k}: {v}")
                txt_bytes = "\n".join(txt_lines).encode("utf-8")

                cap = (
                    f"📤 <b>BẢN SAO LƯU</b> ({ts} VN)\n"
                    f"<i>Giữ riêng tư. Khi cần nạp lại, bấm <b>📥 Khôi phục</b> rồi gửi lại file .zip này.</i>"
                )
                ok1 = self.tg.send_document(admin_id, zip_buf.getvalue(), f"lc79_backup_{ts}.zip", cap)
                ok2 = self.tg.send_document(
                    admin_id,
                    txt_bytes,
                    f"lc79_ban_tho_{ts}.txt",
                    f"📄 <b>Bản thô .txt</b> ({len(txt_users)} tài khoản · {ts} VN)",
                )
                if not ok1 and not ok2:
                    self.tg.send_message(admin_id, "❌ Không gửi được file sao lưu lên Telegram. Vui lòng thử lại.")
        except Exception as exc:
            log.exception("Backup DB err: %s", exc)
            self.tg.send_message(admin_id, f"❌ Lỗi sao lưu: <code>{ui.esc(str(exc)[:180])}</code>")

    def _prompt_restore(self, tg_id: int) -> None:
        ctx = self._get_user(tg_id)
        ctx["input_state"] = {"kind": "admin_restore"}
        self.tg.send_message(
            tg_id,
            "📥 <b>KHÔI PHỤC</b>\n\n"
            "Hãy gửi <b>file <code>.zip</code></b> đã xuất từ nút <b>📤 Sao lưu</b>.\n"
            "<i>Bot sẽ tự nạp lại toàn bộ tài khoản, cấu hình, hạn dùng và danh sách người dùng.</i>",
            ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
        )

    def _handle_restore_upload(self, admin_id: int, file_id: str, filename: str) -> None:
        import io, shutil, sqlite3, tempfile, zipfile

        if not file_id:
            self.tg.send_message(admin_id, "❌ Không đọc được file đính kèm.")
            return
        self.tg.send_message(admin_id, f"⏳ Đang tải và kiểm tra <code>{ui.esc(filename)}</code>...")
        raw = self.tg.download_file(file_id)
        if not raw:
            self.tg.send_message(admin_id, "❌ Không tải được file từ Telegram (hoặc vượt quá 20MB).")
            return

        db_path = self.storage.db_path
        key_path = db_path + ".key"
        counts: dict[str, int] = {}
        try:
            with tempfile.TemporaryDirectory() as td:
                in_db = os.path.join(td, "restore.sqlite3")
                in_key = os.path.join(td, "restore.key")
                has_key = False

                if filename.lower().endswith(".zip") or raw[:2] == b"PK":
                    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                        names = zf.namelist()
                        db_member = next((n for n in names if n.endswith("lc79_bot.sqlite3") or n.endswith(".sqlite3") or n.endswith(".db")), None)
                        if not db_member:
                            self.tg.send_message(admin_id, "❌ File zip không hợp lệ.")
                            return
                        with open(in_db, "wb") as fh:
                            fh.write(zf.read(db_member))
                        key_member = next((n for n in names if n.endswith(".key")), None)
                        if key_member:
                            with open(in_key, "wb") as fh:
                                fh.write(zf.read(key_member))
                            has_key = True
                else:
                    with open(in_db, "wb") as fh:
                        fh.write(raw)

                # Integrity check before overwriting live DB
                chk = sqlite3.connect(in_db)
                try:
                    res = chk.execute("PRAGMA integrity_check").fetchone()
                    if not res or str(res[0]).lower() != "ok":
                        self.tg.send_message(admin_id, "❌ File sao lưu bị lỗi hoặc hỏng.")
                        return
                    tables = [
                        r[0]
                        for r in chk.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        ).fetchall()
                    ]
                    if not tables:
                        self.tg.send_message(admin_id, "❌ File sao lưu trống.")
                        return
                    for tname in tables:
                        try:
                            counts[tname] = int(chk.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0])
                        except Exception:
                            pass
                finally:
                    chk.close()

                # Restore atomically via SQLite backup API
                with self.storage._lock:
                    if has_key:
                        shutil.copy2(in_key, key_path)
                        self.storage._cipher = None
                    src = sqlite3.connect(in_db)
                    dst = sqlite3.connect(db_path, timeout=15)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                        src.close()

                # Re-run schema init safely so any newer tables/columns exist
                self.storage._init_db()
                try:
                    self.utils.store._init()
                except Exception:
                    pass
                # Clear cached RAM user contexts so restored accounts load fresh on next interaction
                with self.lock:
                    for key in list(self.sockets.keys()):
                        try:
                            self._stop_table_socket(*key)
                        except Exception:
                            pass
                    self.users.clear()
                try:
                    self.utils._watcher_reload.set()
                except Exception:
                    pass

                learned_restored: dict[str, int] = {}
                try:
                    with zipfile.ZipFile(in_zip, "r") as _rzf:
                        if "learned_engines.json" in _rzf.namelist():
                            _lp = json.loads(_rzf.read("learned_engines.json").decode("utf-8"))
                            self._ensure_bg_learner()
                            with self.lock:
                                for _tk in ("md5", "tx"):
                                    if isinstance(_lp.get(_tk), dict):
                                        _bg = self._bg_engines[_tk]
                                        if hasattr(_bg, "import_learning_state"):
                                            learned_restored[_tk] = _bg.import_learning_state(_lp[_tk])
                                        else:
                                            _raw_recs = _lp[_tk].get("recs") or []
                                            _fmt = [
                                                {"session": r[0], "result": r[1], "total": r[2], "dice": r[3]}
                                                for r in _raw_recs if isinstance(r, (list, tuple)) and len(r) >= 4
                                            ]
                                            learned_restored[_tk] = _bg.ingest(_fmt) if _fmt else 0
                except Exception as _rexc:
                    log.warning("Restore learned_engines err: %s", str(_rexc)[:120])

            summary = "\n".join(f"• <code>{k}</code>: <b>{v}</b>" for k, v in sorted(counts.items()))
            if learned_restored:
                summary += f"\n• <code>cầu đã học</code>: <b>MD5 {learned_restored.get('md5', 0)} · HŨ {learned_restored.get('tx', 0)} phiên</b>"
            self.tg.send_message(
                admin_id,
                f"✅ <b>KHÔI PHỤC THÀNH CÔNG!</b>\n\n"
                f"{summary}",
                ui.markup([[ui.btn("👑 Bảng Admin", "admin:panel", style=ui.BLUE)]]),
            )
        except Exception as exc:
            log.exception("Restore DB err: %s", exc)
            self.tg.send_message(admin_id, f"❌ Lỗi khôi phục: <code>{ui.esc(str(exc)[:180])}</code>")


    def _prompt_broadcast(self, tg_id: int) -> None:
        ctx = self._get_user(tg_id)
        ctx["input_state"] = {"kind": "admin_broadcast"}
        self.tg.send_message(
            tg_id,
            "📢 <b>GỬI THÔNG BÁO TỚI TẤT CẢ USER</b>\n\n"
            "Hãy nhập <b>nội dung thông báo</b> (hoặc gửi <b>1 ảnh kèm chú thích</b>).\n"
            "Bot sẽ tự gửi tới toàn bộ user đã từng dùng bot.",
            ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
        )

    def _start_broadcast(self, admin_id: int, text: str = "", photo_file_id: str = "", photo_bytes: bytes = b"", raw_body: str = "", filename: str = "banner.png") -> None:
        uids = set(self.storage.list_all_user_ids())
        with self.lock:
            uids.update(self.users.keys())
        if self.peer_bot:
            with self.peer_bot.lock:
                uids.update(self.peer_bot.users.keys())
        target_list = sorted(int(u) for u in uids if int(u) > 0)
        self.tg.send_message(
            admin_id,
            f"⏳ Đang gửi thông báo tới <b>{len(target_list)} user</b>...",
        )
        body = raw_body if raw_body else (f"📢 <b>THÔNG BÁO TỪ ADMIN</b>\n\n{ui.esc(text)}" if text else "📢 <b>THÔNG BÁO TỪ ADMIN</b>")

        def _worker() -> None:
            sent = 0
            failed = 0
            for uid in target_list:
                try:
                    if photo_bytes:
                        ok = self.tg.send_photo(uid, photo_bytes, body[:1020], filename=filename)
                    elif photo_file_id:
                        ok = self.tg.send_photo_id(uid, photo_file_id, caption=body[:1020])
                    else:
                        ok = self.tg.send_message(uid, body)
                    if ok:
                        sent += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
                time.sleep(0.05)
            self.tg.send_message(
                admin_id,
                f"✅ <b>Hoàn tất gửi thông báo!</b>\n"
                f"• Thành công: <b>{sent}</b>\n"
                f"• Thất bại / chặn bot: <b>{failed}</b>\n"
                f"• Tổng: <b>{len(target_list)}</b>",
            )

        threading.Thread(target=_worker, daemon=True).start()

    def _start_feedback(self, tg_id: int) -> None:
        ctx = self._get_user(tg_id)
        ctx["input_state"] = {"kind": "fb_photos", "photos": [], "status_msg_id": None}
        mid = self.tg.send_message(
            tg_id,
            "⭐ <b>GỬI FEEDBACK — BƯỚC 1/2</b>\n\n"
            "Hãy gửi <b>ảnh</b> của bạn (số lượng bao nhiêu cũng được — 1 ảnh, nhiều ảnh lẻ hoặc album đều ok).\n"
            "Gửi xong bấm <b>➡️ Xong bước 1</b> để nhập mô tả.",
            ui.markup([
                [ui.btn("➡️ Xong bước 1 (Nhập mô tả)", "fb:step2", style=ui.GREEN)],
                [ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)],
            ]),
        )
        if mid:
            with self.lock:
                st = ctx.get("input_state")
                if isinstance(st, dict) and st.get("kind") == "fb_photos":
                    st["status_msg_id"] = int(mid)

    def _deliver_feedback_to_admins(
        self,
        fb_id: int,
        tg_id: int,
        tg_username: str,
        tg_name: str,
        photo_ids: list[str],
        desc: str,
    ) -> None:
        ts_vn = datetime.now(config.VN_TZ).strftime("%H:%M %d/%m/%Y")
        uname_str = f"@{ui.esc(tg_username)}" if tg_username else "<i>chưa có</i>"
        header = (
            f"⭐ <b>FEEDBACK MỚI #{fb_id}</b>\n"
            f"👤 <b>{ui.esc(tg_name or 'User')}</b> ({uname_str}) · ID: <code>{tg_id}</code>\n"
            f"🖼 Số ảnh: <b>{len(photo_ids)}</b> · 🕒 {ts_vn} VN\n\n"
            f"💬 <b>Mô tả:</b>\n<blockquote>{ui.esc(desc)}</blockquote>"
        )
        for aid in sorted(config.ADMIN_TELEGRAM_IDS):
            try:
                if not photo_ids:
                    self.tg.send_message(aid, header)
                    continue
                first_chunk = True
                for i in range(0, len(photo_ids), 10):
                    chunk = photo_ids[i : i + 10]
                    if len(chunk) == 1:
                        cap = header if (first_chunk and len(header) <= 1020) else ""
                        if first_chunk and not cap:
                            self.tg.send_message(aid, header)
                        self.tg.send_photo_id(aid, chunk[0], caption=cap)
                    else:
                        media = []
                        for idx, fid in enumerate(chunk):
                            item: dict[str, Any] = {"type": "photo", "media": fid}
                            if first_chunk and idx == 0 and len(header) <= 1020:
                                item["caption"] = header
                                item["parse_mode"] = "HTML"
                            media.append(item)
                        if first_chunk and len(header) > 1020:
                            self.tg.send_message(aid, header)
                        self.tg.send_media_group(aid, media)
                    first_chunk = False
                    time.sleep(0.15)
            except Exception as exc:
                log.warning("Send feedback #%s to admin %s err: %s", fb_id, aid, exc)

    def handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id") or "")
        from_user = cb.get("from") or {}
        tg_id = int(from_user.get("id") or 0)
        msg = cb.get("message") or {}
        chat_id = int((msg.get("chat") or {}).get("id") or tg_id)
        msg_id = int(msg.get("message_id") or 0)
        is_photo_msg = bool(msg.get("photo"))
        data = str(cb.get("data") or "")

        if not self._allowed(tg_id):
            self.tg.answer_callback(cb_id, "Không có quyền truy cập.", show_alert=True)
            return
        if str((msg.get("chat") or {}).get("type") or "private") != "private":
            return
        if not self.has_any_api() and not self._is_admin(tg_id):
            self.tg.answer_callback(cb_id, "🛠️ Bot đang bảo trì API, xin vui lòng thử lại sau.", show_alert=True)
            return
        if data == "join:check":
            missing = self._missing_required_groups(tg_id)
            if not missing:
                self.tg.answer_callback(cb_id, "✅ Đã tham gia đủ nhóm!")
                self._clear_join_prompt_and_open_menu(tg_id)
            else:
                nums = ", ".join(str(g["index"]) for g in missing)
                self.tg.answer_callback(cb_id, f"⚠️ Bạn chưa vào Nhóm {nums}!", show_alert=True)
            return
        if not self._is_admin(tg_id):
            missing = self._missing_required_groups(tg_id)
            if missing:
                nums = ", ".join(str(g["index"]) for g in missing)
                self.tg.answer_callback(cb_id, f"Vui lòng vào đủ Nhóm {nums} trước!", show_alert=True)
                self._send_join_prompt(tg_id, missing, reason="missing")
                return
        if data.startswith("fb:"):
            self.tg.answer_callback(cb_id, "Chức năng góp ý đã được gỡ bỏ.", show_alert=True)
            return
        if data == "admin:groups" and self._is_admin(tg_id):
            self.tg.answer_callback(cb_id)
            t, kb = ui.render_admin_groups(self.storage.get_required_groups())
            self.tg.edit_or_send(chat_id, msg_id, t, kb)
            return
        if data == "admin:group_add" and self._is_admin(tg_id):
            ctx["input_state"] = {"kind": "admin_group_add"}
            self.tg.answer_callback(cb_id)
            self.tg.send_message(
                tg_id,
                "◈ <b>THÊM NHÓM BẮT BUỘC</b>\n"
                "<blockquote>Gửi link nhóm (vd: <code>https://t.me/tennhom</code> hoặc <code>https://t.me/+invite</code>).\n"
                "<i>Nhóm riêng tư có thể kèm chat_id phía sau nếu biết, hoặc cứ add bot vào nhóm để bot tự nhận.</i></blockquote>",
                ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
            )
            return
        if data.startswith("admin:group_del:") and self._is_admin(tg_id):
            try:
                idx = int(data.split(":")[2])
            except Exception:
                idx = 0
            groups = self.storage.get_required_groups()
            if 1 <= idx <= len(groups):
                groups.pop(idx - 1)
                self.storage.set_required_groups(groups)
                self.tg.answer_callback(cb_id, f"Đã xoá Nhóm {idx}")
            else:
                self.tg.answer_callback(cb_id, "Không tìm thấy nhóm")
            t, kb = ui.render_admin_groups(self.storage.get_required_groups())
            self.tg.edit_or_send(chat_id, msg_id, t, kb)
            return
        if self.is_maintenance() and not self._is_admin(tg_id):
            self.tg.answer_callback(cb_id, "🛠️ Bot đang bảo trì, vui lòng quay lại sau!", show_alert=True)
            return
        ok_spam, ban_s = self._check_spam(tg_id, f"cb:{data[:32]}")
        if not ok_spam:
            if ban_s:
                self.tg.answer_callback(cb_id, f"Thao tác quá nhanh! Tạm khóa {ban_s}s.", show_alert=True)
                self.tg.send_message(chat_id, f"🚫 Bạn bấm quá nhanh, bot tạm khóa <b>{ban_s} giây</b> để tránh spam.")
            else:
                self.tg.answer_callback(cb_id)
            return

        edit_id = None if is_photo_msg else msg_id
        ctx = self._get_user(tg_id)
        self._capture_tg_profile(ctx, from_user)

        if data == "menu:cancel_input":
            ctx["input_state"] = None
            self.tg.answer_callback(cb_id, "Đã hủy")
            self._show_home(chat_id, edit_id)
            return

        if data.startswith("ut:"):
            self.utils.handle_callback(data.split(":", 1)[1], tg_id, chat_id, edit_id, cb_id, self.tg, prefix="ut")
            return

        if data.startswith("xs:"):
            self.tg.answer_callback(cb_id, "Chức năng xổ số đã được gỡ bỏ.", show_alert=True)
            return

        if data == "fb:start":
            self.tg.answer_callback(cb_id)
            self._start_feedback(chat_id)
            return

        if data == "fb:step2":
            st = ctx.get("input_state") or {}
            if st.get("kind") != "fb_photos":
                self.tg.answer_callback(cb_id, "Phiên feedback đã hết hạn, bấm ⭐ Feedback để bắt đầu lại.", show_alert=True)
                return
            photos = list(st.get("photos") or [])
            if not photos:
                self.tg.answer_callback(cb_id, "Hãy gửi ít nhất 1 ảnh ở Bước 1 trước nhé!", show_alert=True)
                return
            with self.lock:
                st["kind"] = "fb_desc"
            self.tg.answer_callback(cb_id, f"Đã nhận {len(photos)} ảnh!")
            self.tg.send_message(
                chat_id,
                f"✍️ <b>GỬI FEEDBACK — BƯỚC 2/2</b>\n\n"
                f"Đã nhận <b>{len(photos)} ảnh</b> ✅\n"
                f"Bây giờ hãy nhập <b>mô tả / cảm nhận</b> của bạn.\n"
                f"<i>Ví dụ: tool ngon vl, thông căng đét, bú đậm, chạy mượt...</i>",
                ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
            )
            return


        if data == "admin:backup":
            self.tg.answer_callback(cb_id, "Đã gỡ chức năng sao lưu/xuất dữ liệu.", show_alert=True)
            return
        if False:
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            self.tg.answer_callback(cb_id, "Đang tạo bản sao lưu...")
            threading.Thread(target=self._send_db_backup, args=(chat_id,), daemon=True).start()
            return

        if data == "admin:restore":
            self.tg.answer_callback(cb_id, "Đã gỡ chức năng sao lưu/xuất dữ liệu.", show_alert=True)
            return
        if False:
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            self.tg.answer_callback(cb_id)
            self._prompt_restore(chat_id)
            return

        if data == "admin:broadcast":
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            self.tg.answer_callback(cb_id)
            self._prompt_broadcast(chat_id)
            return

        if data == "admin:set_api":
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            ctx["input_state"] = {"kind": "admin_set_api"}
            cur_tx = self.storage.get_api_url("tx") or "chưa đặt"
            cur_md5 = self.storage.get_api_url("md5") or "chưa đặt"
            self.tg.answer_callback(cb_id)
            self.tg.send_message(
                chat_id,
                "🔗 <b>CÀI API DỰ ĐOÁN NGOÀI</b>\n\n"
                f"• TX: <code>{ui.esc(cur_tx)}</code>\n"
                f"• MD5: <code>{ui.esc(cur_md5)}</code>\n\n"
                "Hãy gửi <b>link server API</b> (vd: <code>https://xxx.onrender.com</code> hoặc link trực tiếp <code>/api/tx</code> / <code>/api/md5</code>).\n"
                "Bot tự test kết nối, đọc JSON chuẩn và lưu lại.\n"
                "Gõ <code>off</code> để gỡ API ngoài và dùng thuật toán nội bộ.",
                ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
            )
            return

        if data == "admin:invert":
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            new_inv = not self.is_invert_mode()
            self.storage.set_invert_mode(new_inv)
            self.tg.answer_callback(cb_id, "🔁 ĐÃ BẬT ĐẢO CẦU!" if new_inv else "➡️ ĐÃ TẮT ĐẢO CẦU!")
            t, kb = ui.render_admin_panel(self.collect_admin_stats())
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data == "admin:maint":
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            new_state = not self.is_maintenance()
            self.storage.set_maintenance(new_state)
            if new_state:
                self.stop_all_auto()
                if self.peer_bot:
                    self.peer_bot.stop_all_auto()
                self.tg.answer_callback(cb_id, "Đã BẬT Bảo Trì — đang gửi ảnh tới tất cả User!")
            else:
                self.tg.answer_callback(cb_id, "Đã TẮT Bảo Trì — đang thông báo mở lại!")
            threading.Thread(
                target=self._broadcast_maintenance,
                args=(new_state, chat_id),
                daemon=True,
            ).start()
            t, kb = ui.render_admin_panel(self.collect_admin_stats())
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data == "admin:export":
            self.tg.answer_callback(cb_id, "Đã gỡ chức năng xuất file.", show_alert=True)
            return
        if False:
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ Admin!", show_alert=True)
                return
            import csv, io
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["TG_ID", "Username", "Game_Nick", "So_Du_VND", "Cuoc_MD5", "Cuoc_HU", "Auto_Active", "W", "L", "PnL_VND", "Han_Tien_Ich"])
            with self._lock:
                items = list(self.users.items())
            for uid, uctx in items:
                active = ",".join(tk.upper() for tk in ("tx", "md5") if uctx["tables"][tk].get("auto"))
                tw = sum(int(uctx["tables"][tk].get("total_win") or 0) for tk in ("tx", "md5"))
                tl = sum(int(uctx["tables"][tk].get("total_lose") or 0) for tk in ("tx", "md5"))
                w.writerow([
                    uid,
                    uctx.get("tg_username") or "",
                    uctx.get("nickname") or uctx.get("username") or "",
                    int(uctx.get("balance") or 0),
                    int(uctx["tables"]["md5"].get("base_bet") or 0),
                    int(uctx["tables"]["tx"].get("base_bet") or 0),
                    active or "TAT",
                    tw,
                    tl,
                    int(uctx.get("session_profit") or 0),
                    self.utils.expiry_label_vn(uid),
                ])
            csv_bytes = buf.getvalue().encode("utf-8-sig")
            ts = datetime.now(config.VN_TZ).strftime("%Y%m%d_%H%M")
            self.tg.answer_callback(cb_id, "Đang xuất file CSV...")
            self.tg.send_document(chat_id, csv_bytes, f"ds_user_{ts}.csv", f"📥 <b>Danh sách User</b> ({len(items)} tài khoản · {ts} VN)")
            return

        if data.startswith("admin:"):
            if not self._is_admin(tg_id):
                self.tg.answer_callback(cb_id, "Chỉ dành cho Admin", show_alert=True)
                return
            act = data.split(":", 1)[1]
            if act == "stop_all":
                c1 = self.stop_all_auto()
                c2 = self.peer_bot.stop_all_auto() if self.peer_bot else 0
                self.tg.answer_callback(cb_id, f"Đã dừng {c1 + c2} phiên auto")
                t, kb = ui.render_admin_panel(self.collect_admin_stats())
            elif act == "users":
                self.tg.answer_callback(cb_id)
                t, kb = ui.render_admin_users(self.collect_all_user_rows())
            else:
                self.tg.answer_callback(cb_id, "Đã cập nhật")
                t, kb = ui.render_admin_panel(self.collect_admin_stats())
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data.startswith("stats:view:"):
            scope = data.split(":", 2)[2].strip().lower()
            if scope not in ("all", "md5", "tx"):
                scope = "all"
            self.tg.answer_callback(cb_id)
            tk = None if scope == "all" else scope
            stats = self.storage.get_bet_stats(tg_id, tk)
            recent = self.storage.get_recent_bets(tg_id, tk, limit=30)
            t, kb = ui.render_stats(stats, recent, scope=scope)
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data == "menu:help":
            self.tg.answer_callback(cb_id)
            t, kb = ui.render_help()
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data == "menu:home":
            ctx["input_state"] = None
            self.tg.answer_callback(cb_id, "Đã cập nhật số dư")
            self._show_home(chat_id, edit_id, refresh_api=True)
            return

        if data == "auth:login":
            ctx["input_state"] = {"kind": "login_user"}
            m_list = ctx.setdefault("auth_msg_ids", [])
            if msg_id:
                m_list.append(msg_id)
            self.tg.answer_callback(cb_id)
            t = f"🔐 <b>ĐĂNG NHẬP {config.BOT_BRAND}</b>\n\nNhập <b>tên tài khoản</b>:"
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
                m_list.append(edit_id)
            else:
                pid = self.tg.send_message(chat_id, t, kb)
                if pid:
                    m_list.append(pid)
            return

        if data == "auth:logout_confirm":
            self.tg.answer_callback(cb_id)
            kb = ui.markup([
                [ui.btn("🚪 ĐĂNG XUẤT", "auth:logout", style=ui.RED), ui.btn("✖ Hủy", "menu:home", style=ui.BLUE)]
            ])
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, f"⚠️ <b>Xác nhận đăng xuất {config.BOT_BRAND}?</b>\n<i>Đăng xuất sẽ xóa sạch cài đặt, SL/TP và lịch sử phiên để login lại từ đầu.</i>", kb)
            return

        if data == "auth:logout":
            for tk in ("md5", "tx"):
                self._stop_table_socket(tg_id, tk)
            self.storage.reset_user_all(tg_id)
            with self.lock:
                self.users.pop(tg_id, None)
                self.last_qr_msg.pop(tg_id, None)
                self.deposit_watch_gen[tg_id] = int(self.deposit_watch_gen.get(tg_id) or 0) + 1
                self.withdraw_watch_gen[tg_id] = int(self.withdraw_watch_gen.get(tg_id) or 0) + 1
                for key in [k for k in self.deposit_cache if k[0] == tg_id]:
                    self.deposit_cache.pop(key, None)
            self.tg.answer_callback(cb_id, "Đã đăng xuất & reset sạch")
            t, kb = ui.render_welcome_logged_out()
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if not ctx.get("client"):
            self.tg.answer_callback(cb_id, "Vui lòng đăng nhập trước!", show_alert=True)
            self._show_home(chat_id, edit_id)
            return

        if data == "auth:chpass":
            ctx["input_state"] = {"kind": "chpass_old"}
            self.tg.answer_callback(cb_id)
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(chat_id, "🔑 Nhập <b>mật khẩu hiện tại</b> (sẽ tự xóa):", kb)
            return

        if data.startswith("tbl:"):
            tbl = normalize_table(data.split(":", 1)[1]) or "md5"
            self.tg.answer_callback(cb_id, f"Mở {config.TABLES[tbl]['short']}...")
            self._sync_balance(ctx, force=True)
            self._ensure_table_running(tg_id, tbl)
            self._push_live_card(tg_id, tbl, force_new=True)
            return

        if data.startswith("auto:"):
            _, act, target = data.split(":", 2)
            targets = ["tx"] if (act == "start" and target == "all") else (["md5", "tx"] if target == "all" else [normalize_table(target) or "tx"])
            if act == "toggle":
                tk = targets[0]
                turned_on = False
                if ctx["tables"][tk]["auto"]:
                    ctx["tables"][tk]["auto"] = False
                    ctx["tables"][tk]["low_bal_locked"] = False
                    ctx["tables"][tk]["low_bal_warned"] = False
                    ctx["tables"][tk]["pending_bet"] = None
                    try:
                        self.storage.save_settings(tg_id, tk, ctx["tables"][tk])
                    except Exception:
                        pass
                    self.tg.answer_callback(cb_id, f"Đã TẮT Auto {config.TABLES[tk]['short']}")
                else:
                    ok_run, err_run = self._ensure_table_running(tg_id, tk)
                    if not ok_run:
                        self.tg.answer_callback(
                            cb_id,
                            err_run or f"Không kết nối được {config.TABLES[tk]['short']}!",
                            show_alert=True,
                        )
                        return
                    # Single-table exclusivity: turn OFF the other table so only 1 table runs Auto at a time
                    for other_tk in ("md5", "tx"):
                        if other_tk != tk and ctx["tables"][other_tk].get("auto"):
                            ctx["tables"][other_tk]["auto"] = False
                            ctx["tables"][other_tk]["low_bal_locked"] = False
                            ctx["tables"][other_tk]["low_bal_warned"] = False
                            ctx["tables"][other_tk]["pending_bet"] = None
                            try:
                                self.storage.save_settings(tg_id, other_tk, ctx["tables"][other_tk])
                            except Exception:
                                pass
                    # Always seed a warm prediction card immediately (even with 0đ / no balance!)
                    bal_now = self._sync_balance(ctx, force=True)
                    ctx["tables"][tk]["auto"] = True
                    ctx["tables"][tk]["low_bal_locked"] = bool(bal_now is None or int(bal_now) < 1000)
                    ctx["tables"][tk]["low_bal_warned"] = False
                    st_tk = ctx["tables"][tk]
                    if not st_tk.get("card"):
                        self._ensure_bg_learner()
                        info = self._fetch_external_prediction(tk) or {"side": None, "p": 0.5, "bridge": "Chưa có API", "skip": True}
                        st_tk["card"] = {
                            "sid": st_tk.get("session_id") or "—",
                            "phase": "BETTING",
                            "pred": info.get("side"),
                            "p_side": float(info.get("p") or 0.51),
                            "placed": False,
                            "bet": 0,
                            "status_note": "Đang chờ phiên mới..." if not st_tk.get("session_id") else "",
                        }
                    try:
                        self.storage.save_settings(tg_id, tk, ctx["tables"][tk])
                    except Exception:
                        pass
                    turned_on = True
                    mode_lbl = "chỉ dự đoán (thiếu số dư)" if ctx["tables"][tk]["low_bal_locked"] else "đã mở card live!"
                    self.tg.answer_callback(cb_id, f"Đã BẬT {config.TABLES[tk]['short']} — {mode_lbl}")
                if msg and "CÀI ĐẶT" in str(msg.get("text") or ""):
                    t, kb = ui.render_settings(tk, ctx["tables"][tk])
                    if edit_id:
                        self.tg.edit_message(chat_id, edit_id, t, kb)
                else:
                    self._show_home(chat_id, edit_id, refresh_api=False)
                if turned_on:
                    self._push_live_card(tg_id, tk, force_new=True)
                return
            if act == "start":
                bal = self._sync_balance(ctx, force=True)
                no_bal = bool(bal is None or int(bal) < 1000)
                started: list[str] = []
                failed: list[str] = []
                for tk in targets:
                    ok_run, err_run = self._ensure_table_running(tg_id, tk)
                    if not ok_run:
                        failed.append(f"{config.TABLES[tk]['short']}: {err_run}")
                        continue
                    for other_tk in ("md5", "tx"):
                        if other_tk != tk and ctx["tables"][other_tk].get("auto"):
                            ctx["tables"][other_tk]["auto"] = False
                            ctx["tables"][other_tk]["pending_bet"] = None
                            try:
                                self.storage.save_settings(tg_id, other_tk, ctx["tables"][other_tk])
                            except Exception:
                                pass
                    st_tk = ctx["tables"][tk]
                    st_tk["auto"] = True
                    st_tk["low_bal_locked"] = no_bal
                    st_tk["low_bal_warned"] = False
                    if not st_tk.get("card"):
                        self._ensure_bg_learner()
                        info = self._fetch_external_prediction(tk) or {"side": None, "p": 0.5, "bridge": "Chưa có API", "skip": True}
                        st_tk["card"] = {
                            "sid": st_tk.get("session_id") or "—",
                            "phase": "BETTING",
                            "pred": info.get("side"),
                            "p_side": float(info.get("p") or 0.51),
                            "placed": False,
                            "bet": 0,
                            "status_note": "Đang chờ phiên mới..." if not st_tk.get("session_id") else "",
                        }
                    try:
                        self.storage.save_settings(tg_id, tk, ctx["tables"][tk])
                    except Exception:
                        pass
                    started.append(tk)
                if not started:
                    self.tg.answer_callback(
                        cb_id,
                        " | ".join(failed) or "Không bật được Auto!",
                        show_alert=True,
                    )
                    return
                if failed:
                    self.tg.answer_callback(
                        cb_id,
                        f"Đã bật {len(started)}/{len(targets)} bàn (lỗi: {', '.join(failed)})",
                        show_alert=True,
                    )
                else:
                    self.tg.answer_callback(cb_id, f"Đã BẬT Auto ({len(started)} bàn)!")
                if len(targets) == 1 and ctx["tables"][targets[0]].get("card_msg_id") == msg_id:
                    self._push_live_card(tg_id, targets[0], force_edit=True)
                else:
                    self._show_home(chat_id, edit_id, refresh_api=False)
                    for tk in started:
                        self._push_live_card(tg_id, tk, force_new=True)
                return
            else:
                for tk in targets:
                    ctx["tables"][tk]["auto"] = False
                    ctx["tables"][tk]["low_bal_locked"] = False
                    ctx["tables"][tk]["low_bal_warned"] = False
                    ctx["tables"][tk]["pending_bet"] = None
                    try:
                        self.storage.save_settings(tg_id, tk, ctx["tables"][tk])
                    except Exception:
                        pass
                self.tg.answer_callback(cb_id, "Đã DỪNG Auto")

            if len(targets) == 1 and ctx["tables"][targets[0]].get("card_msg_id") == msg_id:
                self._push_live_card(tg_id, targets[0], force_edit=True)
            else:
                self._show_home(chat_id, edit_id, refresh_api=True)
            return

        if data == "wallet:balance":
            bal = self._sync_balance(ctx, force=True)
            self.tg.answer_callback(
                cb_id,
                f"Số dư: {ui.fmt(bal)}đ" if bal is not None else "Không đọc được số dư",
                show_alert=True,
            )
            return

        if data == "wallet:deposit":
            self.tg.answer_callback(cb_id)
            self._sync_balance(ctx, force=True)
            t, kb = ui.render_deposit_menu(ctx["balance"])
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data.startswith("dep:amt:"):
            amt = int(data.split(":", 2)[2])
            self.tg.answer_callback(cb_id, f"QR {ui.fmt(amt)}đ...")
            threading.Thread(target=self._send_deposit_qr, args=(chat_id, amt), daemon=True).start()
            return

        if data == "dep:custom":
            ctx["input_state"] = {"kind": "dep_custom"}
            self.tg.answer_callback(cb_id)
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(chat_id, "✏️ Nhập số tiền nạp (vd: <code>50k</code>, <code>100000</code>):", kb)
            return

        if data == "wallet:withdraw":
            self.tg.answer_callback(cb_id, "Đang tải...")
            self._show_withdraw(chat_id, edit_id)
            return

        if data == "bank:setup":
            if not ctx.get("client"):
                self.tg.answer_callback(cb_id, "Vui lòng /login trước!", show_alert=True)
                return
            ctx["input_state"] = {"kind": "bank_setup_code"}
            self.tg.answer_callback(cb_id)
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(
                chat_id,
                "🏦 <b>THIẾT LẬP BANK RÚT TIỀN</b>\n\n"
                "Nhập <b>mã ngân hàng</b> (vd: <code>TCB</code>, <code>VCB</code>, <code>MB</code>, <code>ACB</code>, <code>TPB</code>, <code>BIDV</code>):",
                kb,
            )
            return

        if data == "otp:tele_menu":
            if not ctx.get("client"):
                self.tg.answer_callback(cb_id, "Vui lòng /login trước!", show_alert=True)
                return
            self.tg.answer_callback(cb_id, "Đang kiểm tra...")
            sec = ctx["client"].get_security_info()
            t, kb = ui.render_otp_tele_menu(ctx.get("username", ""), sec)
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data == "otp:tele_verify":
            if not ctx.get("client"):
                self.tg.answer_callback(cb_id, "Vui lòng /login trước!", show_alert=True)
                return
            ctx["input_state"] = {"kind": "otp_tele_code"}
            self.tg.answer_callback(cb_id)
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(chat_id, "🔢 Nhập <b>mã OTP 6 số</b> nhận từ bot OTP Telegram:", kb)
            return

        if data.startswith("otp:prio:"):
            if not ctx.get("client"):
                self.tg.answer_callback(cb_id, "Vui lòng /login trước!", show_alert=True)
                return
            prio = data.split(":", 2)[2].upper()
            try:
                ctx["client"].change_otp_priority(prio)
                self.tg.answer_callback(cb_id, f"Đã đổi ưu tiên sang {prio}!")
            except Exception as exc:
                self.tg.answer_callback(cb_id, str(exc)[:180], show_alert=True)
                return
            sec = ctx["client"].get_security_info()
            t, kb = ui.render_otp_tele_menu(ctx.get("username", ""), sec)
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        if data.startswith("wd:amt:"):
            amt = int(data.split(":", 2)[2])
            self.tg.answer_callback(cb_id)
            self._ask_withdraw_confirm(chat_id, amt, edit_id)
            return

        if data == "wd:custom":
            ctx["input_state"] = {"kind": "wd_custom"}
            self.tg.answer_callback(cb_id)
            kb = ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]])
            self.tg.send_message(chat_id, "✏️ Nhập số tiền rút (kể cả số lẻ, vd: <code>234567</code>):", kb)
            return

        if data.startswith("wd:confirm:"):
            amt = int(data.split(":", 2)[2])
            self.tg.answer_callback(cb_id, "Đang gửi lệnh rút...")
            try:
                res = ctx["client"].withdraw(amt)
                if res.get("current_money") is not None:
                    self._apply_balance(ctx, int(res["current_money"]))
                else:
                    self._sync_balance(ctx, force=True)
                msg_ok = (
                    f"✅ <b>Đã gửi lệnh rút!</b>\n"
                    f"• Tiền: <b><code>{ui.fmt(res['amount'])}đ</code></b>\n"
                    f"• Ví: <code>{ui.esc(res['bank'])}</code> ****{ui.esc(res['account_tail'])}\n"
                    f"• Số dư còn: <code>{ui.fmt(ctx['balance'])}đ</code>"
                )
                kb = ui.markup([[ui.btn("🏠 Menu", "menu:home", style=ui.GREEN)]])
                if edit_id:
                    self.tg.edit_message(chat_id, edit_id, msg_ok, kb)
                    wd_msg_id = edit_id
                else:
                    wd_msg_id = self.tg.send_message(chat_id, msg_ok, kb)
                self._start_withdraw_watcher(tg_id, res, wd_msg_id)
            except Exception as exc:
                kb = ui.markup([[ui.btn("🔙 Quay lại", "wallet:withdraw", style=ui.RED)]])
                if edit_id:
                    self.tg.edit_message(chat_id, edit_id, f"❌ <b>Rút thất bại:</b> {ui.esc(str(exc)[:180])}", kb)
            return

        if data.startswith("mg:"):
            parts = data.split(":")
            action = parts[1] if len(parts) > 1 else "menu"
            tbl = parts[2] if len(parts) > 2 and parts[2] in ("md5", "tx") else "tx"
            st = ctx["tables"][tbl]
            if action == "menu":
                ctx["input_state"] = None
                self.tg.answer_callback(cb_id)
                t, kb = ui.render_mg_menu(tbl, st)
                self.tg.edit_or_send(chat_id, msg_id, t, kb)
                return
            if action == "pick":
                mode = parts[3] if len(parts) > 3 and parts[3] in ("win", "lose") else "win"
                ctx["input_state"] = {"kind": "mg_seq", "table": tbl, "mode": mode}
                self.tg.answer_callback(cb_id)
                t, kb = ui.render_mg_prompt(tbl, mode)
                self.tg.edit_or_send(chat_id, msg_id, t, kb)
                return
            if action == "off":
                ctx["input_state"] = None
                st["mg_mode"] = "off"
                st["mg_steps"] = []
                st["mg_step"] = 0
                self.tg.answer_callback(cb_id, "Đã chuyển về Cược đều")
                t, kb = ui.render_settings(tbl, st)
                self.tg.edit_or_send(chat_id, msg_id, t, kb)
                return
            self.tg.answer_callback(cb_id)
            return

        if data.startswith("cfg:"):
            parts = data.split(":")
            action = parts[1]
            if action == "baseline":
                bal = self._sync_balance(ctx, force=True)
                if bal is not None:
                    with self.lock:
                        ctx["initial_balance"] = bal
                        for st in ctx["tables"].values():
                            st["initial_balance"] = bal
                    self.storage.update_balance(tg_id, bal, reset_baseline=True)
                self.tg.answer_callback(cb_id, "Đã đặt lại mốc vốn!", show_alert=True)
                self._show_home(chat_id, edit_id)
                return

            tbl = normalize_table(parts[2]) or "md5"
            st = ctx["tables"][tbl]
            if action == "menu":
                self.tg.answer_callback(cb_id)
            elif action == "pm" and len(parts) >= 4:
                pm = config.normalize_play_mode(parts[3])
                st["play_mode"] = pm
                self.storage.save_table_settings(tg_id, tbl, st)
                self.tg.answer_callback(cb_id, "Cược cố định theo mức gốc đã cài")
            elif action == "betmenu":
                self.tg.answer_callback(cb_id)
                t, kb = ui.render_bet_presets(tbl, st["base_bet"])
                if edit_id:
                    self.tg.edit_message(chat_id, edit_id, t, kb)
                return
            elif action == "setbet" and len(parts) >= 4:
                st["base_bet"] = max(1000, int(parts[3]))
                self.storage.save_table_settings(tg_id, tbl, st)
                self.tg.answer_callback(cb_id, f"Cược gốc: {ui.fmt(st['base_bet'])}đ")
            elif action == "custombet":
                ctx["input_state"] = {"kind": "set_bet", "table": tbl}
                self.tg.answer_callback(cb_id)
                self.tg.send_message(
                    chat_id,
                    "✏️ Nhập mức cược gốc (vd: <code>5k</code>, <code>20000</code>):",
                    ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
                )
                return
            elif action == "airange":
                ctx["input_state"] = {"kind": "set_airange", "table": tbl}
                self.tg.answer_callback(cb_id)
                self.tg.send_message(
                    chat_id,
                    "📊 Nhập biên AI đánh nhỏ–to: <code>Min Max</code>\nVí dụ: <code>2k 25k</code> (hoặc <code>0 0</code> = tự động theo số dư).",
                    ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
                )
                return
            elif action in ("lot", "quad"):
                st["lot_enabled"] = True
                st["lot_quad_enabled"] = True
                self.tg.answer_callback(cb_id, "Lót 3T/3Đ và Lót Tứ luôn mặc định bật")
            elif action == "autowd":
                if not st.get("auto_withdraw", False):
                    client = ctx.get("client")
                    if not client:
                        self.tg.answer_callback(cb_id, f"Chưa đăng nhập {config.BOT_BRAND}", show_alert=True)
                        return
                    try:
                        banks = client.get_linked_banks()
                    except Exception:
                        banks = []
                    if not banks:
                        self.tg.answer_callback(cb_id, "Chưa liên kết ngân hàng!", show_alert=True)
                        self.tg.send_message(
                            chat_id,
                            "<b>◈ CHƯA LIÊN KẾT NGÂN HÀNG</b>\n\n"
                            "Làm nhanh 3 bước để bật <b>Auto rút</b>:\n"
                            "1. Bấm <b>◈ Thiết lập Bank ngay</b> bên dưới (hoặc <b>Menu → ⊖ RÚT TIỀN → Thiết lập Bank rút tiền</b>).\n"
                            "2. Chọn ngân hàng → nhập <b>Số tài khoản</b> và <b>Tên chủ TK không dấu</b> (IN HOA).\n"
                            "3. Xong quay lại bàn này bấm <b>↻ Tự rút khi đủ 200K</b> là chạy.",
                            ui.markup([
                                [ui.btn("🏦 Thiết lập Bank ngay", "bank:setup", style=ui.GREEN)],
                                [ui.btn("◀️ Quay lại bàn", f"cfg:menu:{tbl}", style=ui.RED, icon="back")],
                            ]),
                        )
                        return
                    st["stop_win"] = 200_000
                    st["auto_withdraw"] = True
                    self.storage.save_table_settings(tg_id, tbl, st)
                    self.tg.answer_callback(cb_id, f"Đã BẬT Auto rút 200K về {banks[0]['bankCode']} (tự dừng khi đủ 200K)")
                else:
                    st["auto_withdraw"] = False
                    self.storage.save_table_settings(tg_id, tbl, st)
                    self.tg.answer_callback(cb_id, "Đã TẮT Auto rút TP")
            elif action == "risk":
                ctx["input_state"] = {"kind": "set_risk", "table": tbl}
                self.tg.answer_callback(cb_id)
                self.tg.send_message(
                    chat_id,
                    "🛑 <b>CÀI DỪNG LỖ / CHỐT LÃI</b>\nNhập: <code>Dừng_lỗ Chốt_lãi</code>\nVí dụ: <code>200k 500k</code> (nhập <code>0</code> để tắt).",
                    ui.markup([[ui.btn("✖ Hủy", "menu:cancel_input", style=ui.RED)]]),
                )
                return
            t, kb = ui.render_settings(tbl, st)
            if edit_id:
                self.tg.edit_message(chat_id, edit_id, t, kb)
            else:
                self.tg.send_message(chat_id, t, kb)
            return

        self.tg.answer_callback(cb_id)

    @property
    def admin_api_secret(self) -> str:
        import hashlib, os as _os
        override = (_os.environ.get("ADMIN_JSON_KEY") or "").strip()
        if override:
            return override
        seed = f"lc79-adm-json:{config.BOT_TOKEN}:{sorted(config.ADMIN_TELEGRAM_IDS)}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]

    def _ensure_bg_learner(self) -> None:
        if hasattr(self, "_bg_engines"):
            return
        self._bg_engines = {"md5": None, "tx": None}
        self._bg_last_sid = {"md5": None, "tx": None}
        self._bg_pending = {"md5": None, "tx": None}
        self._bg_updated_at = 0

    def _bg_learn_loop(self) -> None:
        self._ensure_bg_learner()
        log.info("Thin bot mode: no internal algorithm loaded (external API required).")
        return
        while self.running:
            for tk in ("md5", "tx"):
                try:
                    rows = fetch_history(tk, config.MAX_HISTORY)
                    if not rows:
                        continue
                    eng = self._bg_engines[tk]
                    with self.lock:
                        eng.ingest(rows)
                        ordered = sorted(eng.recs.items(), key=lambda kv: kv[0])
                        if len(ordered) >= 2:
                            latest_sid, (latest_res, latest_tot, latest_dice) = ordered[-1]
                            prev_sid_seen = self._bg_last_sid.get(tk)
                            pend = self._bg_pending.get(tk)
                            if prev_sid_seen is None:
                                # Seed initial prediction
                                self._bg_last_sid[tk] = latest_sid
                                pred = eng.predict("ai")
                                self._bg_pending[tk] = {
                                    "for_after_sid": latest_sid,
                                    "pred": pred.get("side"),
                                    "p_side": pred.get("p", 0.5),
                                    "bridge": pred.get("bridge", ""),
                                    "prev_total": latest_tot,
                                }
                            elif str(latest_sid) != str(prev_sid_seen):
                                if pend and pend.get("pred") in (config.TAI, config.XIU):
                                    eng.record_round(
                                        sid=latest_sid,
                                        pred=pend["pred"],
                                        actual=latest_res,
                                        total=latest_tot,
                                        dice=latest_dice,
                                        bridge=pend.get("bridge", ""),
                                        p_side=pend.get("p_side", 0.5),
                                        prev_total=pend.get("prev_total"),
                                    )
                                self._bg_last_sid[tk] = latest_sid
                                pred = eng.predict("ai")
                                self._bg_pending[tk] = {
                                    "for_after_sid": latest_sid,
                                    "pred": pred.get("side"),
                                    "p_side": pred.get("p", 0.5),
                                    "bridge": pred.get("bridge", ""),
                                    "prev_total": latest_tot,
                                }
                        self._bg_updated_at = int(time.time())
                except Exception as exc:
                    log.debug("BG learn %s err: %s", tk, str(exc)[:80])
            time.sleep(18)

    def get_admin_json_stats(self) -> dict[str, Any]:
        self._ensure_bg_learner()
        with self.lock:
            return {"id": config.get_admin_username(), "version": "EXT-API-ONLY", "api_tx": self.storage.get_api_url("tx"), "api_md5": self.storage.get_api_url("md5")}
            m_tk = md5_full["thong_ke"]
            t_tk = tx_full["thong_ke"]
            tong = m_tk["tong_da_du_doan"] + t_tk["tong_da_du_doan"]
            dung = m_tk["so_tran_dung"] + t_tk["so_tran_dung"]
            sai = m_tk["so_tran_sai"] + t_tk["so_tran_sai"]
            wr = f"{round((dung / tong) * 100)}%" if tong > 0 else "0%"
            return {
                "id": config.get_admin_username(),
                "version": "EXT-API-ONLY",
                "type": f"{config.BOT_BRAND} Tài Xỉu - Thống kê tổng hợp 2 bàn (MD5 & Bàn Hũ)",
                "thong_ke_chung": {
                    "tong_da_du_doan": tong,
                    "so_tran_dung": dung,
                    "so_tran_sai": sai,
                    "win_rate_that": wr,
                },
                "md5": {
                    "version": md5_full["version"],
                    "type": md5_full["type"],
                    "thong_ke": m_tk,
                },
                "tx": {
                    "version": tx_full["version"],
                    "type": tx_full["type"],
                    "thong_ke": t_tk,
                },
            }

    def get_table_json_stats(self, table_key: str) -> dict[str, Any]:
        self._ensure_bg_learner()
        tk = "md5" if table_key == "md5" else "tx"
        with self.lock:
            pend_sid = (self._bg_pending.get(tk) or {}).get("sid")
            return self._fetch_external_prediction(tk) or {"ok": False, "error": "api_not_configured"}

    def run(self) -> None:
        self._ensure_bg_learner()
        threading.Thread(target=self._bg_learn_loop, daemon=True).start()
        if not config.LC79_BOT_USERNAME:
            me = self.tg.get_me()
            if me and me.get("username"):
                config.LC79_BOT_USERNAME = str(me["username"]).strip().lstrip("@")
                log.info("Auto-detected LC79 bot username: @%s", config.LC79_BOT_USERNAME)
        self.tg.set_commands()
        self.utils.start_background_loops()
        log.info("LC79 Telegram Bot đã khởi động...")
        offset = 0
        while self.running:
            updates = self.tg.get_updates(offset, timeout=config.POLL_TIMEOUT)
            for upd in updates:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                try:
                    if "message" in upd:
                        threading.Thread(target=self.handle_message, args=(upd["message"],), daemon=True).start()
                    elif "callback_query" in upd:
                        threading.Thread(target=self.handle_callback, args=(upd["callback_query"],), daemon=True).start()
                    elif "chat_member" in upd:
                        threading.Thread(target=self.handle_chat_member, args=(upd["chat_member"],), daemon=True).start()
                    elif "my_chat_member" in upd:
                        threading.Thread(target=self.handle_my_chat_member, args=(upd["my_chat_member"],), daemon=True).start()
                except Exception as exc:
                    log.exception("Update handler error: %s", exc)

    def shutdown(self) -> None:
        self.running = False
        self.utils.stop()
        for key in list(self.sockets.keys()):
            self._stop_table_socket(*key)


def _start_health_server(bot: LC79BotApp) -> None:
    import os
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    port_raw = os.environ.get("PORT", "").strip()
    if not port_raw:
        return
    try:
        port = int(port_raw)
    except ValueError:
        return

    started_at = time.time()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path_only = (self.path or "/").split("?", 1)[0].rstrip("/") or "/"
            if path_only in ("/api/tx", "/api/md5", "/api/all", "/api/stats"):
                if path_only == "/api/tx":
                    data_obj = bot.get_table_json_stats("tx")
                elif path_only == "/api/md5":
                    data_obj = bot.get_table_json_stats("md5")
                else:
                    data_obj = bot.get_admin_json_stats()
                payload = json.dumps(data_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            payload = json.dumps({
                "ok": True,
                "service": "lc79-telebot",
                "uptime_sec": int(time.time() - started_at),
                "active_users": len(bot.users),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    def _serve() -> None:
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", port), _Handler)
            log.info("Health server listening on 0.0.0.0:%d", port)
            srv.serve_forever()
        except Exception as exc:
            log.warning("Health server err: %s", str(exc)[:120])

    threading.Thread(target=_serve, daemon=True).start()


def main() -> None:
    if not config.BOT_TOKEN:
        print("Thiếu biến môi trường TELEGRAM_BOT_TOKEN! Xem file .env.example.", file=sys.stderr)
        sys.exit(2)
    bot = LC79BotApp(config.BOT_TOKEN)
    _start_health_server(bot)

    def _sig(_signum: int, _frame: Any) -> None:
        log.info("Đang tắt bot an toàn...")
        bot.shutdown()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        bot.run()
    except Exception:
        import traceback
        traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()
        raise


if __name__ == "__main__":
    main()
