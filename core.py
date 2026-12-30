"""core.py — Gộp gọn storage + ui + engine (tiện ích) + lc79_client + utils_bot.
Bot thuần client — nhận dự đoán từ API ngoài qua /setapi.
"""
from __future__ import annotations


# ==================== [STORAGE] ====================

import json
import os
import sqlite3
import threading
import time
from typing import Any

from cryptography.fernet import Fernet

import config


class Storage:
    def __init__(self, db_path: str | None = None, credential_key: str | None = None):
        self.db_path = db_path or config.DB_PATH
        self._key_override = (credential_key if credential_key is not None else config.CREDENTIAL_KEY).strip()
        self._lock = threading.RLock()
        self._cipher: Fernet | None = None
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        tg_id INTEGER PRIMARY KEY,
                        username TEXT NOT NULL DEFAULT '',
                        nickname TEXT NOT NULL DEFAULT '',
                        password_enc TEXT NOT NULL DEFAULT '',
                        access_token TEXT NOT NULL DEFAULT '',
                        jwt TEXT NOT NULL DEFAULT '',
                        last_balance INTEGER NOT NULL DEFAULT 0,
                        initial_balance INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS table_settings (
                        tg_id INTEGER NOT NULL,
                        table_key TEXT NOT NULL,
                        base_bet INTEGER NOT NULL DEFAULT 5000,
                        play_mode TEXT NOT NULL DEFAULT 'ai',
                        ai_min_bet INTEGER NOT NULL DEFAULT 0,
                        ai_max_bet INTEGER NOT NULL DEFAULT 0,
                        lot_enabled INTEGER NOT NULL DEFAULT 1,
                        lot_quad_enabled INTEGER NOT NULL DEFAULT 1,
                        lot_ratio INTEGER NOT NULL DEFAULT 20,
                        stop_loss INTEGER NOT NULL DEFAULT 0,
                        stop_win INTEGER NOT NULL DEFAULT 0,
                        daily_limit INTEGER NOT NULL DEFAULT 0,
                        auto_withdraw INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (tg_id, table_key)
                    );

                    CREATE TABLE IF NOT EXISTS bet_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tg_id INTEGER NOT NULL,
                        table_key TEXT NOT NULL,
                        sid TEXT NOT NULL,
                        pred TEXT,
                        result TEXT,
                        dice TEXT NOT NULL DEFAULT '',
                        total INTEGER,
                        pred_ok INTEGER,
                        placed INTEGER NOT NULL DEFAULT 0,
                        bet_amount INTEGER NOT NULL DEFAULT 0,
                        delta INTEGER,
                        md5_before TEXT NOT NULL DEFAULT '',
                        md5_raw TEXT NOT NULL DEFAULT '',
                        md5_after TEXT NOT NULL DEFAULT '',
                        md5_match INTEGER,
                        confidence REAL NOT NULL DEFAULT 0,
                        reason TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        UNIQUE (tg_id, table_key, sid)
                    );
                    CREATE INDEX IF NOT EXISTS idx_bet_history_user ON bet_history(tg_id, table_key, created_at DESC);
                    CREATE TABLE IF NOT EXISTS welcome_state (
                        tg_id INTEGER PRIMARY KEY,
                        last_sent_at REAL NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS bot_state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL DEFAULT '',
                        updated_at REAL NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS feedbacks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tg_id INTEGER NOT NULL,
                        tg_username TEXT NOT NULL DEFAULT '',
                        tg_name TEXT NOT NULL DEFAULT '',
                        photos_json TEXT NOT NULL DEFAULT '[]',
                        message TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL
                    );
                    """
                )
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(table_settings)").fetchall()}
                migrations = [
                    ("play_mode", "TEXT NOT NULL DEFAULT 'ai'"),
                    ("ai_min_bet", "INTEGER NOT NULL DEFAULT 0"),
                    ("ai_max_bet", "INTEGER NOT NULL DEFAULT 0"),
                    ("lot_enabled", "INTEGER NOT NULL DEFAULT 1"),
                    ("lot_quad_enabled", "INTEGER NOT NULL DEFAULT 1"),
                    ("lot_ratio", "INTEGER NOT NULL DEFAULT 20"),
                    ("auto_withdraw", "INTEGER NOT NULL DEFAULT 0"),
                ]
                for col, ddl in migrations:
                    if col not in cols:
                        conn.execute(f"ALTER TABLE table_settings ADD COLUMN {col} {ddl}")
                conn.commit()
            finally:
                conn.close()

    def _get_cipher(self) -> Fernet:
        if self._cipher is not None:
            return self._cipher
        with self._lock:
            if self._cipher is not None:
                return self._cipher
            if self._key_override:
                key = self._key_override.encode("ascii")
            else:
                key_path = self.db_path + ".key"
                if os.path.exists(key_path):
                    with open(key_path, "rb") as fh:
                        key = fh.read().strip()
                else:
                    key = Fernet.generate_key()
                    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(key)
            self._cipher = Fernet(key)
            return self._cipher

    def encrypt_secret(self, plain: str) -> str:
        if not plain:
            return ""
        return self._get_cipher().encrypt(plain.encode("utf-8")).decode("ascii")

    def decrypt_secret(self, token: str) -> str:
        if not token:
            return ""
        try:
            return self._get_cipher().decrypt(token.encode("ascii")).decode("utf-8")
        except Exception:
            return ""

    def save_user_auth(
        self,
        tg_id: int,
        *,
        username: str,
        nickname: str,
        access_token: str,
        jwt: str,
        balance: int = 0,
        password_md5: str | None = None,
        reset_baseline: bool = False,
    ) -> None:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    "SELECT password_enc, initial_balance FROM users WHERE tg_id=?", (tg_id,)
                ).fetchone()
                pw_enc = (
                    self.encrypt_secret(password_md5)
                    if password_md5
                    else (existing["password_enc"] if existing else "")
                )
                init_bal = (
                    int(balance)
                    if reset_baseline or not existing
                    else int(existing["initial_balance"] or balance)
                )
                conn.execute(
                    """
                    INSERT INTO users (tg_id, username, nickname, password_enc, access_token, jwt,
                                       last_balance, initial_balance, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tg_id) DO UPDATE SET
                        username=excluded.username,
                        nickname=excluded.nickname,
                        password_enc=excluded.password_enc,
                        access_token=excluded.access_token,
                        jwt=excluded.jwt,
                        last_balance=excluded.last_balance,
                        initial_balance=excluded.initial_balance,
                        updated_at=excluded.updated_at
                    """,
                    (tg_id, username, nickname, pw_enc, access_token, jwt, int(balance), init_bal, now),
                )
                conn.commit()
            finally:
                conn.close()

    def update_user_password(self, tg_id: int, new_password_md5: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE users SET password_enc=?, updated_at=? WHERE tg_id=?",
                    (self.encrypt_secret(new_password_md5), time.time(), tg_id),
                )
                conn.commit()
            finally:
                conn.close()

    def load_user(self, tg_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
                if not row:
                    return None
                data = dict(row)
                data["password_md5"] = self.decrypt_secret(data.get("password_enc") or "")
                return data
            finally:
                conn.close()

    def update_balance(self, tg_id: int, balance: int, reset_baseline: bool = False) -> None:
        with self._lock:
            conn = self._connect()
            try:
                if reset_baseline:
                    conn.execute(
                        "UPDATE users SET last_balance=?, initial_balance=?, updated_at=? WHERE tg_id=?",
                        (int(balance), int(balance), time.time(), tg_id),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET last_balance=?, updated_at=? WHERE tg_id=?",
                        (int(balance), time.time(), tg_id),
                    )
                conn.commit()
            finally:
                conn.close()

    def clear_user_auth(self, tg_id: int) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM users WHERE tg_id=?", (tg_id,))
                conn.commit()
            finally:
                conn.close()

    def reset_user_all(self, tg_id: int) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM bet_history WHERE tg_id=?", (tg_id,))
                conn.execute("DELETE FROM table_settings WHERE tg_id=?", (tg_id,))
                conn.execute("DELETE FROM users WHERE tg_id=?", (tg_id,))
                conn.commit()
            finally:
                conn.close()

    def save_table_settings(self, tg_id: int, table_key: str, st: dict[str, Any]) -> None:
        play_mode = config.normalize_play_mode(st.get("play_mode"))
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO table_settings (
                        tg_id, table_key, base_bet, play_mode,
                        ai_min_bet, ai_max_bet, lot_enabled, lot_quad_enabled, lot_ratio,
                        stop_loss, stop_win, daily_limit, auto_withdraw
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tg_id, table_key) DO UPDATE SET
                        base_bet=excluded.base_bet,
                        play_mode=excluded.play_mode,
                        ai_min_bet=excluded.ai_min_bet,
                        ai_max_bet=excluded.ai_max_bet,
                        lot_enabled=excluded.lot_enabled,
                        lot_quad_enabled=excluded.lot_quad_enabled,
                        lot_ratio=excluded.lot_ratio,
                        stop_loss=excluded.stop_loss,
                        stop_win=excluded.stop_win,
                        daily_limit=excluded.daily_limit,
                        auto_withdraw=excluded.auto_withdraw
                    """,
                    (
                        tg_id,
                        table_key,
                        int(st.get("base_bet") or 5000),
                        play_mode,
                        max(0, int(st.get("ai_min_bet") or 0)),
                        max(0, int(st.get("ai_max_bet") or 0)),
                        1,
                        1,
                        max(5, min(50, int(st.get("lot_ratio") or 20))),
                        int(st.get("stop_loss") or 0),
                        int(st.get("stop_win") or 0),
                        int(st.get("daily_limit") or 0),
                        1 if st.get("auto_withdraw", False) else 0,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def load_table_settings(self, tg_id: int, table_key: str) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM table_settings WHERE tg_id=? AND table_key=?",
                    (tg_id, table_key),
                ).fetchone()
                if not row:
                    return {}
                d = dict(row)
                d["play_mode"] = config.normalize_play_mode(d.get("play_mode") or d.get("mode"))
                d["lot_enabled"] = True
                d["lot_quad_enabled"] = True
                d["lot_ratio"] = max(5, min(50, int(d.get("lot_ratio") or 20)))
                d["auto_withdraw"] = bool(d.get("auto_withdraw", 0))
                return d
            finally:
                conn.close()

    def save_bet_record(self, tg_id: int, table_key: str, rec: dict[str, Any]) -> None:
        dice_val = rec.get("dice") or []
        dice_str = json.dumps(dice_val) if isinstance(dice_val, (list, tuple)) else str(dice_val)
        pred_ok = None if rec.get("pred_ok") is None else (1 if rec["pred_ok"] else 0)
        md5_match = None if rec.get("md5_match") is None else (1 if rec["md5_match"] else 0)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO bet_history (
                        tg_id, table_key, sid, pred, result, dice, total, pred_ok,
                        placed, bet_amount, delta,
                        md5_before, md5_raw, md5_after, md5_match,
                        confidence, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tg_id, table_key, sid) DO UPDATE SET
                        pred=excluded.pred,
                        result=excluded.result,
                        dice=excluded.dice,
                        total=excluded.total,
                        pred_ok=excluded.pred_ok,
                        placed=excluded.placed,
                        bet_amount=excluded.bet_amount,
                        delta=excluded.delta,
                        md5_before=excluded.md5_before,
                        md5_raw=excluded.md5_raw,
                        md5_after=excluded.md5_after,
                        md5_match=excluded.md5_match,
                        confidence=excluded.confidence,
                        reason=excluded.reason
                    """,
                    (
                        tg_id,
                        table_key,
                        str(rec.get("sid") or "?"),
                        rec.get("pred"),
                        rec.get("res"),
                        dice_str,
                        rec.get("total"),
                        pred_ok,
                        1 if rec.get("placed") else 0,
                        int(rec.get("bet") or 0),
                        rec.get("delta"),
                        str(rec.get("md5_before") or ""),
                        str(rec.get("md5_raw") or ""),
                        str(rec.get("md5_after") or ""),
                        md5_match,
                        float(rec.get("confidence") or 0.0),
                        str(rec.get("reason") or "")[:160],
                        float(rec.get("ts") or time.time()),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def get_recent_bets(self, tg_id: int, table_key: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._connect()
            try:
                if table_key:
                    rows = conn.execute(
                        "SELECT * FROM bet_history WHERE tg_id=? AND table_key=? ORDER BY created_at DESC LIMIT ?",
                        (tg_id, table_key, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM bet_history WHERE tg_id=? ORDER BY created_at DESC LIMIT ?",
                        (tg_id, limit),
                    ).fetchall()
                out = []
                for row in rows:
                    d = dict(row)
                    try:
                        d["dice"] = json.loads(d["dice"]) if d.get("dice") else []
                    except Exception:
                        d["dice"] = []
                    d["pred_ok"] = None if d["pred_ok"] is None else bool(d["pred_ok"])
                    d["md5_match"] = None if d["md5_match"] is None else bool(d["md5_match"])
                    d["placed"] = bool(d["placed"])
                    out.append(d)
                return out
            finally:
                conn.close()

    def get_bet_stats(self, tg_id: int, table_key: str | None = None) -> dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                if table_key:
                    row = conn.execute(
                        """
                        SELECT
                            COUNT(*) AS total_seen,
                            SUM(CASE WHEN placed = 1 THEN 1 ELSE 0 END) AS placed_total,
                            SUM(CASE WHEN placed = 1 AND pred_ok = 1 THEN 1 ELSE 0 END) AS wins,
                            SUM(CASE WHEN placed = 1 AND pred_ok = 0 THEN 1 ELSE 0 END) AS losses,
                            SUM(CASE WHEN placed = 1 THEN bet_amount ELSE 0 END) AS total_bet,
                            SUM(CASE WHEN placed = 1 THEN COALESCE(delta, 0) ELSE 0 END) AS net_pnl,
                            SUM(CASE WHEN md5_match = 0 THEN 1 ELSE 0 END) AS md5_mismatch
                        FROM bet_history
                        WHERE tg_id=? AND table_key=?
                        """,
                        (tg_id, table_key),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT
                            COUNT(*) AS total_seen,
                            SUM(CASE WHEN placed = 1 THEN 1 ELSE 0 END) AS placed_total,
                            SUM(CASE WHEN placed = 1 AND pred_ok = 1 THEN 1 ELSE 0 END) AS wins,
                            SUM(CASE WHEN placed = 1 AND pred_ok = 0 THEN 1 ELSE 0 END) AS losses,
                            SUM(CASE WHEN placed = 1 THEN bet_amount ELSE 0 END) AS total_bet,
                            SUM(CASE WHEN placed = 1 THEN COALESCE(delta, 0) ELSE 0 END) AS net_pnl,
                            SUM(CASE WHEN md5_match = 0 THEN 1 ELSE 0 END) AS md5_mismatch
                        FROM bet_history
                        WHERE tg_id=?
                        """,
                        (tg_id,),
                    ).fetchone()
                return {
                    "total_seen": int(row["total_seen"] or 0),
                    "placed_total": int(row["placed_total"] or 0),
                    "wins": int(row["wins"] or 0),
                    "losses": int(row["losses"] or 0),
                    "total_bet": int(row["total_bet"] or 0),
                    "net_pnl": int(row["net_pnl"] or 0),
                    "md5_mismatch": int(row["md5_mismatch"] or 0),
                }
            finally:
                conn.close()

    def get_md5_audit_stats(self, tg_id: int) -> dict[str, int]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN md5_match = 1 THEN 1 ELSE 0 END) AS matched,
                        SUM(CASE WHEN md5_match = 0 THEN 1 ELSE 0 END) AS mismatched
                    FROM bet_history
                    WHERE tg_id=? AND md5_before != '' AND md5_raw != ''
                    """,
                    (tg_id,),
                ).fetchone()
                return {
                    "total": int(row["total"] or 0),
                    "matched": int(row["matched"] or 0),
                    "mismatched": int(row["mismatched"] or 0),
                }
            finally:
                conn.close()

    def get_welcome_last_sent(self, tg_id: int) -> float:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT last_sent_at FROM welcome_state WHERE tg_id=?", (int(tg_id),)).fetchone()
                return float(row["last_sent_at"]) if row else 0.0
            finally:
                conn.close()

    def set_welcome_last_sent(self, tg_id: int, ts: float) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO welcome_state (tg_id, last_sent_at) VALUES (?, ?) "
                    "ON CONFLICT(tg_id) DO UPDATE SET last_sent_at=excluded.last_sent_at",
                    (int(tg_id), float(ts)),
                )
                conn.commit()
            finally:
                conn.close()

    def list_welcome_users(self) -> list[tuple[int, float]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT tg_id, last_sent_at FROM welcome_state").fetchall()
                return [(int(r["tg_id"]), float(r["last_sent_at"])) for r in rows]
            finally:
                conn.close()

    def touch_user(self, tg_id: int) -> None:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO welcome_state (tg_id, last_sent_at) VALUES (?, ?) "
                    "ON CONFLICT(tg_id) DO UPDATE SET last_sent_at=excluded.last_sent_at",
                    (int(tg_id), now),
                )
                conn.commit()
            finally:
                conn.close()

    def list_all_user_ids(self) -> list[int]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT tg_id FROM users UNION SELECT tg_id FROM welcome_state"
                ).fetchall()
                return [int(r["tg_id"]) for r in rows if int(r["tg_id"])]
            finally:
                conn.close()

    def add_feedback(
        self,
        tg_id: int,
        tg_username: str,
        tg_name: str,
        photo_ids: list[str],
        message: str,
    ) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "INSERT INTO feedbacks (tg_id, tg_username, tg_name, photos_json, message, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        int(tg_id),
                        str(tg_username or ""),
                        str(tg_name or ""),
                        json.dumps(list(photo_ids)),
                        str(message or ""),
                        time.time(),
                    ),
                )
                conn.commit()
                return int(cur.lastrowid or 0)
            finally:
                conn.close()

    def get_state(self, key: str, default: str = "") -> str:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value FROM bot_state WHERE key=?", (str(key),)).fetchone()
                return str(row["value"]) if row else default
            finally:
                conn.close()

    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO bot_state (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (str(key), str(value), time.time()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_maintenance(self) -> bool:
        return self.get_state("maintenance_mode", "0").strip().lower() in ("1", "true", "on", "yes")

    def set_maintenance(self, enabled: bool) -> None:
        self.set_state("maintenance_mode", "1" if enabled else "0")

    def get_invert_mode(self) -> bool:
        return self.get_state("invert_mode", "0").strip().lower() in ("1", "true", "on", "yes")

    def set_invert_mode(self, enabled: bool) -> None:
        self.set_state("invert_mode", "1" if enabled else "0")

    def get_api_url(self, table_key: str) -> str:
        tk = "md5" if str(table_key).lower() == "md5" else "tx"
        return self.get_state(f"ext_api_{tk}_url", "").strip()

    def set_api_url(self, table_key: str, url: str) -> None:
        tk = "md5" if str(table_key).lower() == "md5" else "tx"
        self.set_state(f"ext_api_{tk}_url", str(url or "").strip())

    def get_required_groups(self) -> list[dict[str, Any]]:
        raw = self.get_state("required_groups", "[]").strip()
        try:
            data = json.loads(raw) if raw else []
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict) and x.get("url")]
        except Exception:
            pass
        return []

    def set_required_groups(self, groups: list[dict[str, Any]]) -> None:
        clean = [
            {
                "url": str(g.get("url") or "").strip(),
                "chat_id": g.get("chat_id"),
                "title": str(g.get("title") or "").strip(),
            }
            for g in (groups or [])
            if str(g.get("url") or "").strip()
        ]
        self.set_state("required_groups", json.dumps(clean, ensure_ascii=False))

    def has_started_user(self, tg_id: int) -> bool:
        try:
            tid = int(tg_id)
            with self._lock:
                cur = self._conn.execute(
                    "SELECT 1 FROM bot_users WHERE telegram_id = ? LIMIT 1",
                    (tid,),
                )
                if cur.fetchone():
                    return True
                cur2 = self._conn.execute(
                    "SELECT 1 FROM user_settings WHERE telegram_id = ? LIMIT 1",
                    (tid,),
                )
                return bool(cur2.fetchone())
        except Exception:
            return False


# ==================== [UI] ====================

import html
import time
from datetime import datetime
from typing import Any

import config

BLUE = "primary"
GREEN = "success"
RED = "danger"

DICE_ICONS = {1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣", 5: "5️⃣", 6: "6️⃣"}


def esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def fmt(n: Any) -> str:
    try:
        return f"{int(round(float(n))):,}".replace(",", ".")
    except (TypeError, ValueError):
        return "0"


def fmt_short(n: Any) -> str:
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "0"
    if abs(v) >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if abs(v) >= 1_000:
        return f"{v / 1_000:.0f}K"
    return fmt(v)


def signed(n: Any) -> str:
    if n is None:
        return "—"
    v = int(round(float(n)))
    if v > 0:
        return f"+{fmt(v)}đ"
    if v < 0:
        return f"-{fmt(-v)}đ"
    return "0đ"


def side_badge(side: str | None) -> str:
    if side == config.TAI:
        return "🔴 <b>TÀI</b>"
    if side == config.XIU:
        return "🔵 <b>XỈU</b>"
    return "⚪ <b>—</b>"


def dice_row(dice: list[Any] | None) -> str:
    if not dice:
        return "—"
    if len(dice) != 3:
        return "—"
    icons = " ".join(DICE_ICONS.get(int(d), str(d)) for d in dice)
    return f"{icons} ({'-'.join(str(int(d)) for d in dice)})"


def road_strip(road: list[str], count: int = 10) -> str:
    if not road:
        return "<i>Đang nạp...</i>"
    return "".join("🔴" if x == config.TAI else "🔵" for x in road[-count:])


def legs_summary(legs: list[dict[str, Any]] | None) -> str:
    if not legs:
        return ""
    parts = []
    for leg in legs:
        if leg.get("role") == "main":
            continue
        lbl = str(leg.get("type"))
        parts.append(f"{lbl} {fmt_short(leg.get('amount', 0))}")
    return " • ".join(parts)


def ts_vn(epoch: float | None = None) -> str:
    dt = datetime.fromtimestamp(epoch if epoch is not None else time.time(), tz=config.VN_TZ)
    return dt.strftime("%H:%M:%S")


def _icon_id(key: str | None) -> str | None:
    if not key:
        return None
    val = str(getattr(config, "ICON_CUSTOM_EMOJI", {}).get(key) or "").strip()
    return val or None


def _strip_leading_emoji(label: str) -> str:
    """Remove a leading emoji token when pairing a button with an SVG custom emoji icon."""
    s = str(label or "")
    parts = s.split(" ", 1)
    if len(parts) == 2 and parts[0] and not any(ch.isalnum() for ch in parts[0]):
        return parts[1].lstrip()
    return s


def btn(
    text: str,
    callback_data: str | None = None,
    *,
    style: str | None = None,
    icon: str | None = None,
    icon_custom_emoji_id: str | None = None,
    copy_text: str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    label = str(text)
    cid = str(icon_custom_emoji_id or "").strip() or _icon_id(icon)
    if cid:
        # Hybrid SVG + Emoji: use crisp SVG icon without duplicating leading standard emoji
        label = _strip_leading_emoji(label)
    b: dict[str, Any] = {"text": label}
    if style in (BLUE, GREEN, RED):
        b["style"] = style
    if cid:
        b["icon_custom_emoji_id"] = cid
    if copy_text is not None:
        b["copy_text"] = {"text": str(copy_text)[:256]}
    elif url:
        b["url"] = str(url)
    elif callback_data is not None:
        if len(callback_data.encode("utf-8")) > 64:
            raise ValueError(f"callback_data vượt 64 bytes: {callback_data}")
        b["callback_data"] = callback_data
    return b


def markup(rows: list[list[dict[str, Any]]]) -> dict[str, Any]:
    return {"inline_keyboard": [r for r in rows if r]}


def strip_button_styles(reply_markup: dict[str, Any] | None) -> dict[str, Any] | None:
    if not reply_markup or "inline_keyboard" not in reply_markup:
        return reply_markup
    clean_rows = []
    for row in reply_markup["inline_keyboard"]:
        new_row = [{k: v for k, v in b.items() if k not in ("style", "icon_custom_emoji_id")} for b in row]
        clean_rows.append(new_row)
    return {"inline_keyboard": clean_rows}


def _tg_profile_block(tg_info: dict[str, Any] | None) -> str:
    if not tg_info:
        return ""
    name = esc(tg_info.get("name") or "bạn")
    tid = esc(tg_info.get("id") or "—")
    uname_raw = str(tg_info.get("username") or "").strip().lstrip("@")
    uname = f"@{esc(uname_raw)}" if uname_raw else "<i>Chưa đặt</i>"
    vip_badge = " · 👑 <b>ADMIN</b>" if tg_info.get("is_admin") else " · 🆓 <b>FREE</b>"
    return (
        f"👤 <b>Xin chào, {name}!</b>{vip_badge}\n"
        f"🆔 <i>ID</i> · <code>{tid}</code>\n"
        f"🔒 <i>Nick</i> · {uname}\n"
    )


def render_welcome_logged_out(tg_info: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    prof = _tg_profile_block(tg_info)
    prof_section = f"{prof}\n" if prof else ""
    text = (
        f"◈ <b>{config.BOT_BRAND} · AUTO 2 BÀN</b>\n"
        "<i>Nhanh gọn · Tự tính vốn · Bảo mật phiên</i>\n\n"
        f"{prof_section}"
        "<blockquote>"
        "<b>• 2 bàn độc lập:</b> TX MD5 &amp; Bàn Hũ\n"
        "<b>• Quản lý vốn:</b> Cược đều, nhồi lãi thắng &amp; gỡ vốn thua\n"
        "<b>• Giao dịch:</b> Nạp QR &amp; rút ngân hàng trực tiếp"
        "</blockquote>\n"
        f"<i>Hỗ trợ:</i> <b>{esc(config.get_admin_username())}</b>"
    )
    rows = [
        [btn("🔐 ĐĂNG NHẬP", "auth:login", style=GREEN, icon="login")],
        [btn("📖 HDSD", "menu:help", style=BLUE, icon="help")],
    ]
    kb = markup(rows)
    return text, kb


def render_home(user_ctx: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    nick = esc(user_ctx.get("nickname") or user_ctx.get("username") or "—")
    bal_num = int(user_ctx.get("balance") or 0)
    bal = fmt(bal_num)
    profit = int(user_ctx.get("session_profit") or 0)

    t_md5 = user_ctx["tables"]["md5"]
    t_tx = user_ctx["tables"]["tx"]
    active_tk = "tx" if t_tx["auto"] else ("md5" if t_md5["auto"] else None)
    active_any = active_tk is not None
    ref_st = t_tx if active_tk == "tx" else (t_md5 if active_tk == "md5" else t_tx)
    ws_ok = bool(t_tx.get("ws_connected") or t_md5.get("ws_connected"))

    conn_txt = "🟢 Đã kết nối" if ws_ok else "⚪ Sẵn sàng"
    auto_txt = (
        f"🟢 Bật — {config.TABLES[active_tk]['short']}"
        if active_tk
        else "⚪ Tắt"
    )
    base_bet = int(ref_st.get("base_bet") or config.DEFAULT_BASE_BET)

    tp_val = int(ref_st.get("stop_win") or 0)
    sl_val = int(ref_st.get("stop_loss") or 0)
    tp_txt = f"<code>{fmt(tp_val)} VNĐ</code>" if tp_val > 0 else "Chưa đặt"
    sl_txt = f"<code>{fmt(sl_val)} VNĐ</code>" if sl_val > 0 else "Chưa đặt"
    pnl_sign = "+" if profit > 0 else ""
    pnl_txt = f"{pnl_sign}{fmt(profit)} VNĐ"
    role_tag = " · 👑 <b>ADMIN</b>" if user_ctx.get("is_admin") else ""

    text = (
        f"◈ <b>{config.BOT_BRAND} · BẢNG ĐIỀU KHIỂN</b>{role_tag}\n"
        "<blockquote>"
        f"<b>Tài khoản:</b> {nick}\n"
        f"<b>Trạng thái:</b> {conn_txt} · <b>Auto:</b> {auto_txt}\n"
        f"<b>Số dư:</b> <b><code>{bal} VNĐ</code></b>\n"
        f"<b>Lãi/lỗ:</b> <code>{pnl_txt}</code>"
        "</blockquote>\n"
        "<blockquote>"
        f"<b>Mức cược gốc:</b> <code>{fmt(base_bet)} VNĐ</code>\n"
        f"<b>Chốt lãi:</b> {tp_txt}  |  <b>Cắt lỗ:</b> {sl_txt}"
        "</blockquote>\n"
        "<i>Chỉ bật Auto <b>1 bàn cùng lúc</b> để giữ nhịp vốn. "
        "Bấm <b>MD5</b> hoặc <b>HŨ</b> để cài đặt cược riêng từng bàn.</i>"
    )

    toggle_target = active_tk or "tx"
    rows: list[list[dict[str, Any]]] = [
        [
            btn(("🟢 " if t_md5["auto"] else "🔒 ") + "MD5", "cfg:menu:md5", style=GREEN if t_md5["auto"] else BLUE, icon="md5"),
            btn(("🟢 " if t_tx["auto"] else "🏺 ") + "HŨ", "cfg:menu:tx", style=GREEN if t_tx["auto"] else BLUE, icon="tx"),
        ],
        [
            btn("⚡ Rút 200K: BẬT" if (bool(ref_st.get("auto_withdraw", False)) and int(ref_st.get("stop_win") or 0) >= 200_000) else "⚡ Rút 200K: TẮT", f"cfg:autowd:{toggle_target}", icon="autowd", style=GREEN if (bool(ref_st.get("auto_withdraw", False)) and int(ref_st.get("stop_win") or 0) >= 200_000) else RED),
        ],
        [
            btn("💳 NẠP TIỀN", "wallet:deposit", style=GREEN, icon="deposit"),
            btn("💸 RÚT TIỀN", "wallet:withdraw", style=RED, icon="withdraw"),
        ],
        [
            btn("📊 THỐNG KÊ", "stats:view:all", style=BLUE, icon="stats"),
            btn("🛠 TIỆN ÍCH", "ut:hub", style=GREEN, icon="util"),
        ],
        [
            btn("🚪 ĐĂNG XUẤT", "auth:logout_confirm", style=RED, icon="logout"),
        ],
    ]
    if user_ctx.get("is_admin"):
        rows.append([btn("👑 BẢNG ADMIN", "admin:panel", style=BLUE, icon="admin")])
    return text, markup(rows)

def render_live_card(
    table_key: str,
    st: dict[str, Any],
    card: dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    cfg = config.TABLES[table_key]
    tbl_name = "BÀN MD5" if cfg.get("has_md5") else "BÀN HŨ"
    tbl_short = "MD5" if cfg.get("has_md5") else "HŨ"
    sid = str(card.get("sid") or st.get("session_id") or "?").strip()
    phase = str(card.get("phase") or "BETTING").upper()
    pred = card.get("pred")
    actual = card.get("actual")
    dice = card.get("dice") or []
    placed = bool(card.get("placed"))
    skipped = bool(card.get("skipped"))
    bet_amt = int(card.get("bet") or 0)
    pred_ok = card.get("pred_ok")
    bal_val = int(card.get("balance") if card.get("balance") is not None else (st.get("balance") or 0))
    status_note = str(card.get("status_note") or "").strip()

    if phase == "SETTLED":
        res_lbl = "TÀI" if actual == config.TAI else ("XỈU" if actual == config.XIU else "—")
        dice_txt = "-".join(str(x) for x in dice) if dice else "?-?-?"
        is_no_hu = (table_key == "tx") and (len(dice) == 3) and (dice == [1, 1, 1] or dice == [6, 6, 6])

        if placed and bet_amt > 0:
            if pred_ok:
                payout = int(round(bet_amt * (1.0 + config.WIN_NET_RATE)))
                outcome_line = f"<b>✅✅✅ HÚP {res_lbl}</b>  <code>+{fmt(payout)}đ</code>"
            else:
                outcome_line = f"<b>❌SAI {res_lbl}</b>  <code>-{fmt(bet_amt)}đ</code>"
        else:
            if pred_ok is True:
                outcome_line = f"<b>✅ ĐÚNG {res_lbl}</b> <i>(không cược)</i>"
            elif pred_ok is False:
                outcome_line = f"<b>❌SAI {res_lbl}</b> <i>(không cược)</i>"
            else:
                outcome_line = f"<b>KẾT QUẢ: {res_lbl}</b>"

        pred_lbl = "TÀI" if pred == config.TAI else ("XỈU" if pred == config.XIU else "—")
        bet_info = f"<b><code>-{fmt(bet_amt)}đ</code></b>" if (placed and bet_amt > 0) else "<i>không cược</i>"
        header = f"◈ <b>{config.BOT_BRAND} · {tbl_name}</b>  <code>#{esc(sid)}</code>"
        body = [
            f"<i>Dự đoán:</i> <b>{pred_lbl}</b>  ·  <i>Cược:</i> {bet_info}",
            f"<i>Kết quả:</i> <b><code>[{dice_txt}]</code></b>  ·  {outcome_line}",
        ]
        if is_no_hu:
            jp_won = int(card.get("jackpot_won") or 0)
            if jp_won > 0:
                body.insert(0, f"💥 <b>NỔ HŨ</b>  <code>+{fmt(jp_won)}đ</code>")
            else:
                jp_val = int(card.get("jackpot") or st.get("jackpot") or 0)
                if jp_val > 0:
                    body.insert(0, f"💥 <b>NỔ HŨ</b>  <i>(hũ: {fmt(jp_val)}đ)</i>")
        if cfg.get("has_md5") and card.get("md5_match") is False:
            body.append("<i>Hash MD5:</i> <b>⚠️ Đã chỉnh kết quả</b>")
        body.append(f"<i>Số dư:</i> <b><code>{fmt(bal_val)}đ</code></b>")
        return f"{header}\n<blockquote>" + "\n".join(body) + "</blockquote>", None

    pred_txt = "TÀI" if pred == config.TAI else ("XỈU" if pred == config.XIU else "—")
    raw_bridge = str(card.get("bridge") or "").strip()
    if not raw_bridge or "api" in raw_bridge.lower() or raw_bridge.lower().startswith("ai:"):
        raw_bridge = "Theo tín hiệu"

    bal_before = card.get("balance_before")
    if placed and bet_amt > 0:
        bet_line = f"<i>Đã cược:</i> <b><code>-{fmt(bet_amt)}đ</code></b>"
        if bal_before is not None and int(bal_before) > 0:
            bal_line = f"<i>Số dư còn:</i> <b><code>{fmt(bal_val)}đ</code></b> <i>(từ {fmt(int(bal_before))}đ)</i>"
        else:
            bal_line = f"<i>Số dư còn:</i> <b><code>{fmt(bal_val)}đ</code></b>"
    elif skipped:
        bet_line = "<i>Lệnh:</i> <b>Bỏ qua</b>"
        bal_line = f"<i>Số dư:</i> <b><code>{fmt(bal_val)}đ</code></b>"
    elif "không đủ" in status_note.lower() or "thiếu" in status_note.lower():
        bet_line = "<i>Lệnh:</i> <b>Thiếu vốn</b>"
        bal_line = f"<i>Số dư:</i> <b><code>{fmt(bal_val)}đ</code></b>"
    elif "chờ " in status_note.lower():
        bet_line = f"<i>Trạng thái:</i> <b>{esc(status_note)}</b>"
        bal_line = f"<i>Số dư:</i> <b><code>{fmt(bal_val)}đ</code></b>"
    else:
        bet_line = "<i>Lệnh:</i> <b>Chờ vào lệnh</b>"
        bal_line = f"<i>Số dư:</i> <b><code>{fmt(bal_val)}đ</code></b>"

    header = f"◈ <b>{config.BOT_BRAND} · {tbl_name}</b>  <code>#{esc(sid)}</code>"
    body = [
        f"<i>Dự đoán:</i> <b>{pred_txt}</b>  ·  <i>{esc(raw_bridge)}</i>",
        bet_line,
        bal_line,
    ]
    return f"{header}\n<blockquote>" + "\n".join(body) + "</blockquote>", None


def render_deposit_menu(balance: int) -> tuple[str, dict[str, Any]]:
    text = (
        "◈ <b>NẠP TIỀN QR</b>\n\n"
        "<blockquote>Nạp tiền này là nạp tiền vào tài khoản game của bạn, không phải vào cho tôi. Nếu bạn không yên tâm, có thể vào trực tiếp web app game chính thức để nạp.</blockquote>\n\n"
        f"💰 Số dư hiện tại: <b><code>{fmt(balance)}đ</code></b>\n"
        "<i>Chọn mệnh giá (tối thiểu 10.000đ)</i>"
    )
    kb = markup([
        [
            btn("50.000đ", "dep:amt:50000", style=GREEN),
            btn("100.000đ", "dep:amt:100000", style=GREEN),
            btn("200.000đ", "dep:amt:200000", style=GREEN),
        ],
        [
            btn("500.000đ", "dep:amt:500000", style=BLUE),
            btn("1.000.000đ", "dep:amt:1000000", style=BLUE),
            btn("2.000.000đ", "dep:amt:2000000", style=BLUE),
        ],
        [
            btn("✏️ Nhập số khác", "dep:custom", style=BLUE),
            btn("🏠 Menu", "menu:home", style=RED, icon="home"),
        ],
    ])
    return text, kb


def render_deposit_qr_caption(deposit: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    amount = int(deposit.get("amount") or 0)
    bank = str(deposit.get("bank") or "NGÂN HÀNG").upper()
    acc_name = str(deposit.get("account_name") or "—")
    acc_num = str(deposit.get("account_number") or "").strip()
    is_masked = (not acc_num) or set(acc_num) == {"*"}
    memo = str(deposit.get("message") or "").strip()
    pay_url = str(deposit.get("url") or "").strip()
    exp_ts = float(deposit.get("created_at") or time.time()) + int(deposit.get("expired") or 300)
    exp_str = datetime.fromtimestamp(exp_ts, tz=config.VN_TZ).strftime("%H:%M:%S")

    lines = [
        f"<b>💳 NẠP <code>{fmt(amount)}đ</code> • {esc(bank)}</b>",
        "<blockquote>Nạp tiền này là nạp tiền vào tài khoản game của bạn, không phải vào cho tôi. Nếu bạn không yên tâm, có thể vào trực tiếp web app game chính thức để nạp.</blockquote>",
        f"👤 <b>{esc(acc_name)}</b>",
    ]
    if not is_masked:
        lines.append(f"🔢 STK: <code>{esc(acc_num)}</code>")
    lines.append(f"📝 ND CK: <code>{esc(memo or '—')}</code> <i>(bắt buộc đúng)</i>")
    lines.append(f"⏳ Hết hạn: <code>{exp_str}</code> (VN)")

    rows: list[list[dict[str, Any]]] = []
    copy_row = []
    if not is_masked:
        copy_row.append(btn("🏦 Copy STK", copy_text=acc_num, style=BLUE))
    if memo:
        copy_row.append(btn("📝 Copy ND", copy_text=memo, style=GREEN))
    if copy_row:
        rows.append(copy_row)
    rows.append([btn(f"💵 Copy tiền ({fmt(amount)})", copy_text=str(amount), style=BLUE)])
    if pay_url.startswith("https://"):
        rows.append([btn("🌐 Mở cổng TT", url=pay_url, style=GREEN)])
    rows.append([
        btn("💰 Check số dư", "wallet:balance", style=GREEN),
        btn("🏠 Menu", "menu:home", style=RED, icon="home"),
    ])
    return "\n".join(lines), markup(rows)


def render_withdraw_menu(
    balance: int,
    banks: list[dict[str, Any]],
    cfg_w: dict[str, Any],
    history: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    minimum = int(cfg_w.get("minimum") or config.MIN_WITHDRAW_BANK)
    maximum = int(cfg_w.get("maximum") or config.MAX_WITHDRAW_BANK)
    lines = [
        "<b>💸 RÚT TIỀN NGÂN HÀNG</b>",
        f"💰 <b>Số dư:</b> <b><code>{fmt(balance)}đ</code></b>",
    ]
    if banks:
        b0 = banks[0]
        tail = b0["accountNumber"][-4:]
        lines.append(
            f"🏦 <b>{esc(b0['bankCode'])}</b> • <code>****{esc(tail)}</code> • <b>{esc(b0['accountName'])}</b>"
        )
    else:
        lines.append("⚠️ Chưa tìm thấy ví ngân hàng trong <code>wallet-used</code>.")
    lines.append(f"ℹ️ Hạn mức: <code>{fmt(minimum)}đ</code> – <code>{fmt(maximum)}đ</code> <i>(rút số lẻ OK)</i>")

    if history:
        lines.append("")
        for r in history[:3]:
            st_icon = "🟢" if "thành" in r["status"].lower() or "success" in r["status"].lower() else "🟡"
            lines.append(f"{st_icon} <code>{fmt(r['amount'])}đ</code> • {esc(r['status'])}")

    rows: list[list[dict[str, Any]]] = []
    if banks:
        rows.append([
            btn("200K", "wd:amt:200000", style=BLUE),
            btn("500K", "wd:amt:500000", style=BLUE),
            btn("1M", "wd:amt:1000000", style=BLUE),
        ])
        rows.append([btn("✏️ Nhập số tiền (cả số lẻ)", "wd:custom", style=RED)])
    else:
        rows.append([btn("🏦 Thiết lập Bank rút tiền", "bank:setup", style=GREEN)])
    rows.append([
        btn("📲 Cài đặt OTP Tele", "otp:tele_menu", style=BLUE, icon="otp"),
        btn("🔄 Tải lại", "wallet:withdraw", style=BLUE, icon="refresh"),
    ])
    rows.append([btn("🏠 Menu", "menu:home", style=RED, icon="home")])
    return "\n".join(lines), markup(rows)


def render_otp_tele_menu(username: str, sec_info: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    phone = esc(str(sec_info.get("phoneNumber") or "Chưa liên kết"))
    tg_phone = esc(str(sec_info.get("telegramPhone") or "Chưa liên kết"))
    prio = str(sec_info.get("otpPriority") or "MOBILE").upper()
    un = str(username or "").strip()
    bot_url = f"{config.OTP_TELEGRAM_BOT_URL}?start={un}" if un else config.OTP_TELEGRAM_BOT_URL

    text = (
        "<b>📲 LIÊN KẾT &amp; ƯU TIÊN OTP TELEGRAM</b>\n\n"
        f"• <b>SĐT đăng ký:</b> <code>{phone}</code>\n"
        f"• <b>SĐT Telegram:</b> <code>{tg_phone}</code>\n"
        f"• <b>Ưu tiên nhận OTP:</b> <b>{esc(prio)}</b>\n\n"
        "<blockquote>Bước 1: Bấm <b>Mở bot lấy OTP Tele</b> để nhận mã 6 số.\n"
        "Bước 2: Bấm <b>Nhập mã OTP 6 số</b> để xác nhận liên kết.</blockquote>"
    )
    kb = markup([
        [btn("🤖 Mở bot lấy OTP Tele", url=bot_url, style=GREEN)],
        [btn("🔢 Nhập mã OTP 6 số", "otp:tele_verify", style=BLUE)],
        [
            btn(("🟢 " if prio == "TELEGRAM" else "") + "Ưu tiên: TELEGRAM", "otp:prio:TELEGRAM", style=GREEN if prio == "TELEGRAM" else BLUE),
            btn(("🟢 " if prio == "MOBILE" else "") + "Ưu tiên: MOBILE", "otp:prio:MOBILE", style=GREEN if prio == "MOBILE" else BLUE),
        ],
        [btn("◀️ Quay lại Rút tiền", "wallet:withdraw", style=RED, icon="back")],
    ])
    return text, kb


def parse_mg_steps(raw: str) -> list[int]:
    """Parse dãy tiền gấp thếp: 1 = 1.000 VNĐ (vd: '2 4 9 18' hoặc '2-4-9-18')."""
    tokens = [t.strip() for t in re.split(r"[\s,;\-_/]+", str(raw or "").strip()) if t.strip()]
    if len(tokens) < 2:
        raise ValueError("Cần tối thiểu 2 mức cược trong dãy (gợi ý: 2 4 9 18)")
    if len(tokens) > 20:
        raise ValueError("Tối đa 20 tay trong một chuỗi gấp thếp")
    steps: list[int] = []
    for tok in tokens:
        if not re.fullmatch(r"\d+(?:\.\d+)?", tok):
            raise ValueError(f"Giá trị không hợp lệ: {tok!r} (chỉ nhập số, 1 = 1.000đ)")
        val = int(round(float(tok) * 1000))
        if val < 1000:
            raise ValueError("Mỗi tay tối thiểu 1 (tương đương 1.000 VNĐ)")
        steps.append((val // 1000) * 1000)
    return steps


def format_mg_steps_short(steps: list[int]) -> str:
    return "-".join(str(max(1, int(x) // 1000)) for x in (steps or []))


def render_mg_menu(table_key: str, st: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tcfg = config.TABLES[table_key]
    mg_mode = str(st.get("mg_mode") or "off")
    mg_steps = list(st.get("mg_steps") or [])
    mg_step = int(st.get("mg_step") or 0)

    if mg_mode in ("win", "lose") and mg_steps:
        mode_lbl = "📈 Gấp khi thắng" if mg_mode == "win" else "📉 Gấp khi thua"
        idx = max(0, min(mg_step, len(mg_steps) - 1))
        seq_txt = format_mg_steps_short(mg_steps)
        status_block = (
            f"<b>Chế độ hiện tại:</b> {mode_lbl}\n"
            f"<b>Dãy cược:</b> <code>{seq_txt}</code>\n"
            f"<b>Tay kế tiếp:</b> <b>Tay {idx + 1}/{len(mg_steps)}</b> (<code>{fmt(mg_steps[idx])}đ</code>)"
        )
    else:
        status_block = (
            "<b>Chế độ hiện tại:</b> ⚖️ Cược đều (mặc định)\n"
            "<i>Chưa bật gấp thếp — đánh đều theo mức cược gốc.</i>"
        )

    text = (
        f"◈ <b>CÀI ĐẶT GẤP THẾP</b>  ›  <b>{tcfg['short']}</b>\n"
        f"<blockquote>{status_block}</blockquote>\n"
        "<i>Chọn <b>Gấp khi thắng</b> hoặc <b>Gấp khi thua</b> để nhập dãy tiền cược. "
        "Khi bật gấp thếp, nút <b>Cược gốc</b> sẽ tự ẩn đi.</i>"
    )
    rows = [
        [
            btn(("🟢 " if mg_mode == "win" else "📈 ") + "Gấp khi thắng", f"mg:pick:{table_key}:win", style=GREEN if mg_mode == "win" else BLUE),
            btn(("🟢 " if mg_mode == "lose" else "📉 ") + "Gấp khi thua", f"mg:pick:{table_key}:lose", style=GREEN if mg_mode == "lose" else BLUE),
        ],
        [
            btn(("🟢 " if mg_mode == "off" else "⚖️ ") + "Cược đều (Tắt)", f"mg:off:{table_key}", style=GREEN if mg_mode == "off" else RED),
        ],
        [
            btn("◀️ Quay lại", f"cfg:menu:{table_key}", style=RED, icon="back"),
        ],
    ]
    return text, markup(rows)


def render_mg_prompt(table_key: str, mode: str) -> tuple[str, dict[str, Any]]:
    is_win = (mode == "win")
    title = "NHỒI LÃI KHI THẮNG" if is_win else "GỠ VỐN KHI THUA"
    rule = (
        "Ăn thì tăng sang bậc kế tiếp, gãy thì lùi về bậc đầu."
        if is_win
        else "Thua thì nâng sang bậc kế tiếp, ăn thì hạ về bậc đầu."
    )
    example = "2 4 9 18 36" if is_win else "1 3 7 15 31"
    example_dash = example.replace(" ", "-")
    text = (
        f"◈ <b>CÀI BẬC TIỀN · {title}</b>\n"
        "<blockquote>"
        "<b>Tỷ lệ quy đổi:</b> mỗi <code>1</code> điểm ứng với <code>1.000đ</code>\n"
        f"<b>Gửi dãy số cách nhau:</b> <code>{example}</code>\n"
        f"<b>Hoặc nối bằng dấu gạch:</b> <code>{example_dash}</code>"
        "</blockquote>\n"
        f"<i>Nguyên tắc: {rule}</i>"
    )
    kb = markup([[btn("◀️ Trở về", f"mg:menu:{table_key}", style=RED, icon="back")]])
    return text, kb


def render_settings(table_key: str, st: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if table_key not in ("md5", "tx"):
        table_key = "tx"
    tcfg = config.TABLES[table_key]
    base_bet = int(st.get("base_bet") or config.DEFAULT_BASE_BET)
    mg_mode = str(st.get("mg_mode") or "off")
    mg_steps = list(st.get("mg_steps") or [])
    mg_active = mg_mode in ("win", "lose") and bool(mg_steps)
    mg_step = max(0, min(int(st.get("mg_step") or 0), len(mg_steps) - 1)) if mg_steps else 0

    sl_txt = f"<code>{fmt(st['stop_loss'])} VNĐ</code>" if st["stop_loss"] else "<i>Tắt</i>"
    tp_txt = f"<code>{fmt(st['stop_win'])} VNĐ</code>" if st["stop_win"] else "<i>Tắt</i>"

    if mg_active:
        mode_lbl = "Gấp khi thắng" if mg_mode == "win" else "Gấp khi thua"
        info_lines = [
            f"<b>Kiểu đánh:</b> {mode_lbl}",
            f"<b>Dãy cược:</b> <code>{format_mg_steps_short(mg_steps)}</code>",
            f"<b>Tay hiện tại:</b> <b>Tay {mg_step + 1}/{len(mg_steps)}</b> · <code>{fmt(mg_steps[mg_step])}đ</code>",
            f"<b>Chốt lãi:</b> {tp_txt}  |  <b>Dừng lỗ:</b> {sl_txt}",
        ]
        bet_row = [
            btn(f"📊 Gấp: {mode_lbl}", f"mg:menu:{table_key}", style=GREEN),
            btn("🛑 W / L", f"cfg:risk:{table_key}", style=RED, icon="risk"),
        ]
    else:
        info_lines = [
            f"<b>Kiểu đánh:</b> Cược đều (mặc định)",
            f"<b>Mức cược gốc:</b> <code>{fmt(base_bet)} VNĐ</code>",
            f"<b>Chốt lãi:</b> {tp_txt}  |  <b>Dừng lỗ:</b> {sl_txt}",
        ]
        bet_row = [
            btn(f"💵 Cược: {fmt_short(base_bet)}", f"cfg:betmenu:{table_key}", style=BLUE, icon="bet"),
            btn("📊 Gấp thếp", f"mg:menu:{table_key}", style=BLUE),
        ]

    text = f"◈ <b>CÀI ĐẶT</b>  ›  <b>{tcfg['label']}</b>\n<blockquote>" + "\n".join(info_lines) + "</blockquote>"
    rows: list[list[dict[str, Any]]] = [
        [
            btn(("🟢 " if st.get("auto") else "🔒 ") + "MD5", "cfg:menu:md5", style=GREEN if st.get("auto") else BLUE, icon="md5")
            if table_key == "md5"
            else btn(("🟢 " if st.get("auto") else "🏺 ") + "HŨ", "cfg:menu:tx", style=GREEN if st.get("auto") else BLUE, icon="tx"),
        ],
        [
            btn("⏹ TẮT AUTO CƯỢC", f"auto:toggle:{table_key}", style=RED, icon="auto_off") if st.get("auto") else btn("▶️ BẬT AUTO CƯỢC", f"auto:toggle:{table_key}", style=GREEN, icon="auto_on"),
        ],
        bet_row,
    ]
    if not mg_active:
        rows.append([btn("🛑 W / L", f"cfg:risk:{table_key}", style=RED, icon="risk")])
    rows.append([btn("🏠 MENU", "menu:home", style=RED, icon="home")])
    return text, markup(rows)

def render_bet_presets(table_key: str, current_bet: int) -> tuple[str, dict[str, Any]]:
    text = (
        f"<b>💵 CHỌN CƯỢC GỐC • {config.TABLES[table_key]['short']}</b>\n"
        f"Hiện tại: <b><code>{fmt(current_bet)}đ</code></b>"
    )
    kb = markup([
        [
            btn("1K", f"cfg:setbet:{table_key}:1000", style=GREEN),
            btn("5K", f"cfg:setbet:{table_key}:5000", style=GREEN),
            btn("10K", f"cfg:setbet:{table_key}:10000", style=GREEN),
        ],
        [
            btn("20K", f"cfg:setbet:{table_key}:20000", style=BLUE),
            btn("50K", f"cfg:setbet:{table_key}:50000", style=BLUE),
            btn("100K", f"cfg:setbet:{table_key}:100000", style=BLUE),
        ],
        [
            btn("500K", f"cfg:setbet:{table_key}:500000", style=RED),
            btn("✏️ Nhập số khác", f"cfg:custombet:{table_key}", style=BLUE),
        ],
        [btn("◀️ Quay lại", f"cfg:menu:{table_key}", style=RED, icon="back")],
    ])
    return text, kb


def render_stats(
    stats: dict[str, int],
    recent_bets: list[dict[str, Any]],
    scope: str = "all",
) -> tuple[str, dict[str, Any]]:
    scope_lbl = "TẤT CẢ BÀN" if scope == "all" else config.TABLES[scope]["label"]
    placed = int(stats.get("placed_total") or 0)
    wins = int(stats.get("wins") or 0)
    losses = int(stats.get("losses") or 0)
    wr = (wins * 100.0 / (wins + losses)) if (wins + losses) > 0 else 0.0
    total_bet = int(stats.get("total_bet") or 0)
    net_pnl = int(stats.get("net_pnl") or 0)
    md5_bad = int(stats.get("md5_mismatch") or 0)

    lines = [
        f"◈ <b>THỐNG KÊ</b>  ·  <b>{scope_lbl}</b>\n",
        f"• <b>Tổng phiên đã cược:</b> <b>{placed}</b>",
        f"• <b>Thắng / Thua:</b> ✅ <b>{wins}W</b>  /  ❌ <b>{losses}L</b>  (<code>{wr:.1f}%</code>)",
        f"• <b>Tổng tiền cược:</b> <code>{fmt(total_bet)}đ</code>",
        f"• <b>Lãi / Lỗ ròng:</b> <b>{signed(net_pnl)}</b>",
    ]
    if scope in ("all", "md5") and md5_bad > 0:
        lines.append(f"• <b>Cảnh báo lệch MD5:</b> 🟡 <b>{md5_bad} phiên</b>")

    placed_rows = [b for b in recent_bets if b.get("placed")][:8]
    lines.append("")
    lines.append("<b>Phiên gần nhất đã đặt:</b>")
    if not placed_rows:
        lines.append("<i>Chưa có dữ liệu phiên cược nào.</i>")
    else:
        for b in placed_rows:
            tk = b.get("table_key") or "?"
            t_short = config.TABLES.get(tk, {}).get("short", str(tk).upper())
            sid = esc(b.get("sid") or "?")
            ok = b.get("pred_ok")
            icon = "✅" if ok is True else ("❌" if ok is False else "⚪")
            d_txt = signed(b.get("delta")) if b.get("delta") is not None else "—"
            warn = " 🟡" if b.get("md5_match") is False else ""
            lines.append(f"{icon} <b>{t_short}</b> <code>#{sid}</code> • {fmt_short(b.get('bet_amount') or 0)} • {d_txt}{warn}")

    kb = markup([
        [
            btn("📈 Tất cả", "stats:view:all", style=GREEN if scope == "all" else BLUE, icon="stats"),
            btn("🔒 MD5", "stats:view:md5", style=GREEN if scope == "md5" else BLUE, icon="md5"),
            btn("🏺 HŨ", "stats:view:tx", style=GREEN if scope == "tx" else BLUE, icon="tx"),
        ],
        [
            btn("🔄 Làm mới", f"stats:view:{scope}", style=GREEN, icon="refresh"),
            btn("🏠 Menu", "menu:home", style=RED, icon="home"),
        ],
    ])
    return "\n".join(lines), kb


def render_help() -> tuple[str, dict[str, Any]]:
    text = (
        f"◈ <b>HƯỚNG DẪN · {config.BOT_BRAND}</b>\n"
        "<blockquote>"
        "<b>/start</b> — Mở bảng điều khiển\n"
        f"<b>/login</b> — Đăng nhập tài khoản {config.BOT_BRAND}\n"
        "<b>/md5</b> · <b>/tx</b> — Vào cài đặt bàn MD5 / Hũ\n"
        "<b>/nap</b> · <b>/rut</b> — Nạp QR / Rút ngân hàng\n"
        "<b>/stats</b> — Xem thống kê thắng thua\n"
        "<b>/stop</b> — Dừng Auto (thêm <code>md5</code> hoặc <code>tx</code>)"
        "</blockquote>\n"
        "<blockquote>"
        "<b>Gấp thếp:</b> Vào từng bàn → <b>Gấp thếp</b> → chọn <i>Nhồi lãi khi thắng</i> hoặc <i>Gỡ vốn khi thua</i>. "
        "Khi bật, nút <b>Cược gốc</b> sẽ tự ẩn.\n"
        "<b>Chốt lãi / Cắt lỗ:</b> Cài tại mục <b>W / L</b> trong từng bàn."
        "</blockquote>\n"
        f"<i>Hỗ trợ:</i> <b>{esc(config.get_admin_username())}</b>"
    )
    kb = markup([[btn("🏠 MENU", "menu:home", style=RED, icon="home")]])
    return text, kb


def render_admin_panel(stats: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    up = int(stats.get("uptime_sec") or 0)
    h, rem = divmod(up, 3600)
    m, s = divmod(rem, 60)
    uptime_str = f"{h}h {m}m {s}s" if h else f"{m}m {s}s"

    lc = stats.get("lc79") or {}
    total_w = int(lc.get("wins") or 0)
    total_l = int(lc.get("losses") or 0)
    tot_rounds = total_w + total_l
    tot_wr_val = (total_w / tot_rounds) if tot_rounds else 0.0
    tot_wr = f"{(tot_wr_val * 100):.1f}%" if tot_rounds else "—"
    filled = int(round(tot_wr_val * 5)) if tot_rounds else 0
    wr_bar = ("▰" * filled) + ("▱" * (5 - filled))
    lc_name = f"@{esc(lc['username'])}" if lc.get("username") else "<i>chưa rõ</i>"

    text = (
        "👑 <b>BẢNG ĐIỀU KHIỂN ADMIN</b>\n"
        f"⏱ Uptime: <code>{uptime_str}</code>  ·  "
        f"{'🔴 <b>ĐANG BẢO TRÌ</b>' if stats.get('maintenance') else '🟢 <b>Đang hoạt động</b>'}\n\n"
        f"<b>◈ {config.BOT_BRAND} BOT</b>  (🟢 Online)\n"
        f"• Bot: {lc_name}\n"
        f"• API ngoài: {'🟢 <code>' + esc(str(stats.get('api_label') or 'Đã gắn')[:42]) + '</code>' if stats.get('api_label') else '🔴 Chưa cài (user bị khoá)'}\n"
        f"• Đảo cầu: {'🔁 <b>BẬT</b>' if stats.get('invert_mode') else '➡️ <b>TẮT</b>'}\n"
        f"• User: <b>{int(lc.get('known_users') or 0)}</b> tổng  |  <b>{int(lc.get('logged_in') or 0)}</b> đã login  |  <b>{int(lc.get('auto_active') or 0)}</b> đang auto\n"
        f"• W/L: <b>{total_w}W-{total_l}L</b> ({tot_wr})  |  PnL: <b>{signed(lc.get('pnl') or 0)}</b>\n"
        f"• Tổng số dư: <code>{fmt(lc.get('balance') or 0)}đ</code>\n\n"
        f"📊 <b>TỔNG HỆ THỐNG</b>  <code>{wr_bar}</code>\n• <b>{total_w}W-{total_l}L</b> ({tot_wr})  ·  PnL: <b>{signed(int(lc.get('pnl') or 0))}</b>  ·  Số dư: <code>{fmt(int(lc.get('balance') or 0))}đ</code>"
    )
    kb = markup([
        [
            btn("🔄 Làm mới", "admin:panel", style=BLUE, icon="refresh"),
            btn("👥 DS User", "admin:users", style=GREEN),
        ],
        [btn("⏹ Tắt tự động tất cả", "admin:stop_all", style=RED, icon="auto_off")],
        [
            btn("📢 Thông báo", "admin:broadcast", style=GREEN),
            btn("👥 Nhóm bắt buộc", "admin:groups", style=BLUE),
        ],
        [
            btn("🔗 Cài API", "admin:set_api", style=BLUE),
            btn("🔁 Đảo cầu: BẬT", "admin:invert", style=GREEN)
            if stats.get("invert_mode")
            else btn("🔄 Đảo cầu: TẮT", "admin:invert", style=RED),
        ],
        [
            btn("✅ Tắt Bảo Trì Bot", "admin:maint", style=GREEN)
            if stats.get("maintenance")
            else btn("🛠️ Bảo Trì Bot", "admin:maint", style=RED)
        ],
        [
            btn("🏠 Menu", "menu:home", style=RED, icon="home"),
        ],
    ])
    return text, kb


def render_admin_groups(groups: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    if not groups:
        body = "<i>Chưa cài nhóm bắt buộc nào.</i>"
    else:
        lines = []
        for idx, g in enumerate(groups, 1):
            st_lbl = f"✅ ID: <code>{g['chat_id']}</code>" if g.get("chat_id") else "⏳ Chưa gắn ID (add bot vào nhóm)"
            t_lbl = f" — {esc(g['title'])}" if g.get("title") else ""
            lines.append(f"<b>Nhóm {idx}</b>{t_lbl}\n<code>{esc(g['url'])}</code> · {st_lbl}")
        body = "\n\n".join(lines)
    text = (
        "◈ <b>QUẢN LÝ NHÓM BẮT BUỘC</b>\n"
        f"<blockquote>{body}</blockquote>\n"
        "<i>Chỉ cần thêm bot vào nhóm — bot sẽ im lặng không phản hồi lệnh trong nhóm, "
        "chỉ quét thành viên và tự nhắc user rời nhóm.</i>"
    )
    rows: list[list[dict[str, Any]]] = [[btn("➕ Thêm nhóm", "admin:group_add", style=GREEN)]]
    if groups:
        del_row: list[dict[str, Any]] = []
        for idx in range(1, len(groups) + 1):
            del_row.append(btn(f"🗑 Xoá #{idx}", f"admin:group_del:{idx}", style=RED))
            if len(del_row) == 3:
                rows.append(del_row)
                del_row = []
        if del_row:
            rows.append(del_row)
    rows.append([btn("◀️ Bảng Admin", "admin:panel", style=RED, icon="back")])
    return text, markup(rows)


def render_force_join_card(groups: list[dict[str, Any]], reason: str = "missing") -> tuple[str, dict[str, Any]]:
    if reason == "left":
        title = "◈ <b>BẠN ĐÃ RỜI NHÓM BẮT BUỘC</b>"
        desc = "Bạn vừa rời nhóm của hệ thống. Vui lòng tham gia lại đầy đủ các nhóm bên dưới rồi bấm <b>Check</b> để tiếp tục sử dụng bot."
    else:
        title = "◈ <b>THAM GIA NHÓM ĐỂ SỬ DỤNG BOT</b>"
        desc = "Vui lòng tham gia đầy đủ các nhóm bên dưới rồi bấm <b>Check</b> để mở menu chính."
    text = f"{title}\n<blockquote>{desc}</blockquote>"
    rows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for g in groups:
        idx = int(g.get("index") or (len(rows) * 2 + len(cur) + 1))
        url = str(g.get("url") or "").strip()
        if not url:
            continue
        cur.append(btn(f"Nhóm {idx}", url=url, style=BLUE))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([btn("✅ Check", "join:check", style=GREEN)])
    return text, markup(rows)


def render_admin_users(rows: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    total_n = len(rows)
    login_n = sum(1 for r in rows if r.get("logged_in"))
    auto_n = sum(1 for r in rows if r.get("auto"))
    sum_bal = sum(int(r.get("balance") or 0) for r in rows)
    sum_pnl = sum(int(r.get("pnl") or 0) for r in rows)

    summary = (
        f"◈ <b>DANH SÁCH USER ({config.BOT_BRAND})</b>\n"
        "<blockquote>"
        f"<b>Tổng:</b> {total_n}  ·  <b>Đã login:</b> {login_n}  ·  <b>Đang Auto:</b> {auto_n}\n"
        f"<b>Tổng số dư:</b> <code>{fmt(sum_bal)}đ</code>  ·  <b>PnL:</b> <code>{signed(sum_pnl)}</code>"
        "</blockquote>"
    )

    if not rows:
        body = "<i>Chưa có người dùng nào đang hoạt động.</i>"
    else:
        blocks = []
        for idx, r in enumerate(rows[:20], 1):
            tag = "🟢" if r.get("auto") else ("🟡" if r.get("logged_in") else "⚪")
            uname = f"@{esc(r['tg_username'])}" if r.get("tg_username") else esc(r.get("tg_name") or "User")
            gn = str(r.get("game_nick") or "").strip()
            gn_txt = f"<code>{esc(gn)}</code>" if gn else "<i>chưa login</i>"
            bal = fmt(int(r.get("balance") or 0))
            w_cnt = int(r.get("wins") or 0)
            l_cnt = int(r.get("losses") or 0)
            pnl_txt = signed(int(r.get("pnl") or 0))
            b_md5 = fmt_short(int(r.get("bet_md5") or 0))
            b_tx = fmt_short(int(r.get("bet_tx") or 0))
            m_tag = " 🟢" if r.get("auto_md5") else ""
            t_tag = " 🟢" if r.get("auto_tx") else ""
            blocks.append(
                "<blockquote>"
                f"<b>{idx}.</b> {tag} {uname}  <code>{r['tg_id']}</code>\n"
                f"<i>TK game:</i> {gn_txt}  ·  <i>Ví:</i> <b><code>{bal}đ</code></b>\n"
                f"<i>W/L:</i> <b>{w_cnt}W-{l_cnt}L</b> (<code>{pnl_txt}</code>)\n"
                f"<i>Cược:</i> MD5 <b>{b_md5}</b>{m_tag}  |  HŨ <b>{b_tx}</b>{t_tag}"
                "</blockquote>"
            )
        body = "\n".join(blocks)
        if len(rows) > 20:
            body += f"\n<i>...và {len(rows) - 20} user khác</i>"
    text = f"{summary}\n{body}"
    kb = markup([
        [btn("🔄 Làm mới", "admin:users", style=BLUE, icon="refresh"), btn("◀️ Bảng Admin", "admin:panel", style=GREEN, icon="back")],
    ])
    return text, kb

def build_maintenance_banner_png() -> bytes:
    """Render a crisp 1200x630 PNG banner with exact Vietnamese text 'BẢO TRÌ BOT'."""
    import io
    import os
    from PIL import Image, ImageDraw, ImageFont

    w, h = 1200, 630
    img = Image.new("RGB", (w, h), (13, 17, 23))
    draw = ImageDraw.Draw(img)

    for y in range(h):
        t = y / float(h)
        draw.line([(0, y), (w, y)], fill=(int(13 + 18 * t), int(17 + 8 * t), int(28 + 14 * (1 - t))))

    draw.rounded_rectangle([42, 42, w - 42, h - 42], radius=28, fill=(22, 27, 36), outline=(239, 68, 68), width=4)
    draw.rounded_rectangle([42, 42, w - 42, 62], radius=10, fill=(239, 68, 68))

    def _load_font(cands: list[str], size: int):
        for fp in cands:
            if os.path.exists(fp):
                try:
                    return ImageFont.truetype(fp, size)
                except Exception:
                    pass
        return ImageFont.load_default()

    font_bold = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    ]
    font_reg = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    ]
    f_badge = _load_font(font_bold, 28)
    f_title = _load_font(font_bold, 86)
    f_sub = _load_font(font_reg, 34)
    f_foot = _load_font(font_bold, 26)

    pill_text = "THÔNG BÁO HỆ THỐNG"
    pb = draw.textbbox((0, 0), pill_text, font=f_badge)
    pw, ph = pb[2] - pb[0], pb[3] - pb[1]
    py1 = 128
    draw.rounded_rectangle(
        [(w - pw) // 2 - 32, py1, (w + pw) // 2 + 32, py1 + ph + 28],
        radius=24, fill=(69, 26, 26), outline=(248, 113, 113), width=2,
    )
    draw.text(((w - pw) // 2, py1 + 12), pill_text, font=f_badge, fill=(254, 202, 202))

    title = "BẢO TRÌ BOT"
    tb = draw.textbbox((0, 0), title, font=f_title)
    draw.text(((w - (tb[2] - tb[0])) // 2, 232), title, font=f_title, fill=(255, 255, 255))

    draw.rounded_rectangle([w // 2 - 140, 358, w // 2 + 140, 366], radius=4, fill=(245, 158, 11))

    sub1 = "Hệ thống đang tạm dừng để bảo trì và nâng cấp thuật toán."
    sb1 = draw.textbbox((0, 0), sub1, font=f_sub)
    draw.text(((w - (sb1[2] - sb1[0])) // 2, 398), sub1, font=f_sub, fill=(203, 213, 225))

    sub2 = "Mọi chức năng tạm khóa • Vui lòng quay lại sau!"
    sb2 = draw.textbbox((0, 0), sub2, font=f_sub)
    draw.text(((w - (sb2[2] - sb2[0])) // 2, 448), sub2, font=f_sub, fill=(253, 224, 71))

    foot = f"{config.BOT_BRAND} · AUTO 2 BÀN"
    fb = draw.textbbox((0, 0), foot, font=f_foot)
    draw.text(((w - (fb[2] - fb[0])) // 2, 526), foot, font=f_foot, fill=(148, 163, 184))

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ==================== [ENGINE] ====================

import time

import hashlib
import random
from collections import deque
from typing import Any

import config

TAI, XIU = config.TAI, config.XIU


def sid_sort_key(value: Any) -> tuple[int, Any]:
    text = str(value)
    try:
        return (0, int(text))
    except (TypeError, ValueError):
        return (1, text)


def verify_md5_pair(md5_before: str, md5_raw: str) -> tuple[str, bool | None]:
    before = str(md5_before or "").strip().lower()
    raw = str(md5_raw or "").strip()
    if not raw:
        return "", None
    recomputed = hashlib.md5(raw.encode("utf-8")).hexdigest().lower()
    if not before:
        return recomputed, None
    return recomputed, (recomputed == before)


def parse_md5_raw_session(md5_raw: str) -> str:
    raw = str(md5_raw or "").strip()
    return raw.split(":", 1)[0].strip() if ":" in raw else ""


def signal_strength(p_side: float) -> tuple[str, str]:
    p = float(p_side or 0.5)
    if p >= 0.62:
        return "Mạnh", "▰▰▰▰▰"
    if p >= 0.57:
        return "Khá", "▰▰▰▰▱"
    if p >= 0.53:
        return "Vừa", "▰▰▰▱▱"
    return "Nhẹ", "▰▰▱▱▱"


def _round_k(amount: float) -> int:
    return max(1000, int(round(amount / 1000.0)) * 1000)


def resolve_ai_bounds(
    balance: int,
    base_bet: int,
    ai_min_bet: int = 0,
    ai_max_bet: int = 0,
) -> tuple[int, int]:
    floor_min = 1000
    base = max(floor_min, int(base_bet or 5000))
    if ai_min_bet > 0:
        low = max(floor_min, int(ai_min_bet))
    else:
        low = max(1000, _round_k(base * 0.40))

    max_avail = max(1000, (balance // 1000) * 1000) if balance > 0 else 0
    if ai_max_bet > 0:
        high = max(low, int(ai_max_bet))
    else:
        auto_hi = _round_k(max(base * 4.0, low * 3.5))
        if balance <= 0:
            bal_cap = auto_hi
        elif balance <= 100_000:
            bal_cap = _round_k(balance * 0.14)
        elif balance <= 500_000:
            bal_cap = _round_k(balance * 0.10)
        else:
            bal_cap = _round_k(balance * 0.07)
        high = max(low, min(auto_hi, max(base, bal_cap)))
        if max_avail >= low + 2000:
            high = max(high, min(max_avail, low + 2000))

    if max_avail > 0:
        low = min(low, max_avail)
        high = min(high, max(low, max_avail))
    return low, high


def calc_ai_bet(
    *,
    balance: int,
    base_bet: int,
    p_side: float,
    win_streak: int = 0,
    lose_streak: int = 0,
    play_mode: str = "ai",
    ai_min_bet: int = 0,
    ai_max_bet: int = 0,
    round_idx: int = 0,
    last_bet: int = 0,
    recent_bets: list[int] | tuple[int, ...] | None = None,
    pnl: int = 0,
    stop_win: int = 0,
    stop_loss: int = 0,
    rng: random.Random | None = None,
) -> int:
    """5-tier Multi-Level AI Capital Allocation + Soft Recovery."""
    floor_min = 1000
    base = max(floor_min, int(base_bet or 1000))
    mode = config.normalize_play_mode(play_mode)
    if mode == "flat":
        return base
    if mode == "turbo":
        mult = 1.6
        if win_streak >= 2:
            mult = 2.4
        elif lose_streak >= 1:
            mult = 2.0 if lose_streak == 1 else 2.6
        elif float(p_side or 0.5) >= 0.58:
            mult = 2.0
        turbo_amt = _round_k(base * mult)
        if balance > 0:
            max_avail = (balance // 1000) * 1000
            cap = max(base, _round_k(balance * 0.30))
            turbo_amt = min(turbo_amt, cap, max_avail if max_avail >= floor_min else turbo_amt)
        return max(floor_min, turbo_amt)

    p = max(0.50, min(0.78, float(p_side or 0.52)))

    # 1) Big-small (mostly BIG) confidence tiers
    if p >= 0.66:
        tier_mult = 2.8   # Cấp 5: Siêu cầu
    elif p >= 0.61:
        tier_mult = 2.2   # Cấp 4: Cầu mạnh
    elif p >= 0.56:
        tier_mult = 1.6   # Cấp 3: Tín hiệu đẹp (chủ yếu to)
    elif p >= 0.53:
        tier_mult = 1.25  # Cấp 2: Khá chắc
    else:
        tier_mult = 0.90  # Cấp 1: Hơi nhỏ

    # 2) Streak scaling:
    #    - Thua tay 1: giữ to (1.40x)
    #    - Thua tay 2: giữ chắc (1.15x)
    #    - Thua quá tay 2 (>= 3): hạ NHỎ bảo toàn vốn (0.55x)
    #    - Thắng tay 1: lên nhẹ (1.25x)
    #    - Thắng tay 2: lên TO (1.85x)
    #    - Thắng >= 3: lên RẤT TO (2.15x)
    if lose_streak == 1:
        rec_mult = 1.40
    elif lose_streak == 2:
        rec_mult = 1.15
    elif lose_streak >= 3:
        rec_mult = 0.55
    elif win_streak == 1:
        rec_mult = 1.25
    elif win_streak == 2:
        rec_mult = 1.85
    elif win_streak >= 3:
        rec_mult = 2.15
    else:
        rec_mult = 1.0

    # 3) Stop-loss safety pacing
    pnl_mult = 1.0
    if stop_loss > 0 and pnl < 0:
        loss_r = abs(pnl) / float(stop_loss)
        if loss_r >= 0.78:
            pnl_mult = 0.60

    # 4) Subtle jitter so bets vary naturally
    r = rng or random
    jitter_mult = r.uniform(0.95, 1.05)

    AI_LADDER = (2000, 3000, 4000, 8000, 12000, 15000, 18000)
    if lose_streak >= 3:
        # Thua quá 2 tay -> hạ cứng về 2k / 3k / 4k để bảo toàn vốn
        amt = 4000 if p >= 0.62 else (3000 if p >= 0.56 else 2000)
        amt = max(floor_min, amt)
    else:
        raw_amt = base * tier_mult * rec_mult * pnl_mult * jitter_mult
        amt = min(AI_LADDER, key=lambda step: abs(step - raw_amt))
        amt = max(floor_min, amt)

    # 5) Exact Take-Profit Snapping: if close to stop_win, size so winning (x1.98 -> net +0.98x) hits TP exactly & stops!
    if stop_win > 0 and pnl < stop_win:
        remaining = stop_win - pnl
        exact_tp_bet = max(floor_min, _round_k(remaining / 0.98))
        if remaining <= max(base * 2.5, amt * 1.15):
            amt = exact_tp_bet

    # 6) Respect explicit min/max bounds & safe balance cap (22% balance max)
    if ai_min_bet > 0:
        amt = max(int(ai_min_bet), amt)
    eff_max = int(ai_max_bet) if ai_max_bet > 0 else 18000
    amt = min(eff_max, amt)
    if balance > 0:
        max_avail = (balance // 1000) * 1000
        safe_cap = max(base, _round_k(balance * 0.22))
        amt = min(amt, safe_cap)
        if max_avail >= floor_min:
            amt = min(amt, max_avail)

    return max(floor_min, _round_k(amt))




from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import re
import threading

import requests
from requests.adapters import HTTPAdapter

_http = requests.Session()
_http.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=16))
_http.mount("http://", HTTPAdapter(pool_connections=16, pool_maxsize=16))
_pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="ai-vote")

ai_log = logging.getLogger("lc79.ai_advisor")

_state_lock = threading.Lock()
_model_history: dict[str, deque[bool]] = {}
_pending_votes: dict[tuple[str, str], dict[str, str]] = {}


def ai_is_enabled() -> bool:
    return False


def get_models() -> list[str]:
    return []


def _model_weight(model: str) -> float:
    with _state_lock:
        hist = list(_model_history.get(model) or ())
    if not hist:
        return 1.0
    acc = (sum(1 for ok in hist if ok) + 2.5) / (len(hist) + 5.0)
    return round(0.4 + (acc ** 2) * 2.4, 3)


def ai_record_outcome(table_key: str, sid: Any, actual_side: str) -> None:
    if not actual_side:
        return
    key = (str(table_key), str(sid))
    with _state_lock:
        votes = _pending_votes.pop(key, None)
        if not votes:
            return
        for model, pred_side in votes.items():
            dq = _model_history.setdefault(model, deque(maxlen=40))
            dq.append(str(pred_side) == str(actual_side))


def _extract_json(text: str) -> dict[str, Any] | None:
    s = str(text or "").strip()
    if not s:
        return None
    m = re.search(r"\{[^{}]*\}", s, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _query_one_model(
    model: str,
    system_prompt: str,
    user_prompt: str,
    valid_sides: tuple[str, ...],
    low: int,
    high: int,
    fallback_amount: int,
) -> dict[str, Any] | None:
    return None  # External AI API disabled
    headers = {
        # External AI API disabled
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "temperature": 0.25,
        "max_tokens": 70,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        resp = _http.post(url, headers=headers, json=payload, timeout=config.AI_ADVISOR_TIMEOUT)
        if resp.status_code != 200:
            return None
        body = resp.json()
        choices = body.get("choices") or []
        content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
        parsed = _extract_json(content)
        if not parsed:
            return None
        side = str(parsed.get("side") or "").strip().lower()
        if side not in valid_sides:
            return None
        try:
            amt = int(round(float(parsed.get("amount")) / 1000.0)) * 1000
        except Exception:
            amt = int(fallback_amount)
        amt = max(int(low), min(int(high), max(1000, amt)))
        return {"model": model, "side": side, "amount": amt, "weight": _model_weight(model)}
    except Exception:
        return None


def aggregate_votes(
    votes: list[dict[str, Any]],
    low: int,
    high: int,
    fallback_side: str,
    fallback_amount: int,
) -> dict[str, Any] | None:
    if not votes:
        return None
    weight_by_side: dict[str, float] = {}
    count_by_side: dict[str, int] = {}
    for v in votes:
        s = str(v["side"])
        w = float(v.get("weight") or 1.0)
        weight_by_side[s] = weight_by_side.get(s, 0.0) + w
        count_by_side[s] = count_by_side.get(s, 0) + 1

    best_side = max(
        weight_by_side.keys(),
        key=lambda s: (weight_by_side[s], count_by_side[s], 1 if s == fallback_side else 0),
    )
    winners = [v for v in votes if v["side"] == best_side]
    w_sum = sum(float(v.get("weight") or 1.0) for v in winners)
    if w_sum > 0:
        avg_amt = sum(int(v["amount"]) * float(v.get("weight") or 1.0) for v in winners) / w_sum
        amt = int(round(avg_amt / 1000.0)) * 1000
    else:
        amt = int(fallback_amount)
    amt = max(int(low), min(int(high), max(1000, amt)))
    return {
        "side": best_side,
        "amount": amt,
        "votes_for": count_by_side.get(best_side, 0),
        "votes_total": len(votes),
        "reason": f"{count_by_side.get(best_side, 0)}/{len(votes)} model chọn",
        "by_model": {str(v["model"]): str(v["side"]) for v in votes},
    }


def ai_advise_bet(
    *,
    table_key: str,
    sid: Any = None,
    recent_road: list[str],
    quant_side: str,
    quant_p: float,
    balance: int,
    low: int,
    high: int,
    fallback_amount: int,
    win_streak: int = 0,
    lose_streak: int = 0,
    pnl: int = 0,
    stop_win: int = 0,
    stop_loss: int = 0,
    prev_bet: int = 0,
) -> dict[str, Any] | None:
    if not is_enabled():
        return None

    models = get_models()
    valid_sides = (config.TAI, config.XIU)
    short_road = "".join(
        "T" if x == config.TAI else "X"
        for x in (recent_road or [])[-20:]
    )

    system_prompt = (
        "Bạn là bộ quản lý vốn an toàn cho game xác suất ngắn hạn. "
        "Chỉ trả về đúng 1 JSON nhỏ gọn dạng "
        '{"side":"...","amount":5000}. Không giải thích thêm. '
        "Ưu tiên đi vốn nhẹ, khóa lãi khi thắng >=3 hoặc sát TP, "
        "giảm mạnh khi thua >=2 hoặc sát SL, không lặp đúng mức tiền phiên trước."
    )
    user_prompt = (
        f"table={table_key} valid={list(valid_sides)} road20={short_road} "
        f"quant={quant_side} p={quant_p:.2f} bal={balance} range=[{low},{high}] "
        f"fallback={fallback_amount} prev={prev_bet} "
        f"ws={win_streak} ls={lose_streak} pnl={pnl} tp={stop_win} sl={stop_loss}"
    )

    votes: list[dict[str, Any]] = []
    futs = [
        _pool.submit(_query_one_model, m, system_prompt, user_prompt, valid_sides, low, high, fallback_amount)
        for m in models
    ]
    try:
        for fut in as_completed(futs, timeout=config.AI_ADVISOR_TIMEOUT + 0.35):
            try:
                res = fut.result()
                if res:
                    votes.append(res)
                    if len(votes) >= min(5, len(models)):
                        break
            except Exception:
                continue
    except Exception:
        pass
    for fut in futs:
        if not fut.done():
            fut.cancel()

    agg = aggregate_votes(votes, low, high, quant_side, fallback_amount)
    if agg and sid is not None:
        with _state_lock:
            _pending_votes[(str(table_key), str(sid))] = agg["by_model"]
            if len(_pending_votes) > 200:
                oldest = next(iter(_pending_votes))
                _pending_votes.pop(oldest, None)
    return agg


# ADMIN WEB CLONER (HTML + CSS + IMAGES + JS + AI DESIGN REPORT -> ZIP)
# ==============================================================================
def _is_safe_public_url(url: str) -> tuple[bool, str]:
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "Chỉ hỗ trợ link bắt đầu bằng http:// hoặc https://"
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        return False, "Không hỗ trợ địa chỉ nội bộ."
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip_s = info[4][0]
            ip_obj = ipaddress.ip_address(ip_s)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                return False, "Không hỗ trợ địa chỉ IP nội bộ."
    except Exception:
        return False, "Không phân giải được tên miền."
    return True, ""


def _guess_ext_from_url_and_ct(url: str, content_type: str, default: str = ".bin") -> str:
    import mimetypes
    from urllib.parse import urlparse

    path = urlparse(url).path
    if "." in path.rsplit("/", 1)[-1]:
        ext = "." + path.rsplit(".", 1)[-1].lower()
        if 2 <= len(ext) <= 6 and ext[1:].isalnum():
            return ext
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct:
        guessed = mimetypes.guess_extension(ct)
        if guessed:
            return guessed
    return default


# ==================== [LC79_CLIENT] ====================

import base64
import hashlib
import io
import json
import logging
import re
import threading
import time
import unicodedata
from datetime import datetime
from typing import Any

import requests
from PIL import Image, ImageDraw, ImageFont

try:
    import qrcode
except ImportError:
    qrcode = None

import config

log = logging.getLogger("lc79.client")


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def norm_text(s: str) -> str:
    s = s.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return s.lower().strip()


def normalize_table(value: str | None) -> str | None:
    v = norm_text(str(value or "")).replace("_", "").replace(" ", "")
    if v in ("md5", "txmd5", "taixiumd5"):
        return "md5"
    if v in ("tx", "thuong", "taixiu", "taixiuthuong"):
        return "tx"
    return None


def parse_amount(raw: str | int | float) -> int:
    s = str(raw or "").lower().strip().replace(" ", "").replace(",", "")
    if s.count(".") == 1 and len(s.split(".")[-1]) == 3 and s.replace(".", "").isdigit():
        s = s.replace(".", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    mult = 1
    if s.endswith("k"):
        mult, s = 1_000, s[:-1]
    elif s.endswith("m") or s.endswith("tr"):
        mult = 1_000_000
        s = s[:-2] if s.endswith("tr") else s[:-1]
    elif s.endswith("d") or s.endswith("đ"):
        s = s[:-1]
    if not s:
        raise ValueError("Số tiền không hợp lệ")
    value = int(round(float(s) * mult))
    if value < 0:
        raise ValueError("Số tiền không được âm")
    return value


def parse_int_money(value: Any, default: int | None = 0) -> int | None:
    try:
        if value is None or value == "":
            return default
        if isinstance(value, str):
            value = value.replace(",", "").replace(".", "").strip()
        return int(float(value))
    except (TypeError, ValueError):
        return default


def find_nested_value(data: Any, keys: tuple[str, ...]) -> Any:
    wanted = {k.lower() for k in keys}
    stack = [data]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            for k, v in cur.items():
                if str(k).lower() in wanted and v not in (None, ""):
                    return v
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def unwrap_dict(data: Any) -> dict[str, Any]:
    cur = data
    for _ in range(4):
        if not isinstance(cur, dict):
            break
        nxt = None
        for key in ("data", "result", "profile", "user", "account"):
            if isinstance(cur.get(key), dict):
                nxt = cur[key]
                break
        if nxt is None:
            break
        cur = nxt
    return cur if isinstance(cur, dict) else {}


def unwrap_list(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "list", "items", "records", "banks", "bankList", "rows", "sessions", "result"):
            val = data.get(key)
            if isinstance(val, list):
                return val
            if isinstance(val, dict):
                found = unwrap_list(val)
                if found:
                    return found
        for val in data.values():
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return val
    return []


def safe_message(data: Any) -> str:
    msg = find_nested_value(data, ("message", "msg", "error_description", "detail", "error"))
    text = str(msg or "").strip()
    text = re.sub(
        r"(?i)(access[_-]?token|refresh[_-]?token|session[_-]?key|authorization|jwt|token)\s*[:=]\s*[^,;\s]+",
        r"\1=[ẩn]",
        text,
    )
    text = re.sub(r"Bearer\s+[^\s,;]+", "Bearer [ẩn]", text, flags=re.I)
    return text[:220]


def is_auth_expired(status_code: int, data: Any) -> bool:
    if int(status_code or 0) in (401, 419):
        return True
    auth_codes = {"401", "419", "UNAUTHORIZED", "TOKEN_EXPIRED", "AUTH_EXPIRED", "JWT_EXPIRED"}
    auth_words = (
        "token expired",
        "jwt expired",
        "session expired",
        "unauthorized",
        "invalid token",
        "token invalid",
        "het phien",
        "hết phiên",
    )
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for k, v in item.items():
                kl = str(k).lower()
                if kl in ("code", "status", "errorcode", "error_code") and str(v).upper() in auth_codes:
                    return True
                if kl in ("message", "msg", "error", "detail") and any(w in str(v).lower() for w in auth_words):
                    return True
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(item, list):
            stack.extend(item)
    return False


def decode_session_nickname(session_key: str, response_data: Any, fallback_username: str) -> str:
    if session_key:
        raw = str(session_key).strip()
        parts = raw.split(".")
        candidates = [parts[1]] if len(parts) == 3 else []
        candidates.extend([raw, raw.replace("-", "+").replace("_", "/")])
        for cand in candidates:
            try:
                norm_c = cand.replace("-", "+").replace("_", "/")
                norm_c += "=" * (-len(norm_c) % 4)
                decoded = json.loads(base64.b64decode(norm_c.encode("ascii")).decode("utf-8-sig"))
                nick = find_nested_value(decoded, ("nickname", "nickName", "nick_name"))
                if nick:
                    return str(nick).strip()
            except Exception:
                continue
    nick = find_nested_value(response_data, ("nickName", "nickname", "nick_name"))
    return str(nick or fallback_username).strip()


def normalize_linked_banks(raw: Any, bank_name_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    name_map = {k.upper(): v for k, v in (bank_name_map or {}).items()}
    rows = unwrap_list(raw)
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        it = {str(k).lower().replace("_", ""): v for k, v in item.items()}
        code = (
            it.get("type")
            or it.get("bankcode")
            or it.get("bank")
            or it.get("code")
            or it.get("bankname")
            or ""
        )
        number = (
            it.get("walletnumber")
            or it.get("accountnumber")
            or it.get("accountno")
            or it.get("number")
            or it.get("receiver")
            or it.get("cardnumber")
            or ""
        )
        owner = (
            it.get("walletname")
            or it.get("accountname")
            or it.get("ownername")
            or it.get("fullname")
            or it.get("name")
            or ""
        )
        code_s = str(code).strip().upper()
        number_s = str(number).strip()
        owner_s = str(owner).strip()
        if not (code_s and number_s):
            continue
        key = (code_s, number_s)
        if key in seen:
            continue
        seen.add(key)
        title = name_map.get(code_s) or str(it.get("short") or it.get("bankname") or code_s).strip()
        result.append({
            "index": len(result),
            "bankCode": code_s,
            "bankName": title,
            "accountNumber": number_s,
            "accountName": owner_s.upper() if owner_s else "—",
        })
    return result


def parse_deposit_payload(amount: int, raw: Any) -> dict[str, Any]:
    body = raw if isinstance(raw, dict) else {}
    info = body.get("data") if isinstance(body.get("data"), dict) else unwrap_dict(body)

    qr_raw = str(info.get("qr") or info.get("qrCode") or info.get("qr_code") or "").strip()
    bank = str(info.get("type") or info.get("bankCode") or info.get("bank_name") or info.get("bank") or "").strip()
    acc_name = str(info.get("name") or info.get("accountName") or info.get("account_name") or "").strip()
    acc_num = str(
        info.get("number")
        or info.get("accountNumber")
        or info.get("account_number")
        or info.get("stk")
        or info.get("receiver")
        or info.get("bankNumber")
        or ""
    ).strip()
    memo = str(info.get("msg") or info.get("message") or info.get("content") or info.get("code") or "").strip()
    pay_url = str(info.get("url") or info.get("payUrl") or "").strip()
    if pay_url and not pay_url.lower().startswith("https://"):
        pay_url = ""
    expired = parse_int_money(info.get("expired") or info.get("expireIn"), 300) or 300
    expired = max(60, min(int(expired), 3600))
    order_amount = parse_int_money(info.get("amount"), amount) or amount

    return {
        "amount": int(order_amount),
        "bank": bank,
        "account_name": acc_name,
        "account_number": acc_num,
        "message": memo,
        "content": memo,
        "qr": qr_raw,
        "url": pay_url,
        "expired": int(expired),
        "created_at": time.time(),
    }


def _decode_base64_image(data_str: str) -> bytes | None:
    s = str(data_str or "").strip()
    if not s:
        return None
    if s.startswith("data:image/"):
        s = s.split(",", 1)[-1]
    elif s.startswith("http://") or s.startswith("https://"):
        try:
            r = requests.get(s, timeout=10)
            if r.status_code == 200 and r.content[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1"):
                return r.content
        except Exception:
            return None
        return None
    try:
        s_pad = "".join(s.split())
        s_pad += "=" * ((4 - len(s_pad) % 4) % 4)
        raw = base64.b64decode(s_pad, validate=False)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return None


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/remy-style-packs/OpenSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: int) -> str:
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    out = text
    while len(out) > 4 and draw.textlength(out + "…", font=font) > max_w:
        out = out[:-1]
    return out + "…"


def build_qr_png(deposit: dict[str, Any]) -> bytes:
    qr_bytes = _decode_base64_image(deposit.get("qr", ""))
    qr_img: Image.Image | None = None
    if qr_bytes:
        try:
            qr_img = Image.open(io.BytesIO(qr_bytes)).convert("RGB")
        except Exception:
            qr_img = None

    if qr_img is None:
        qr_payload = (
            deposit.get("qr")
            if deposit.get("qr") and not str(deposit["qr"]).startswith("data:")
            else (
                deposit.get("url")
                or f"BANK:{deposit.get('bank', '')}|STK:{deposit.get('account_number', '')}|"
                f"AMT:{deposit.get('amount', 0)}|MSG:{deposit.get('message', '')}"
            )
        )
        if qrcode is None:
            raise RuntimeError("Thiếu thư viện qrcode để tạo ảnh QR")
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_H,
            box_size=10,
            border=2,
        )
        qr.add_data(str(qr_payload))
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color="#0f172a", back_color="#ffffff").convert("RGB")

    W, H = 760, 1040
    card = Image.new("RGB", (W, H), "#060b18")
    draw = ImageDraw.Draw(card)

    for y in range(H):
        t = y / max(1, H - 1)
        r = int(6 + (14 - 6) * t)
        g = int(11 + (26 - 11) * t)
        b = int(24 + (54 - 24) * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    f_title = _load_font(29, bold=True)
    f_sub = _load_font(18, bold=False)
    f_badge = _load_font(19, bold=True)
    f_amount = _load_font(38, bold=True)
    f_label = _load_font(18, bold=False)
    f_val = _load_font(22, bold=True)
    f_memo = _load_font(24, bold=True)
    f_foot = _load_font(16, bold=False)

    draw.rounded_rectangle([(24, 24), (W - 24, H - 24)], radius=34, fill="#0c152b", outline="#1e40af", width=2)

    draw.rounded_rectangle([(24, 24), (W - 24, 146)], radius=34, fill="#172f73")
    draw.rectangle([(24, 104), (W - 24, 146)], fill="#172f73")
    bar_w = (W - 48) // 3
    draw.rectangle([(24, 144), (24 + bar_w, 150)], fill="#06b6d4")
    draw.rectangle([(24 + bar_w, 144), (24 + bar_w * 2, 150)], fill="#3b82f6")
    draw.rectangle([(24 + bar_w * 2, 144), (W - 24, 150)], fill="#10b981")

    bank_str = str(deposit.get("bank") or "BANK").upper()
    draw.text((56, 68), "CHUYỂN KHOẢN NHANH 24/7", fill="#ffffff", anchor="lm", font=f_title)
    draw.text((56, 106), f"{config.BOT_BRAND}  •  Quét QR tự động điền đúng thông tin", fill="#bfdbfe", anchor="lm", font=f_sub)

    bw = max(118, int(draw.textlength(bank_str, font=f_badge)) + 36)
    bx2 = W - 52
    bx1 = bx2 - bw
    draw.rounded_rectangle([(bx1, 60), (bx2, 108)], radius=24, fill="#0f172a", outline="#38bdf8", width=2)
    draw.text(((bx1 + bx2) // 2, 84), bank_str, fill="#e0f2fe", anchor="mm", font=f_badge)

    qr_size = 392
    qx = (W - qr_size) // 2
    qy = 200
    pad = 26
    draw.rounded_rectangle(
        [(qx - pad + 4, qy - pad + 8), (qx + qr_size + pad + 4, qy + qr_size + pad + 8)],
        radius=28,
        fill="#050a14",
    )
    draw.rounded_rectangle(
        [(qx - pad, qy - pad), (qx + qr_size + pad, qy + qr_size + pad)],
        radius=28,
        fill="#ffffff",
        outline="#38bdf8",
        width=2,
    )
    qr_resized = qr_img.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    card.paste(qr_resized, (qx, qy))

    tick_len, tick_w, c_tick = 32, 5, "#10b981"
    x0, y0, x1, y1 = qx - pad - 10, qy - pad - 10, qx + qr_size + pad + 10, qy + qr_size + pad + 10
    for (px, py, dx, dy) in (
        (x0, y0, tick_len, tick_len),
        (x1, y0, -tick_len, tick_len),
        (x0, y1, tick_len, -tick_len),
        (x1, y1, -tick_len, -tick_len),
    ):
        draw.line([(px, py), (px + dx, py)], fill=c_tick, width=tick_w)
        draw.line([(px, py), (px, py + dy)], fill=c_tick, width=tick_w)

    amount_int = int(deposit.get("amount") or 0)
    amount_str = f"{amount_int:,}".replace(",", ".") + " VNĐ"
    aw = max(290, int(draw.textlength(amount_str, font=f_amount)) + 68)
    ax1, ax2 = (W - aw) // 2, (W + aw) // 2
    ay1, ay2 = 648, 712
    draw.rounded_rectangle([(ax1, ay1), (ax2, ay2)], radius=32, fill="#062c22", outline="#10b981", width=2)
    draw.text((W // 2, (ay1 + ay2) // 2), amount_str, fill="#34d399", anchor="mm", font=f_amount)

    box_x1, box_x2 = 54, W - 54
    box_y1, box_y2 = 738, 948
    draw.rounded_rectangle([(box_x1, box_y1), (box_x2, box_y2)], radius=22, fill="#13203b", outline="#28406b", width=2)

    acc_num = str(deposit.get("account_number") or "").strip()
    stk_display = "Quét mã QR để xem STK" if (not acc_num or set(acc_num) == {"*"}) else acc_num
    acc_name = str(deposit.get("account_name") or "—").strip().upper()
    memo = str(deposit.get("message") or "—").strip()

    rows = [
        ("Ngân hàng nhận", bank_str),
        ("Số tài khoản", stk_display),
        ("Chủ tài khoản", acc_name),
    ]
    ry = box_y1 + 29
    for idx, (label, val) in enumerate(rows):
        draw.text((box_x1 + 24, ry), label, fill="#94a3b8", anchor="lm", font=f_label)
        val_fit = _fit_text(draw, val, f_val, 390)
        draw.text((box_x2 - 24, ry), val_fit, fill="#f8fafc", anchor="rm", font=f_val)
        if idx < len(rows) - 1:
            draw.line([(box_x1 + 20, ry + 22), (box_x2 - 20, ry + 22)], fill="#223557", width=1)
        ry += 44

    my1, my2 = box_y2 - 68, box_y2 - 14
    draw.rounded_rectangle([(box_x1 + 16, my1), (box_x2 - 16, my2)], radius=14, fill="#0b2847", outline="#38bdf8", width=2)
    draw.text((box_x1 + 32, (my1 + my2) // 2), "ND CK:", fill="#7dd3fc", anchor="lm", font=f_label)
    memo_fit = _fit_text(draw, memo, f_memo, 470)
    draw.text((box_x2 - 32, (my1 + my2) // 2), memo_fit, fill="#fde047", anchor="rm", font=f_memo)

    exp_ts = float(deposit.get("created_at") or time.time()) + int(deposit.get("expired") or 300)
    exp_str = datetime.fromtimestamp(exp_ts, tz=config.VN_TZ).strftime("%H:%M:%S %d/%m")
    draw.text(
        (W // 2, 974),
        "Vui lòng chuyển đúng số tiền & nội dung bắt buộc để cộng tiền tự động",
        fill="#cbd5e1",
        anchor="mm",
        font=f_foot,
    )
    draw.text((W // 2, 998), f"Mã QR có hiệu lực đến {exp_str} (VN)", fill="#64748b", anchor="mm", font=f_foot)

    out = io.BytesIO()
    card.save(out, format="PNG", optimize=True)
    return out.getvalue()


def parse_history_lines(data: Any) -> list[dict[str, Any]]:
    items = unwrap_list(data)
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = it.get("id", it.get("session", it.get("Phien", it.get("sessionId"))))
        if sid is None:
            continue
        raw_res = norm_text(
            str(it.get("resultTruyenThong", it.get("Ket_qua", it.get("result", it.get("outcome", "")))))
        ).upper().replace(" ", "")
        if raw_res in ("TAI", "BIG", "OVER", "HIGH"):
            result = config.TAI
        elif raw_res in ("XIU", "SMALL", "UNDER", "LOW"):
            result = config.XIU
        else:
            continue
        dice = it.get("dices")
        if not isinstance(dice, (list, tuple)) or len(dice) != 3:
            dice = [it.get("Xuc_xac_1"), it.get("Xuc_xac_2"), it.get("Xuc_xac_3")]
        try:
            dice = [int(x) for x in dice]
            if len(dice) != 3 or any(x < 1 or x > 6 for x in dice):
                dice = []
        except (TypeError, ValueError):
            dice = []
        raw_tot = it.get("point", it.get("Tong", it.get("total")))
        try:
            total = int(raw_tot) if raw_tot is not None else (sum(dice) if dice else None)
        except (TypeError, ValueError):
            total = sum(dice) if dice else None
        try:
            nsid: Any = int(str(sid).strip())
        except (TypeError, ValueError):
            nsid = str(sid).strip()
        out.append({"session": nsid, "dice": dice, "total": total, "result": result})
    uniq = {r["session"]: r for r in out}
    return sorted(uniq.values(), key=lambda x: sid_sort_key(x["session"]))


def fetch_history(table: str, limit: int = 500) -> list[dict[str, Any]]:
    cfg = config.TABLES[table]
    headers = {"User-Agent": "Mozilla/5.0", "Origin": cfg["origin"]}
    for url in (cfg["history"], cfg.get("fallback", "")):
        if not url:
            continue
        try:
            resp = requests.get(url, headers=headers, timeout=12)
            if resp.status_code != 200:
                continue
            payload = resp.json()
            rows = parse_history_lines(payload)
            if rows:
                return rows[-limit:]
        except Exception as exc:
            log.warning("Lỗi tải lịch sử %s: %s", table, str(exc)[:100])
    return []


class LC79Client:

    def __init__(self, username: str = "", nickname: str = "", access_token: str = "", jwt: str = "", password_md5: str = ""):
        self.username = username
        self.nickname = nickname
        self.access_token = access_token
        self.jwt = jwt
        self.password_md5 = password_md5
        self._lock = threading.RLock()
        self.on_auth_rotated = None

    @classmethod
    def login(cls, username: str, password_plain: str, *, is_md5: bool = False) -> tuple["LC79Client | None", int, str]:
        username = str(username or "").strip()
        if not username or not password_plain:
            return None, 0, "Thiếu tài khoản hoặc mật khẩu"
        pw_md5 = str(password_plain).strip().lower() if is_md5 else md5_hex(password_plain)
        try:
            r1 = requests.get(
                config.LC79_LOGIN_URL,
                params={"c": "3", "un": username, "pw": pw_md5, "cp": "R", "cl": "R", "pf": "web", "at": ""},
                headers=dict(config.LC79_HEADERS),
                timeout=18,
            )
            try:
                body1 = r1.json()
            except ValueError:
                return None, 0, f"API đăng nhập trả dữ liệu lỗi (HTTP {r1.status_code})"
            if r1.status_code >= 400 or not isinstance(body1, dict) or (
                body1.get("success") is not True and str(body1.get("errorCode")) != "0"
            ):
                err_code = body1.get("errorCode") if isinstance(body1, dict) else ""
                code_map = {
                    1007: "Sai tài khoản hoặc mật khẩu",
                    1109: "Tài khoản đang bị khóa",
                    2001: "Tài khoản cần đổi biệt danh trên web game trước",
                }
                detail = code_map.get(int(err_code) if str(err_code).isdigit() else -1) or safe_message(body1) or f"{config.BOT_BRAND} từ chối đăng nhập"
                return None, 0, detail

            access = str(body1.get("accessToken") or "").strip()
            sess_key = str(body1.get("sessionKey") or "").strip()
            if not access or not sess_key:
                return None, 0, "Thiếu accessToken/sessionKey ở bước 1"

            nickname = decode_session_nickname(sess_key, body1, username)

            r2 = requests.post(
                config.LC79_WLB + "/v1/lobby/auth/login",
                params={"cp": "R", "cl": "R", "pf": "web", "at": ""},
                headers=dict(config.LC79_HEADERS),
                json={"nickName": nickname, "accessToken": access},
                timeout=18,
            )
            try:
                body2 = r2.json()
            except ValueError:
                body2 = {"message": (r2.text or "")[:180]}
            if r2.status_code >= 400:
                return None, 0, safe_message(body2) or f"Lobby HTTP {r2.status_code}"
            b2_inner = unwrap_dict(body2)
            jwt = str(b2_inner.get("token") or b2_inner.get("jwt") or body2.get("token") or "").strip()
            if not jwt:
                return None, 0, safe_message(body2) or "Lobby không trả JWT"

            client = cls(username=username, nickname=nickname, access_token=access, jwt=jwt, password_md5=pw_md5)
            bal = client.get_balance()
            if bal is None:
                remote = body2.get("remoteLoginResp") if isinstance(body2, dict) else {}
                bal = parse_int_money(remote.get("money") if isinstance(remote, dict) else 0, 0) or 0
            return client, int(bal), ""
        except requests.RequestException:
            return None, 0, f"Không kết nối được máy chủ {config.BOT_BRAND}. Thử lại sau."
        except Exception as exc:
            log.warning("Login exception: %s", str(exc)[:120])
            return None, 0, "Đăng nhập thất bại. Vui lòng thử lại."

    def refresh_jwt(self) -> str:
        with self._lock:
            if self.jwt:
                try:
                    rr = requests.post(
                        config.LC79_WLB + "/v1/lobby/auth/refresh",
                        headers={**config.LC79_HEADERS, "Authorization": f"Bearer {self.jwt}"},
                        json={},
                        timeout=14,
                    )
                    if rr.status_code < 400:
                        data = rr.json()
                        new_jwt = str(unwrap_dict(data).get("token") or data.get("token") or "").strip()
                        if new_jwt:
                            self.jwt = new_jwt
                            if self.on_auth_rotated:
                                self.on_auth_rotated(self.username, self.nickname, self.access_token, self.jwt)
                            return self.jwt
                except Exception:
                    pass

            if self.password_md5 and self.username:
                r1 = requests.get(
                    config.LC79_LOGIN_URL,
                    params={"c": "3", "un": self.username, "pw": self.password_md5, "cp": "R", "cl": "R", "pf": "web", "at": ""},
                    headers=dict(config.LC79_HEADERS),
                    timeout=18,
                )
                b1 = r1.json()
                if r1.status_code >= 400 or (b1.get("success") is not True and str(b1.get("errorCode")) != "0"):
                    raise RuntimeError(safe_message(b1) or "Không cấp lại được AccessToken")
                self.access_token = str(b1.get("accessToken") or "").strip()
                self.nickname = decode_session_nickname(str(b1.get("sessionKey") or ""), b1, self.username)

            r2 = requests.post(
                config.LC79_WLB + "/v1/lobby/auth/login",
                params={"cp": "R", "cl": "R", "pf": "web", "at": ""},
                headers=dict(config.LC79_HEADERS),
                json={"nickName": self.nickname, "accessToken": self.access_token},
                timeout=18,
            )
            b2 = r2.json()
            if r2.status_code >= 400 or is_auth_expired(r2.status_code, b2):
                raise RuntimeError(safe_message(b2) or f"Phiên {config.BOT_BRAND} hết hạn, vui lòng đăng nhập lại")
            new_jwt = str(unwrap_dict(b2).get("token") or b2.get("token") or "").strip()
            if not new_jwt:
                raise RuntimeError("Lobby không cấp JWT mới")
            self.jwt = new_jwt
            if self.on_auth_rotated:
                self.on_auth_rotated(self.username, self.nickname, self.access_token, self.jwt)
            return self.jwt

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: int = 15,
        retry_auth: bool = True,
    ) -> Any:
        def _do(tok: str):
            q = {"cp": "R", "cl": "R", "pf": "web", "at": tok}
            if params:
                q.update(params)
            headers = {**config.LC79_HEADERS, "Authorization": f"Bearer {tok}"}
            resp = requests.request(method.upper(), url, params=q, json=payload, headers=headers, timeout=timeout)
            try:
                body = resp.json()
            except ValueError:
                body = {"message": (resp.text or "")[:240]}
            return resp, body

        resp, body = _do(self.jwt)
        if is_auth_expired(resp.status_code, body) and retry_auth:
            new_tok = self.refresh_jwt()
            resp, body = _do(new_tok)
        if is_auth_expired(resp.status_code, body):
            raise RuntimeError(f"Phiên {config.BOT_BRAND} đã hết hạn. Vui lòng /start đăng nhập lại.")
        if resp.status_code >= 400:
            raise RuntimeError(safe_message(body) or f"{config.BOT_BRAND} HTTP {resp.status_code}")
        return body

    def get_balance(self) -> int | None:
        for url in (config.PROFILE_BALANCE_URL, config.ACCOUNT_URL):
            try:
                body = self.request("GET", url, timeout=10)
                val = parse_int_money(find_nested_value(body, ("balance", "money", "availableBalance")), None)
                if val is not None:
                    return val
            except Exception:
                continue
        return None

    def get_jackpots(self) -> dict[str, int]:
        try:
            body = self.request("GET", config.JACKPOT_REST_URL, timeout=10)
            out: dict[str, int] = {}
            if isinstance(body, dict):
                for k, v in body.items():
                    if isinstance(v, list) and len(v) >= 3 and v[2] is not None:
                        out[k] = int(round(float(v[2])))
            return out
        except Exception:
            return {}

    def change_password(self, current_plain: str, new_plain: str) -> str:
        if not current_plain or not new_plain:
            raise ValueError("Thiếu mật khẩu cũ hoặc mật khẩu mới")
        if len(new_plain) < 6:
            raise ValueError("Mật khẩu mới nên từ 6 ký tự trở lên")
        old_md5 = md5_hex(current_plain)
        new_md5 = md5_hex(new_plain)
        raw = self.request(
            "POST",
            config.CHANGE_PASSWORD_URL,
            payload={"currentPassword": old_md5, "newPassword": new_md5},
        )
        body = raw if isinstance(raw, dict) else {}
        if body.get("code") in (0, "0") or body.get("success") is True:
            self.password_md5 = new_md5
            return new_md5
        raise RuntimeError(safe_message(body) or "Đổi mật khẩu thất bại")

    def create_deposit(self, amount: int) -> dict[str, Any]:
        amt = int(amount)
        if amt < config.MIN_DEPOSIT_BANK:
            raise ValueError(f"Số tiền nạp tối thiểu {config.MIN_DEPOSIT_BANK:,}".replace(",", ".") + "đ")
        if amt > config.MAX_DEPOSIT_BANK:
            raise ValueError(f"Số tiền nạp tối đa {config.MAX_DEPOSIT_BANK:,}".replace(",", ".") + "đ")
        raw = self.request(
            "GET",
            config.CASH_IN_BANK_URL,
            params={"amount": amt},
            timeout=18,
        )
        body = raw if isinstance(raw, dict) else {}
        data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
        has_dep_fields = any(data_obj.get(k) for k in ("qr", "qrCode", "qr_code", "receiver", "number", "msg", "url"))
        ok = (
            body.get("code") in (0, 1, "0", "1")
            or body.get("success") is True
            or str(body.get("message", "")).lower() == "success"
            or has_dep_fields
        )
        if not ok:
            raise RuntimeError(safe_message(body) or "Không tạo được lệnh nạp")
        return parse_deposit_payload(amt, raw)

    def _get_bank_name_map(self) -> dict[str, str]:
        try:
            raw = self.request("GET", config.LIST_BANK_CASHOUT_URL, timeout=10)
            rows = unwrap_list(raw)
            out: dict[str, str] = {}
            for r in rows:
                if not isinstance(r, dict):
                    continue
                code = str(r.get("code") or r.get("bankCode") or r.get("type") or "").strip().upper()
                name = str(r.get("short") or r.get("name") or r.get("bankName") or "").strip()
                if code and name:
                    out[code] = name
            return out
        except Exception:
            return {}

    def get_linked_banks(self) -> list[dict[str, Any]]:
        raw = self.request("GET", config.WALLET_USED_URL, params={"type": "bank"}, timeout=12)
        banks = normalize_linked_banks(raw, bank_name_map=self._get_bank_name_map())
        if banks:
            return banks
        try:
            raw2 = self.request("GET", config.LIST_BANK_CASHOUT_URL, timeout=10)
            return normalize_linked_banks(raw2)
        except Exception:
            return []

    def get_withdraw_config(self) -> dict[str, Any]:
        minimum = config.MIN_WITHDRAW_BANK
        maximum = config.MAX_WITHDRAW_BANK
        need_otp = False
        denoms: list[int] = list(config.WITHDRAW_PRESETS)
        try:
            raw = self.request("POST", config.PAYMENT_CONFIG_URL, payload={}, timeout=12)
            cfg_min = parse_int_money(
                find_nested_value(raw, ("XUT_MIN_AMOUNT_CAN_WITHDRAW_BANK", "MIN_AMOUNT_CAN_WITHDRAW_BANK")), 0
            )
            cfg_max = parse_int_money(
                find_nested_value(raw, ("XUT_MAX_AMOUNT_CAN_WITHDRAW_BANK", "MAX_AMOUNT_CAN_WITHDRAW_BANK")), 0
            )
            if cfg_min and cfg_min > 0:
                minimum = int(cfg_min)
            if cfg_max and cfg_max > 0:
                maximum = int(cfg_max)
            otp_flag = find_nested_value(raw, ("NEED_CHECK_OTP_CASH_OUT",))
            if isinstance(otp_flag, bool):
                need_otp = otp_flag
            elif isinstance(otp_flag, str):
                need_otp = otp_flag.strip().lower() in ("true", "1", "yes")
            raw_denoms = find_nested_value(raw, ("MENH_GIA_RUT_BANK",))
            if isinstance(raw_denoms, list):
                parsed = sorted({n for n in (parse_int_money(x, 0) for x in raw_denoms) if n and n >= minimum})
                if parsed:
                    denoms = parsed
        except Exception as exc:
            log.warning("Không đọc được payment config: %s", str(exc)[:100])
        return {"denominations": denoms, "minimum": minimum, "maximum": maximum, "need_otp": need_otp}

    def request_otp_cash_out(self) -> dict[str, Any]:
        raw = self.request("GET", config.OTP_CASH_OUT_URL, timeout=12)
        return raw if isinstance(raw, dict) else {"message": str(raw)}

    def register_bank(self, bank_code: str, account_number: str, account_name: str) -> dict[str, Any]:
        import unicodedata
        b_code = str(bank_code or "").strip().upper()
        acct_num = re.sub(r"\s+", "", str(account_number or ""))
        raw_name = str(account_name or "").strip()
        # Normalize Vietnamese accents -> uppercase ASCII letters + single spaces
        no_accent = unicodedata.normalize("NFD", raw_name).encode("ascii", "ignore").decode("ascii")
        no_accent = no_accent.replace("đ", "d").replace("Đ", "D")
        acct_name = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z\s]", "", no_accent)).strip().upper()
        if not b_code or not acct_num or not acct_name:
            raise ValueError("Thiếu mã ngân hàng, số tài khoản hoặc tên chủ tài khoản hợp lệ.")
        if not acct_num.isdigit() or len(acct_num) < 6:
            raise ValueError("Số tài khoản chỉ gồm chữ số và tối thiểu 6 số.")
        raw = self.request(
            "POST",
            config.REGISTER_BANK_URL,
            payload={"bank": b_code, "account_number": acct_num, "account_name": acct_name},
            timeout=15,
        )
        body = raw if isinstance(raw, dict) else {}
        code = body.get("code")
        if code in (0, "0") or body.get("success") is True:
            return {"ok": True, "bank": b_code, "account_number": acct_num, "account_name": acct_name, "raw": body}
        raise RuntimeError(safe_message(body) or "Thiết lập ngân hàng thất bại")

    def get_security_info(self) -> dict[str, Any]:
        try:
            raw = self.request("GET", config.SECURITY_INFO_URL, timeout=12)
            inner = unwrap_dict(raw)
            return inner if isinstance(inner, dict) else {}
        except Exception:
            return {}

    def verify_telegram_otp(self, code: str) -> dict[str, Any]:
        otp = re.sub(r"\D", "", str(code or ""))
        if len(otp) != 6:
            raise ValueError("Mã OTP Telegram phải gồm đúng 6 chữ số.")
        raw = self.request(
            "POST",
            config.TELEGRAM_LINK_VERIFY_URL,
            payload={"code": otp},
            timeout=15,
        )
        body = raw if isinstance(raw, dict) else {}
        if body.get("code") in (0, "0") or body.get("success") is True:
            return body
        raise RuntimeError(safe_message(body) or "Mã OTP không hợp lệ hoặc đã hết hạn")

    def change_otp_priority(self, prio: str) -> dict[str, Any]:
        t = str(prio or "").strip().upper()
        if t not in ("TELEGRAM", "MOBILE"):
            raise ValueError("Ưu tiên OTP chỉ nhận TELEGRAM hoặc MOBILE.")
        raw = self.request(
            "PUT",
            config.SECURITY_CHANGE_PRIORITY_URL,
            payload={"type": t},
            timeout=12,
        )
        body = raw if isinstance(raw, dict) else {}
        if body.get("code") in (0, "0") or body.get("success") is True:
            return body
        raise RuntimeError(safe_message(body) or "Không đổi được ưu tiên OTP")

    def withdraw(self, amount: int, bank_index: int = 0, otp: str = "") -> dict[str, Any]:
        amt = int(amount)
        banks = self.get_linked_banks()
        if not banks:
            raise RuntimeError("Không tìm thấy ngân hàng đã liên kết (wallet-used trống).")
        bank = next((b for b in banks if b["index"] == bank_index), banks[0])
        cfg = self.get_withdraw_config()
        if cfg["minimum"] and amt < cfg["minimum"]:
            raise ValueError(f"Số tiền rút tối thiểu là {cfg['minimum']:,}".replace(",", ".") + "đ")
        if cfg["maximum"] and amt > cfg["maximum"]:
            raise ValueError(f"Số tiền rút tối đa là {cfg['maximum']:,}".replace(",", ".") + "đ")
        bal = self.get_balance()
        if bal is not None and amt > bal:
            raise ValueError(f"Số dư không đủ (hiện có {bal:,}".replace(",", ".") + "đ)")

        payload = {
            "type": bank["bankCode"].upper(),
            "number": bank["accountNumber"],
            "name": bank["accountName"].upper(),
            "amount": amt,
            "otp": str(otp or "").strip(),
        }
        raw = self.request("POST", config.CASH_OUT_BANK_URL, payload=payload, timeout=18)
        body = raw if isinstance(raw, dict) else {}
        code = body.get("code")
        ok = code in (0, 1, "0", "1") or body.get("success") is True
        if not ok:
            if str(code) == "-13":
                raise RuntimeError("Chủ tài khoản phải trùng với lần rút trước (mã -13).")
            raise RuntimeError(safe_message(body) or f"{config.BOT_BRAND} từ chối lệnh rút")
        cur_money = parse_int_money(body.get("current_money"), None)
        return {
            "amount": amt,
            "bank": bank["bankCode"],
            "account_tail": bank["accountNumber"][-4:],
            "account_name": bank["accountName"],
            "message": safe_message(body) or "Lệnh rút đang được xử lý",
            "current_money": cur_money,
        }

    def get_deposit_history(self, limit: int = 10, channel_id: int = 2) -> list[dict[str, Any]]:
        raw = self.request(
            "GET",
            config.LC79_WSSLOT + "/v1/lobby/transaction/history",
            params={"limit": max(1, min(limit, 30)), "channel_id": int(channel_id), "type": "DEPOSIT"},
        )
        rows = unwrap_list(raw)
        return [
            {
                "id": str(r.get("id") or ""),
                "amount": parse_int_money(r.get("amount"), 0) or 0,
                "status": str(r.get("status") or "Chờ xử lý"),
                "time": str(r.get("dateTime") or ""),
                "content": str(r.get("content") or r.get("reason") or ""),
            }
            for r in rows[:limit]
            if isinstance(r, dict)
        ]

    def get_withdraw_history(self, limit: int = 6) -> list[dict[str, Any]]:
        raw = self.request(
            "GET",
            config.LC79_WSSLOT + "/v1/lobby/transaction/history",
            params={"limit": max(1, min(limit, 30)), "channel_id": 2, "type": "WITHDRAW"},
        )
        rows = unwrap_list(raw)
        return [
            {
                "id": str(r.get("id") or ""),
                "amount": parse_int_money(r.get("amount"), 0) or 0,
                "status": str(r.get("status") or "Đang xử lý"),
                "time": str(r.get("dateTime") or ""),
                "reason": str(r.get("reason") or r.get("content") or ""),
            }
            for r in rows[:limit]
            if isinstance(r, dict)
        ]


# ==================== [UTILS_BOT] ====================

import asyncio
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import requests
try:
    import qrcode
except Exception:
    qrcode = None
from requests.adapters import HTTPAdapter

import config

try:
    from PIL import Image, ImageEnhance, ImageOps
except ImportError:
    Image = None
    ImageEnhance = None
    ImageOps = None

try:
    import pytesseract
except ImportError:
    pytesseract = None

try:
    from telethon import TelegramClient, events, functions
    from telethon.errors import FloodWaitError, SessionPasswordNeededError
    from telethon.sessions import StringSession
except ImportError:
    TelegramClient = None
    events = None
    functions = None
    FloodWaitError = Exception
    SessionPasswordNeededError = Exception
    StringSession = None

utils_log = logging.getLogger("utils_bot")

ZAKA_BOT_USERNAME = "zakadeep_bot"
ZAKA_BOT_ID = 8814228345
XNB_BOT_USERNAME = "XNB77_bot"
XNB_BOT_ID = 9110388178

LC79_CODE_CHANNEL = "@codelaucuagame"
LC79_CODE_CHANNEL_ID = -1002237214360

REQUIRED_CHANNELS = [
    ("@XNB77", -1004393702278),
    ("@zaka", -1004480076762),
    (LC79_CODE_CHANNEL, LC79_CODE_CHANNEL_ID),
]
BDSD_GROUP_ID = -1003806492891
KEEP_CHAT_IDS = {
    BDSD_GROUP_ID,
    -1004393702278,
    -1004480076762,
    LC79_CODE_CHANNEL_ID,
    ZAKA_BOT_ID,
    XNB_BOT_ID,
}
KEEP_USERNAMES = {
    "xnb77",
    "zaka",
    "codelaucuagame",
    "zakadeep_bot",
    "xnb77_bot",
}

PROTECTED_PHONE_SUFFIX = "327387944"
PROTECTED_USERNAMES: set[str] = set()  # Guarded by ADMIN Telegram ID & phone suffix

PING_INTERVAL_SEC = 300
CHECKIN_HOUR_VN = 12
CHECKIN_MINUTE_VN = 0
AUTOCODE_PRICE = 5555
AUTOCODE_BANK_NAME = "TPBank"
AUTOCODE_BANK_BIN = "970423"
AUTOCODE_STK = "24032506210"
AUTOCODE_OWNER = "HOANG THANH TUNG"
AUTOCODE_QR_COOLDOWN = 60.0
AUTOCODE_QR_TTL = 600.0
MAX_REDEEM_ACCOUNTS_USER = 2
LC79_REDEEM_URL = f"{config.LC79_GAMEAPI}/v1/giftcode/redemption?cp=R&cl=R&pf=web&at="

VI_LANG_KEYWORDS = ("tiếng việt", "tieng viet", "vietnamese", "🇻🇳")
DAILY_MENU_KEYWORDS = (
    "6m/ngày", "6m/day", "nhận 6m", "nhan 6m", "6m",
    "daily", "reward", "gift", "check-in", "checkin",
    "每日", "签到", "领取", "奖励", "禮包", "領取", "獎勵",
    "매일", "보상", "출석", "報酬", "受け取", "デイリー",
    "ежеднев", "награда", "подарок",
    "recompensa", "diari", "récompense", "quotidien",
    "belohnung", "täglich", "premi", "مكافأة", "يومي",
    "รางวัล", "รายวัน", "hadiah", "harian", "ödül", "günlük",
    "🎁",
)
CLAIM_BTN_KEYWORDS = (
    "claim daily", "claim", "6,000,000", "6000000",
    "nhận hàng ngày", "nhận 6m", "nhan 6m", "nhận ngay",
    "领取", "簽到", "領取", "立即领取", "签到",
    "받기", "수령", "受け取る", "受領",
    "забрать", "получить", "reclamar", "réclamer",
    "einlösen", "abholen", "resgatar", "riscatta",
    "استلام", "รับ", "klaim", "al", "🎁",
)

INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
URL_RE = re.compile(r"https?://\S+|t\.me/\S+", re.I)


def _norm_digits(s: str) -> str:
    return re.sub(r"\D", "", str(s or ""))


def is_protected_account(phone: str = "", username: str = "") -> bool:
    digits = _norm_digits(phone)
    if digits and digits.endswith(PROTECTED_PHONE_SUFFIX):
        return True
    uname = str(username or "").strip().lstrip("@").lower()
    if uname and uname in PROTECTED_USERNAMES:
        return True
    dyn_admin = str(config.get_admin_username() or "").strip().lstrip("@").lower()
    if uname and dyn_admin and not dyn_admin.startswith("id:") and uname == dyn_admin:
        return True
    return False


def _btn_matches(text: str, keywords: tuple[str, ...]) -> bool:
    low = str(text or "").strip().lower()
    return any(kw in low for kw in keywords)


def fix_hex_ocr(s: str) -> str:
    t = s.upper().replace(" ", "")
    parts = t.split("-")
    if len(parts) == 3:
        trans = str.maketrans({"O": "0", "Q": "0", "I": "1", "L": "1", "S": "5"})
        parts[1] = parts[1].translate(trans)
        parts[2] = parts[2].translate(trans)
        return "-".join(parts)
    return t


def extract_lc79_codes(text: str) -> list[str]:
    clean = INVISIBLE_RE.sub("", str(text or ""))
    clean = URL_RE.sub(" ", clean)
    drop4 = bool(re.search(r"bỏ\s*4\s*(?:chữ|ký tự|kí tự)\s*đầu", clean, re.I))
    out: list[str] = []
    for raw in re.findall(r"\b[A-Za-z0-9]{6,20}\b", clean):
        up = raw.upper()
        if up.isdigit() or up in {"HTTPS", "HTTP", "LC79", "GIFTCODE", "CODE", "MINIGAME"}:
            continue
        if not any(ch.isalpha() for ch in up):
            continue
        cands = [up]
        if up.startswith("LC79") and len(up) >= 10:
            cands.append(up[4:])
        elif drop4 and len(up) >= 10:
            cands.insert(0, up[4:])
        for c in cands:
            if 6 <= len(c) <= 16 and c not in out:
                out.append(c)
    return out[:6]


def _emv_tlv(tag: str, val: str) -> str:
    return f"{tag}{len(val):02d}{val}"


def _crc16_ccitt(data: str) -> str:
    crc = 0xFFFF
    for b in data.encode("utf-8"):
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def build_vietqr_payload(bank_bin: str, stk: str, amount: int, memo: str) -> str:
    acc_info = _emv_tlv("00", "A000000727") + _emv_tlv(
        "01", _emv_tlv("00", bank_bin) + _emv_tlv("01", stk)
    ) + _emv_tlv("02", "QRIBFTTA")
    add_data = _emv_tlv("08", memo[:50])
    body = (
        _emv_tlv("00", "01")
        + _emv_tlv("01", "12")
        + _emv_tlv("38", acc_info)
        + _emv_tlv("53", "704")
        + _emv_tlv("54", str(int(amount)))
        + _emv_tlv("58", "VN")
        + _emv_tlv("62", add_data)
        + "6304"
    )
    return body + _crc16_ccitt(body)


def build_tpbank_qr_png(tg_id: int) -> bytes:
    memo = f"autocode{tg_id}"
    payload = build_vietqr_payload(AUTOCODE_BANK_BIN, AUTOCODE_STK, AUTOCODE_PRICE, memo)
    if qrcode is None or Image is None:
        try:
            url = (
                f"https://img.vietqr.io/image/{AUTOCODE_BANK_BIN}-{AUTOCODE_STK}-compact2.png"
                f"?amount={AUTOCODE_PRICE}&addInfo={memo}&accountName=HOANG%20THANH%20TUNG"
            )
            r = requests.get(url, timeout=8)
            if r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n":
                return r.content
        except Exception:
            pass
        return b""
    from PIL import ImageDraw, ImageFont
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#111827", back_color="#FFFFFF").convert("RGB").resize((420, 420))

    w, h = 560, 740
    card = Image.new("RGB", (w, h), "#0F172A")
    draw = ImageDraw.Draw(card)
    draw.rectangle([0, 0, w, 92], fill="#5B21B6")
    draw.rectangle([0, 92, w, 98], fill="#F59E0B")
    try:
        f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
        f_sub = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 19)
        f_lbl = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 21)
    except Exception:
        f_title = f_sub = f_lbl = ImageFont.load_default()

    draw.text((w // 2, 34), "TPBANK  •  VIETQR", fill="#FFFFFF", font=f_title, anchor="mm")
    draw.text((w // 2, 68), "TIEN ICH BOT", fill="#FDE68A", font=f_sub, anchor="mm")

    draw.rounded_rectangle([54, 122, w - 54, 574], radius=24, fill="#FFFFFF", outline="#F59E0B", width=3)
    card.paste(qr_img, ((w - 420) // 2, 138))

    draw.text((w // 2, 606), f"STK: {AUTOCODE_STK}", fill="#F8FAFC", font=f_title, anchor="mm")
    draw.text((w // 2, 642), f"CHU TK: {AUTOCODE_OWNER}", fill="#CBD5E1", font=f_sub, anchor="mm")
    draw.text((w // 2, 678), "", fill="#34D399", font=f_lbl, anchor="mm")
    draw.text((w // 2, 710), f"NOI DUNG: {memo}", fill="#FBBF24", font=f_lbl, anchor="mm")

    buf = io.BytesIO()
    card.save(buf, format="PNG")
    return buf.getvalue()


def parse_incoming_amount_vnd(text: str) -> int:
    """Parse incoming credit (+amount VND/VNĐ/đ/d), ignoring outgoing debits (-)."""
    raw = str(text or "")
    m = re.search(r"\+\s*([0-9][0-9.,\s]{0,20})\s*(?:VND|VNĐ|đ|d)\b", raw, flags=re.IGNORECASE)
    if not m:
        return 0
    digits = re.sub(r"[.,\s]", "", m.group(1))
    try:
        val = int(digits)
        return val if val > 0 else 0
    except ValueError:
        return 0


def parse_bdsd_autocode(text: str) -> tuple[int, int] | None:
    """Return (tg_user_id, incoming_amount) if message matches incoming +amount and AUTOCODE<id>."""
    amount = parse_incoming_amount_vnd(text)
    if amount < AUTOCODE_PRICE:
        return None
    norm = re.sub(r"\s+", " ", str(text or "").upper()).strip()
    # Match full Telegram user ID (word boundary avoids autocode123 matching autocode1234)
    m = re.search(r"\bAUTOCODE\s*([0-9]{5,15})\b", norm)
    if not m:
        return None
    try:
        uid = int(m.group(1))
    except ValueError:
        return None
    return (uid, amount) if uid > 0 else None


class UtilsStore:
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or config.DB_PATH
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=15)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS tg_accounts (
                    tg_user_id INTEGER PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    phone TEXT DEFAULT '',
                    username TEXT DEFAULT '',
                    display_name TEXT DEFAULT '',
                    session_str TEXT NOT NULL,
                    is_protected INTEGER DEFAULT 0,
                    xnb_lang_set INTEGER DEFAULT 0,
                    last_checkin_day TEXT DEFAULT '',
                    last_status TEXT DEFAULT '',
                    created_at REAL DEFAULT 0
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS redeem_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_md5 TEXT NOT NULL,
                    nickname TEXT DEFAULT '',
                    jwt TEXT DEFAULT '',
                    access_token TEXT DEFAULT '',
                    balance INTEGER DEFAULT 0,
                    last_result TEXT DEFAULT 'Sẵn sàng',
                    owner_id INTEGER DEFAULT 0,
                    updated_at REAL DEFAULT 0
                )
                """
            )
            try:
                c.execute("ALTER TABLE redeem_accounts ADD COLUMN owner_id INTEGER DEFAULT 0")
            except Exception:
                pass
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS ping_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    enabled INTEGER DEFAULT 1,
                    last_status TEXT DEFAULT 'Chờ ping',
                    last_ms INTEGER DEFAULT 0,
                    last_checked REAL DEFAULT 0,
                    fail_count INTEGER DEFAULT 0
                )
                """
            )
            c.execute("CREATE TABLE IF NOT EXISTS checkin_meta (k TEXT PRIMARY KEY, v TEXT DEFAULT '')")
            c.execute("CREATE TABLE IF NOT EXISTS paid_users (tg_user_id INTEGER PRIMARY KEY, expires_at REAL DEFAULT 0, updated_at REAL DEFAULT 0)")
            c.execute("CREATE TABLE IF NOT EXISTS bdsd_processed (msg_key TEXT PRIMARY KEY, tg_user_id INTEGER DEFAULT 0, amount INTEGER DEFAULT 0, created_at REAL DEFAULT 0)")
            c.commit()

    # --- Shared Telegram accounts ---
    def save_tg_account(self, *, tg_user_id: int, owner_id: int, phone: str, username: str, display_name: str, session_str: str) -> bool:
        prot = 1 if is_protected_account(phone, username) else 0
        with self._lock, self._conn() as c:
            c.execute(
                """
                INSERT INTO tg_accounts (tg_user_id, owner_id, phone, username, display_name, session_str, is_protected, xnb_lang_set, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(tg_user_id) DO UPDATE SET
                    owner_id=excluded.owner_id, phone=excluded.phone, username=excluded.username,
                    display_name=excluded.display_name, session_str=excluded.session_str, is_protected=excluded.is_protected
                """,
                (tg_user_id, owner_id, phone, username, display_name, session_str, prot, time.time()),
            )
            c.commit()
        return bool(prot)

    def list_tg_accounts(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM tg_accounts ORDER BY is_protected DESC, created_at ASC").fetchall()]

    def delete_tg_account(self, tg_user_id: int) -> bool:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT is_protected, phone, username FROM tg_accounts WHERE tg_user_id=?", (tg_user_id,)).fetchone()
            if not row or row["is_protected"] or is_protected_account(row["phone"], row["username"]):
                return False
            c.execute("DELETE FROM tg_accounts WHERE tg_user_id=?", (tg_user_id,))
            c.commit()
            return True

    def mark_xnb_lang_set(self, tg_user_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE tg_accounts SET xnb_lang_set=1 WHERE tg_user_id=?", (tg_user_id,))
            c.commit()

    def update_checkin_status(self, tg_user_id: int, day_str: str, status: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE tg_accounts SET last_checkin_day=?, last_status=? WHERE tg_user_id=?", (day_str, status[:240], tg_user_id))
            c.commit()

    # --- LC79 Game Redeem accounts ---
    def save_redeem_account(self, *, username: str, password_md5: str, nickname: str, jwt: str, access_token: str, balance: int, owner_id: int = 0) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                """
                INSERT INTO redeem_accounts (username, password_md5, nickname, jwt, access_token, balance, last_result, owner_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'Sẵn sàng', ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    password_md5=excluded.password_md5, nickname=excluded.nickname, jwt=excluded.jwt,
                    access_token=excluded.access_token, balance=excluded.balance,
                    owner_id=CASE WHEN excluded.owner_id > 0 THEN excluded.owner_id ELSE redeem_accounts.owner_id END,
                    updated_at=excluded.updated_at
                """,
                (username, password_md5, nickname, jwt, access_token, int(balance), int(owner_id), time.time()),
            )
            c.commit()

    def list_redeem_accounts(self, owner_id: int | None = None) -> list[dict[str, Any]]:
        with self._lock, self._conn() as c:
            if owner_id is not None:
                return [dict(r) for r in c.execute("SELECT * FROM redeem_accounts WHERE owner_id=? ORDER BY id ASC", (int(owner_id),)).fetchall()]
            return [dict(r) for r in c.execute("SELECT * FROM redeem_accounts ORDER BY id ASC").fetchall()]

    def count_redeem_accounts(self, owner_id: int) -> int:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT COUNT(*) AS cnt FROM redeem_accounts WHERE owner_id=?", (int(owner_id),)).fetchone()
            return int(row["cnt"]) if row else 0

    def delete_redeem_account(self, acc_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM redeem_accounts WHERE id=?", (acc_id,))
            c.commit()

    def update_redeem_result(self, acc_id: int, balance: int | None, result: str) -> None:
        with self._lock, self._conn() as c:
            if balance is not None:
                c.execute("UPDATE redeem_accounts SET balance=?, last_result=?, updated_at=? WHERE id=?", (int(balance), result[:120], time.time(), acc_id))
            else:
                c.execute("UPDATE redeem_accounts SET last_result=?, updated_at=? WHERE id=?", (result[:120], time.time(), acc_id))
            c.commit()

    # --- Meta & Ping Links ---
    def get_meta(self, k: str) -> str:
        with self._lock, self._conn() as c:
            r = c.execute("SELECT v FROM checkin_meta WHERE k=?", (k,)).fetchone()
            return str(r["v"]) if r else ""

    def set_meta(self, k: str, v: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO checkin_meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
            c.commit()

    def get_paid_expiry(self, tg_user_id: int) -> float:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT expires_at FROM paid_users WHERE tg_user_id=?", (int(tg_user_id),)).fetchone()
            return float(row["expires_at"]) if row else 0.0

    def is_paid_active(self, tg_user_id: int) -> bool:
        return self.get_paid_expiry(tg_user_id) > time.time()

    def grant_paid_days(self, tg_user_id: int, days: int = 1) -> float:
        now = time.time()
        cur = self.get_paid_expiry(tg_user_id)
        new_exp = max(now, cur) + max(1, int(days)) * 86400.0
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO paid_users (tg_user_id, expires_at, updated_at) VALUES (?, ?, ?)",
                (int(tg_user_id), new_exp, now),
            )
            c.commit()
        return new_exp

    def mark_bdsd_processed(self, msg_key: str, tg_user_id: int, amount: int) -> bool:
        """Return True if newly marked, False if already processed before."""
        with self._lock, self._conn() as c:
            cur = c.execute("SELECT 1 FROM bdsd_processed WHERE msg_key=?", (msg_key,)).fetchone()
            if cur:
                return False
            c.execute(
                "INSERT INTO bdsd_processed (msg_key, tg_user_id, amount, created_at) VALUES (?, ?, ?, ?)",
                (msg_key, int(tg_user_id), int(amount), time.time()),
            )
            c.commit()
            return True

    def add_ping_link(self, owner_id: int, url: str) -> int:
        with self._lock, self._conn() as c:
            cur = c.execute("INSERT INTO ping_links(owner_id, url, enabled, last_status) VALUES(?, ?, 1, 'Chờ ping')", (owner_id, url))
            c.commit()
            return int(cur.lastrowid)

    def list_ping_links(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM ping_links ORDER BY id ASC").fetchall()]

    def toggle_ping_link(self, link_id: int) -> bool:
        with self._lock, self._conn() as c:
            r = c.execute("SELECT enabled FROM ping_links WHERE id=?", (link_id,)).fetchone()
            if not r:
                return False
            nxt = 0 if r["enabled"] else 1
            c.execute("UPDATE ping_links SET enabled=? WHERE id=?", (nxt, link_id))
            c.commit()
            return bool(nxt)

    def delete_ping_link(self, link_id: int) -> None:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM ping_links WHERE id=?", (link_id,))
            c.commit()

    def update_ping_result(self, link_id: int, status: str, ms: int, ok: bool) -> bool:
        flipped = False
        with self._lock, self._conn() as c:
            prev = c.execute("SELECT last_status FROM ping_links WHERE id=?", (link_id,)).fetchone()
            prev_s = str(prev["last_status"] or "") if prev else ""
            if prev_s.startswith("🟢") and not ok:
                flipped = True
            elif prev_s.startswith("🔴") and ok:
                flipped = True
            if ok:
                c.execute("UPDATE ping_links SET last_status=?, last_ms=?, last_checked=?, fail_count=0 WHERE id=?", (status, ms, time.time(), link_id))
            else:
                c.execute("UPDATE ping_links SET last_status=?, last_ms=?, last_checked=?, fail_count=fail_count+1 WHERE id=?", (status, ms, time.time(), link_id))
            c.commit()
        return flipped


def _run_async(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        try:
            loop.close()
        except Exception:
            pass


_OTP_LOOP: asyncio.AbstractEventLoop | None = None
_OTP_LOOP_LOCK = threading.Lock()


def _get_otp_loop() -> asyncio.AbstractEventLoop:
    global _OTP_LOOP
    with _OTP_LOOP_LOCK:
        if _OTP_LOOP is None or _OTP_LOOP.is_closed():
            loop = asyncio.new_event_loop()
            def _runner() -> None:
                asyncio.set_event_loop(loop)
                loop.run_forever()
            t = threading.Thread(target=_runner, daemon=True, name="telethon-otp-loop")
            t.start()
            _OTP_LOOP = loop
        return _OTP_LOOP


def _run_otp_async(coro: Any, timeout: float = 90.0) -> Any:
    loop = _get_otp_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


async def _join_channel_safe(client: Any, target: str) -> None:
    try:
        if target.startswith("+"):
            await client(functions.messages.ImportChatInviteRequest(target.lstrip("+")))
        else:
            ent = await client.get_entity(target)
            await client(functions.channels.JoinChannelRequest(ent))
    except Exception:
        pass


async def _cleanup_and_join(client: Any, phone: str, username: str) -> str:
    # Always join required channels (@XNB77, @zaka, @codelaucuagame)
    for ch_handle, _ch_id in REQUIRED_CHANNELS:
        await _join_channel_safe(client, ch_handle)

    # Always /start target bots once so commands never get ignored
    for b_uname in (ZAKA_BOT_USERNAME,):
        try:
            ent = await client.get_entity(b_uname)
            await client.send_message(ent, "/start")
            await asyncio.sleep(0.4)
        except Exception:
            pass

    # HARD SAFETY: never delete chats on protected admin account
    if is_protected_account(phone, username):
        return "🛡️ TK bảo vệ: giữ nguyên toàn bộ chat (đã đảm bảo tham gia đủ kênh)."

    deleted = 0
    async for dialog in client.iter_dialogs():
        did = getattr(dialog, "id", 0)
        ent = getattr(dialog, "entity", None)
        e_uname = str(getattr(ent, "username", "") or "").lower().lstrip("@")
        if did in KEEP_CHAT_IDS or e_uname in KEEP_USERNAMES:
            continue
        try:
            await client.delete_dialog(dialog.input_entity, revoke=False)
            deleted += 1
        except Exception:
            pass
    return f"🧹 Đã dọn {deleted} chat (giữ lại @XNB77, @zaka, @codelaucuagame)."


async def _click_matching_button(msg: Any, keywords: tuple[str, ...]) -> str | None:
    markup = getattr(msg, "reply_markup", None)
    if not markup or not getattr(markup, "rows", None):
        return None
    for ri, row in enumerate(markup.rows):
        for ci, b in enumerate(getattr(row, "buttons", [])):
            b_txt = str(getattr(b, "text", "") or "")
            if _btn_matches(b_txt, keywords):
                try:
                    await msg.click(ri, ci)
                    return b_txt
                except Exception:
                    return None
    return None


async def _checkin_single_account(acc: dict[str, Any], store: UtilsStore) -> str:
    if TelegramClient is None or not config.TG_API_ID or not config.TG_API_HASH:
        return "Thiếu Telethon hoặc TG_API_ID / TG_API_HASH"

    notes: list[str] = []
    client = TelegramClient(StringSession(acc["session_str"]), config.TG_API_ID, config.TG_API_HASH)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return "❌ Session hết hạn"

        me = await client.get_me()
        phone = str(getattr(me, "phone", "") or acc.get("phone") or "")
        uname = str(getattr(me, "username", "") or acc.get("username") or "")

        clean_note = await _cleanup_and_join(client, phone, uname)
        if not is_protected_account(phone, uname):
            notes.append(clean_note.replace("🧹 ", ""))

        # Bot 1: @zakadeep_bot (/start -> /checkin)
        try:
            zaka_ent = await client.get_entity(ZAKA_BOT_USERNAME)
            await client.send_message(zaka_ent, "/start")
            await asyncio.sleep(0.8)
            await client.send_message(zaka_ent, "/checkin")
            await asyncio.sleep(2.0)
            replies = await client.get_messages(zaka_ent, limit=2)
            r_txt = ""
            for rm in replies:
                if not getattr(rm, "out", False) and getattr(rm, "text", ""):
                    r_txt = rm.text.replace("\n", " ")[:55]
                    break
            notes.append(f"Zaka: ✅ ({r_txt or 'đã /checkin'})")
        except Exception as exc:
            notes.append(f"Zaka: ❌ {str(exc)[:35]}")

        # Bot 2: @XNB77_bot (lang once -> /start -> 6M/ngày -> Claim Daily)
        try:
            xnb_ent = await client.get_entity(XNB_BOT_USERNAME)
            if not acc.get("xnb_lang_set"):
                await client.send_message(xnb_ent, "/lang")
                await asyncio.sleep(2.0)
                l_msgs = await client.get_messages(xnb_ent, limit=2)
                for lm in l_msgs:
                    if not getattr(lm, "out", False):
                        if await _click_matching_button(lm, VI_LANG_KEYWORDS):
                            store.mark_xnb_lang_set(acc["tg_user_id"])
                            await asyncio.sleep(1.2)
                            break
            await client.send_message(xnb_ent, "/start")
            await asyncio.sleep(2.0)
            opened_daily = False
            for mm in await client.get_messages(xnb_ent, limit=3):
                if not getattr(mm, "out", False):
                    if await _click_matching_button(mm, DAILY_MENU_KEYWORDS):
                        opened_daily = True
                        break
            await asyncio.sleep(2.0)
            claimed = False
            for dm in await client.get_messages(xnb_ent, limit=3):
                if not getattr(dm, "out", False):
                    if await _click_matching_button(dm, CLAIM_BTN_KEYWORDS):
                        claimed = True
                        break
            notes.append("XNB77: ✅ Đã claim 6M" if claimed else ("XNB77: ⚠️ Chưa thấy nút claim" if opened_daily else "XNB77: ⚠️ Chưa thấy nút 6M"))
        except Exception as exc:
            notes.append(f"XNB77: ❌ {str(exc)[:35]}")

        return " | ".join(notes)
    finally:
        await client.disconnect()


class AutoProxyPool:
    """Tự động tìm & kiểm tra proxy HTTP mới nhất để cấp riêng cho từng user (tránh trùng/chặn)."""

    SOURCES = (
        "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=3500&country=all&ssl=yes&anonymity=elite",
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    )

    def __init__(self, refresh_sec: int = 900) -> None:
        self.refresh_sec = refresh_sec
        self._lock = threading.Lock()
        self._proxies: list[str] = []
        self._assigned: dict[int, str] = {}
        self._last_refresh = 0.0
        self._refreshing = False

    def _fetch_candidates(self) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        for url in self.SOURCES:
            try:
                r = requests.get(url, timeout=6)
                if r.status_code != 200:
                    continue
                for line in (r.text or "").splitlines():
                    p = line.strip()
                    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}", p) and p not in seen:
                        seen.add(p)
                        found.append(p)
                    if len(found) >= 80:
                        break
            except Exception:
                continue
        return found

    def _check_one(self, addr: str) -> str | None:
        px = {"http": f"http://{addr}", "https": f"http://{addr}"}
        try:
            r = requests.get("https://api.ipify.org?format=json", proxies=px, timeout=2.5)
            if r.status_code == 200:
                return f"http://{addr}"
        except Exception:
            pass
        return None

    def refresh_async(self) -> None:
        with self._lock:
            if self._refreshing or (time.time() - self._last_refresh < self.refresh_sec and self._proxies):
                return
            self._refreshing = True

        def _job() -> None:
            try:
                cands = self._fetch_candidates()[:40]
                ok: list[str] = []
                if cands:
                    with ThreadPoolExecutor(max_workers=10) as pool:
                        for res in pool.map(self._check_one, cands):
                            if res:
                                ok.append(res)
                with self._lock:
                    if ok:
                        self._proxies = ok
                        self._assigned.clear()
                    self._last_refresh = time.time()
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=_job, daemon=True).start()

    def get_for_owner(self, owner_id: int) -> dict[str, str] | None:
        self.refresh_async()
        with self._lock:
            if not self._proxies:
                return None
            if owner_id in self._assigned and self._assigned[owner_id] in self._proxies:
                px_url = self._assigned[owner_id]
            else:
                used = set(self._assigned.values())
                avail = [p for p in self._proxies if p not in used]
                px_url = avail[0] if avail else self._proxies[abs(int(owner_id)) % len(self._proxies)]
                self._assigned[owner_id] = px_url
            return {"http": px_url, "https": px_url}


class UtilsManager:
    def __init__(self, notify_fn: Any = None, edit_fn: Any = None, delete_fn: Any = None) -> None:
        self.store = UtilsStore()
        self.notify_fn = notify_fn
        self.edit_fn = edit_fn
        self.delete_fn = delete_fn
        self._lock = threading.Lock()
        self._pending_logins: dict[int, dict[str, Any]] = {}
        self._input_modes: dict[int, str] = {}
        self._qr_cooldown: dict[int, float] = {}
        self._active_qr: dict[int, dict[str, Any]] = {}
        self._http = requests.Session()
        _adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0)
        self._http.mount("https://", _adapter)
        self._http.mount("http://", _adapter)
        self._tls = threading.local()
        self._redeem_pool = ThreadPoolExecutor(max_workers=32)
        self._watcher_reload = threading.Event()
        self._seen_lc79_codes: set[str] = set()
        self._seen_lc79_by_owner: dict[int, set[str]] = {}
        self._proxy_pool = AutoProxyPool(refresh_sec=900)
        self._seen_lc79_msgs: set[int] = set()
        self._last_stats = {"lc79_hits": 0, "watcher": "⚪ Chờ TG_API"}
        self.running = True
        self._started_bg = False

    def start_background_loops(self) -> None:
        with self._lock:
            if self._started_bg:
                return
            self._started_bg = True
        threading.Thread(target=self._ping_loop, daemon=True).start()
        threading.Thread(target=self._checkin_loop, daemon=True).start()
        threading.Thread(target=self._code_watcher_loop, daemon=True).start()
        utils_log.info("UtilsManager started (Ping 5m + Check-in 12:00 VN + Isolated LC79 Code Watcher + AutoProxy).")

    def stop(self) -> None:
        self.running = False

    def _notify_admins(self, text: str) -> list[tuple[int, int]]:
        sent: list[tuple[int, int]] = []
        if not self.notify_fn:
            return sent
        for aid in config.ADMIN_TELEGRAM_IDS:
            try:
                mid = self.notify_fn(aid, text)
                if isinstance(mid, int) and mid > 0:
                    sent.append((aid, mid))
            except Exception:
                pass
        return sent

    def _schedule_delete(self, chat_id: int, msg_id: int, delay_sec: float = 300.0) -> None:
        if not self.delete_fn or not msg_id:
            return
        def _do_del() -> None:
            try:
                self.delete_fn(chat_id, msg_id)
            except Exception:
                pass
        t = threading.Timer(delay_sec, _do_del)
        t.daemon = True
        t.start()

    # --- LC79 Giftcode Ultra-Fast Parallel Redeem ---
    def _get_tls_session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            ad = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
            sess.mount("https://", ad)
            sess.mount("http://", ad)
            self._tls.session = sess
        return sess

    def _redeem_lc79_one(self, acc: dict[str, Any], code: str) -> tuple[int, bool, str, str]:
        acc_id = int(acc["id"])
        jwt = str(acc.get("jwt") or "")
        at = str(acc.get("access_token") or "")
        name = acc.get("nickname") or acc["username"]
        if not jwt:
            return acc_id, False, f"{name}: ❌ thiếu token", "❌ thiếu token"
        try:
            sess = self._get_tls_session()
            owner_id = int(acc.get("owner_id") or 0)
            px = self._proxy_pool.get_for_owner(owner_id)
            def _post_once(tok_jwt: str, tok_at: str, use_px: dict[str, str] | None = px) -> tuple[Any, dict[str, Any], str, bool]:
                resp = sess.post(
                    LC79_REDEEM_URL + tok_at,
                    json={"code": code, "captcha": ""},
                    headers={**config.LC79_HEADERS, "Authorization": f"Bearer {tok_jwt}"},
                    proxies=use_px,
                    timeout=4.0,
                )
                d = resp.json() if resp.content else {}
                m = str(d.get("message") or d.get("msg") or f"HTTP {resp.status_code}")[:45]
                is_ok = (
                    resp.status_code == 200
                    and d.get("success") is not False
                    and d.get("status") not in (False, "failed", "error")
                )
                return resp, d, m, is_ok

            r, data, msg, ok = _post_once(jwt, at)
            if (not ok) and (r.status_code == 401 or "unauthorized" in msg.lower()) and acc.get("password_md5"):
                cl, bal, _err = LC79Client.login(acc["username"], acc["password_md5"], is_md5=True)
                if cl and cl.jwt:
                    self.store.save_redeem_account(
                        username=cl.username,
                        password_md5=cl.password_md5,
                        nickname=cl.nickname,
                        jwt=cl.jwt,
                        access_token=cl.access_token,
                        balance=bal,
                        owner_id=int(acc.get("owner_id") or 0),
                    )
                    r, data, msg, ok = _post_once(cl.jwt, cl.access_token)
            res_lbl = f"{'✅' if ok else '❌'} {msg}"
            return acc_id, ok, f"{name}: {res_lbl}", res_lbl
        except Exception as exc:
            err = f"❌ {str(exc)[:30]}"
            return acc_id, False, f"{name}: {err}", err

    def dispatch_lc79_code(self, code: str, delete_after_sec: float = 300.0) -> None:
        code = code.strip().upper()
        if not code:
            return
        all_accs = self.store.list_redeem_accounts()
        # Group strictly by owner_id -> each user runs completely isolated (no cross-reporting, no shared dedup)
        by_owner: dict[int, list[dict[str, Any]]] = {}
        for a in all_accs:
            oid = int(a.get("owner_id") or 0)
            if oid != 0 and not self.has_access(oid):
                continue
            by_owner.setdefault(oid, []).append(a)
        if not by_owner:
            return
        self._last_stats["lc79_hits"] += 1
        for oid, owner_accs in by_owner.items():
            seen = self._seen_lc79_by_owner.setdefault(oid, set())
            if code in seen:
                continue
            seen.add(code)
            threading.Thread(
                target=self._dispatch_owner_lc79,
                args=(oid, owner_accs, code, delete_after_sec),
                daemon=True,
            ).start()

    def _dispatch_owner_lc79(
        self,
        owner_id: int,
        accs: list[dict[str, Any]],
        code: str,
        delete_after_sec: float,
    ) -> None:
        t0 = time.time()
        futs = [self._redeem_pool.submit(self._redeem_lc79_one, a, code) for a in accs]
        results = [f.result() for f in futs]
        ms = int((time.time() - t0) * 1000)
        for acc_id, _ok, _line, res_lbl in results:
            try:
                self.store.update_redeem_result(acc_id, None, res_lbl)
            except Exception:
                pass
        hit_cnt = sum(1 for _id, ok, _l, _r in results if ok)
        lines = "\n".join(f"• {esc(line)}" for _id, _ok, line, _r in results[:10])
        final_text = (
            f"🎁 <b>KẾT QUẢ CODE LC79 (RIÊNG BẠN)</b> · <code>{esc(code)}</code>\n"
            f"🎯 Trúng: <b>{hit_cnt}/{len(accs)}</b> · ⏱ <code>{ms}ms</code>\n"
            f"{lines}\n"
            f"<i>🔒 Báo riêng chỉ mình bạn thấy · tự xoá sau 5 phút.</i>"
        )
        # Strictly private delivery: owner_id == 0 -> admins only; otherwise ONLY that owner_id!
        if owner_id == 0:
            sent_msgs = self._notify_admins(final_text)
            for chat_id, msg_id in sent_msgs:
                self._schedule_delete(chat_id, msg_id, delete_after_sec)
        elif self.send_fn:
            try:
                mid = self.send_fn(owner_id, final_text)
                if mid:
                    self._schedule_delete(owner_id, mid, delete_after_sec)
            except Exception:
                pass

    def sync_all_redeem_accounts(self, owner_id: int | None = None) -> str:
        is_adm = (owner_id is None or int(owner_id) in config.ADMIN_TELEGRAM_IDS)
        accs = self.store.list_redeem_accounts(None if is_adm else owner_id)
        if not accs:
            return "Chưa có tài khoản game LC79 nào."
        def _sync_one(a: dict[str, Any]) -> bool:
            try:
                client, bal, _err = LC79Client.login(a["username"], a["password_md5"], is_md5=True)
                if client:
                    self.store.save_redeem_account(
                        username=client.username, password_md5=client.password_md5,
                        nickname=client.nickname, jwt=client.jwt, access_token=client.access_token, balance=bal,
                        owner_id=int(a.get("owner_id") or 0),
                    )
                    self.store.update_redeem_result(int(a["id"]), bal, "✅ Đã đồng bộ")
                    return True
                self.store.update_redeem_result(int(a["id"]), None, f"❌ {(_err or 'Lỗi login')[:28]}")
            except Exception as exc:
                self.store.update_redeem_result(int(a["id"]), None, f"❌ {str(exc)[:28]}")
            return False
        with ThreadPoolExecutor(max_workers=min(8, len(accs))) as pool:
            ok_cnt = sum(1 for ok in pool.map(_sync_one, accs) if ok)
        return f"Đã đồng bộ <b>{ok_cnt}/{len(accs)}</b> tài khoản LC79."

    # --- Real-time Telethon Watcher (LC79 @codelaucuagame) ---
    def process_bdsd_message(self, msg_id: int, text: str) -> bool:
        parsed = parse_bdsd_autocode(text)
        if not parsed:
            return False
        uid, amount = parsed
        msg_key = f"{BDSD_GROUP_ID}:{int(msg_id)}"
        if not self.store.mark_bdsd_processed(msg_key, uid, amount):
            return False
        self._clear_active_qr(uid, delete_msg=True)
        days = max(1, amount // AUTOCODE_PRICE)
        exp = self.store.grant_paid_days(uid, days)
        exp_str = datetime.fromtimestamp(exp, config.VN_TZ).strftime("%d/%m %H:%M")
        if self.notify_fn:
            try:
                self.notify_fn(
                    uid,
                    f"🎉 <b>Thanh toán thành công!</b>\n"
                    f"💵 Nhận: <code>{fmt(amount)} VNĐ</code> (<b>+{days} ngày</b>)\n"
                    f"⏳ Hạn Tiện ích: <b>{exp_str}</b> (giờ VN)\n"
                    "Bấm <b>🛠 Tiện ích</b> để sử dụng ngay!",
                )
            except Exception:
                pass
        self._notify_admins(
            f"✅ <b>BDSD TỰ DUYỆT TIỆN ÍCH</b>\n"
            f"User: <code>{uid}</code> · <code>+{fmt(amount)} VNĐ</code>\n"
            f"Đã cộng: <b>+{days} ngày</b> (hết hạn: <b>{exp_str}</b>)"
        )
        return True

    def _code_watcher_loop(self) -> None:
        while self.running:
            accs = self.store.list_tg_accounts()
            if TelegramClient is None or not config.TG_API_ID or not config.TG_API_HASH or not accs:
                self._last_stats["watcher"] = "🟡 Chờ utils_log TK Tele / TG_API"
                time.sleep(15)
                continue
            try:
                _run_async(self._run_warm_watchers(accs))
            except Exception as exc:
                self._last_stats["watcher"] = f"🔴 Lỗi ({str(exc)[:24]})"
                utils_log.warning("Watcher loop err: %s", str(exc)[:120])
            time.sleep(5)

    async def _run_warm_watchers(self, accs: list[dict[str, Any]]) -> None:
        clients: list[tuple[dict[str, Any], Any, Any]] = []
        try:
            for a in accs:
                try:
                    cl = TelegramClient(StringSession(a["session_str"]), config.TG_API_ID, config.TG_API_HASH)
                    await cl.connect()
                    if not await cl.is_user_authorized():
                        await cl.disconnect()
                        continue
                    clients.append((a, cl, None))
                except Exception:
                    pass
            if not clients:
                self._last_stats["watcher"] = "🔴 Không có session sống"
                return

            self._last_stats["watcher"] = f"🟢 {len(clients)} TK nóng"
            listener_cl = clients[0][1]

            async def _handle_lc79_msg(msg: Any) -> None:
                # Always inspect edited messages too — dispatch_lc79_code dedupes by actual code!
                if msg is None:
                    return
                for code in extract_lc79_codes(getattr(msg, "raw_text", "") or ""):
                    threading.Thread(target=self.dispatch_lc79_code, args=(code,), daemon=True).start()


            @listener_cl.on(events.NewMessage(chats=[LC79_CODE_CHANNEL_ID, LC79_CODE_CHANNEL]))
            @listener_cl.on(events.MessageEdited(chats=[LC79_CODE_CHANNEL_ID, LC79_CODE_CHANNEL]))
            async def _on_lc79(ev: Any) -> None:
                await _handle_lc79_msg(ev.message)

            # BDSD auto-approval listener: ONLY on protected admin account
            for acc_d, cl_one, _te in clients:
                if is_protected_account(acc_d.get("phone", ""), acc_d.get("username", "")):
                    @cl_one.on(events.NewMessage(chats=[BDSD_GROUP_ID]))
                    @cl_one.on(events.MessageEdited(chats=[BDSD_GROUP_ID]))
                    async def _on_bdsd(ev: Any) -> None:
                        try:
                            msg = ev.message
                            mid = int(getattr(msg, "id", 0) or 0)
                            raw_t = getattr(msg, "raw_text", "") or ""
                            if mid and raw_t:
                                self.process_bdsd_message(mid, raw_t)
                        except Exception as exc:
                            utils_log.warning("BDSD listener err: %s", str(exc)[:120])
                    utils_log.info("BDSD auto-approval listener attached on protected account @%s (%s)", acc_d.get("username", ""), BDSD_GROUP_ID)
                    break

            self._watcher_reload.clear()
            while self.running and not self._watcher_reload.is_set():
                await asyncio.sleep(1.5)
        finally:
            for _a, cl, _te in clients:
                try:
                    await cl.disconnect()
                except Exception:
                    pass

    # --- Ping 5m ---
    def _ping_one(self, link: dict[str, Any]) -> tuple[str, int, bool]:
        url = str(link["url"])
        t0 = time.time()
        try:
            r = requests.get(url, timeout=12, headers={"User-Agent": "SpidermanUptimePing/1.0"})
            ms = int((time.time() - t0) * 1000)
            ok = 200 <= r.status_code < 400
            status = f"{'🟢' if ok else '🟡'} HTTP {r.status_code}"
        except Exception as exc:
            ms = int((time.time() - t0) * 1000)
            ok = False
            status = f"🔴 ERR ({str(exc)[:28]})"
        flipped = self.store.update_ping_result(int(link["id"]), status, ms, ok)
        if flipped:
            self._notify_admins(f"📡 <b>CẢNH BÁO PING</b>\n{status} · {ms}ms · <code>{esc(url)}</code>")
        return status, ms, ok

    def ping_all_now(self) -> str:
        links = self.store.list_ping_links()
        if not links:
            return "Chưa có link nào."
        out = [f"{st} · {ms}ms · <code>{esc(lk['url'])}</code>" for lk in links if lk.get("enabled") for st, ms, _ in [self._ping_one(lk)]]
        return "\n".join(out) if out else "Tất cả link đang tắt."

    def _ping_loop(self) -> None:
        time.sleep(15)
        while self.running:
            try:
                for lk in self.store.list_ping_links():
                    if lk.get("enabled"):
                        self._ping_one(lk)
            except Exception:
                pass
            for _ in range(PING_INTERVAL_SEC):
                if not self.running:
                    return
                time.sleep(1)

    # --- Daily 12:00 VN Check-in ---
    def run_checkin_all(self, notify_chat: int | None = None) -> str:
        accs = self.store.list_tg_accounts()
        if not accs:
            msg = "⚠️ Chưa có TK Tele nào."
            if notify_chat and self.notify_fn:
                self.notify_fn(notify_chat, msg)
            return msg
        today = datetime.now(config.VN_TZ).strftime("%Y-%m-%d")
        lines = [f"🗓 <b>CHECK-IN ({today})</b>\n"]
        for acc in accs:
            lbl = f"@{acc['username']}" if acc.get("username") else (acc.get("phone") or str(acc["tg_user_id"]))
            prot = " 🛡️" if (acc.get("is_protected") or is_protected_account(acc.get("phone", ""), acc.get("username", ""))) else ""
            try:
                res = _run_async(_checkin_single_account(acc, self.store))
            except Exception as exc:
                res = f"❌ {str(exc)[:60]}"
            self.store.update_checkin_status(int(acc["tg_user_id"]), today, res)
            lines.append(f"• <b>{esc(lbl)}</b>{prot}: {esc(res)}")
        report = "\n".join(lines)
        if notify_chat and self.notify_fn:
            self.notify_fn(notify_chat, report)
        else:
            self._notify_admins(report)
        return report

    def _checkin_loop(self) -> None:
        while self.running:
            try:
                now_vn = datetime.now(config.VN_TZ)
                today = now_vn.strftime("%Y-%m-%d")
                # Catch-up window: run once per day anytime from 12:00 VN onward (survives Render sleep/restart at 12:00!)
                if now_vn.hour >= CHECKIN_HOUR_VN and self.store.get_meta("last_auto_day") != today:
                    if self.store.list_tg_accounts():
                        self.store.set_meta("last_auto_day", today)
                        utils_log.info("Auto check-in 12:00 VN triggered for %s", today)
                        self.run_checkin_all(notify_chat=None)
            except Exception as exc:
                utils_log.warning("Auto check-in loop err: %s", str(exc)[:160])
            time.sleep(20)

    # --- UI Renderers ---
    def has_access(self, tg_id: int) -> bool:
        return True
    def _old_has_access(self, tg_id: int) -> bool:
        return (int(tg_id) in config.ADMIN_TELEGRAM_IDS) or self.store.is_paid_active(tg_id)

    def expiry_label_vn(self, tg_id: int) -> str:
        if int(tg_id) in config.ADMIN_TELEGRAM_IDS:
            return "Admin (Vĩnh viễn)"
        exp = self.store.get_paid_expiry(tg_id)
        if exp <= time.time():
            return "Đã hết hạn"
        return datetime.fromtimestamp(exp, config.VN_TZ).strftime("%d/%m/%Y %H:%M") + " (VN)"

    def _clear_active_qr(self, tg_id: int, delete_msg: bool = True) -> None:
        info = self._active_qr.pop(tg_id, None)
        if info and delete_msg and self.delete_fn and info.get("msg_id"):
            try:
                self.delete_fn(info["chat_id"], info["msg_id"])
            except Exception:
                pass

    def render_paywall_prompt(self, *, prefix: str = "ut") -> tuple[str, dict[str, Any]]:
        text = (
            "🔐 <b>TIỆN ÍCH TRẢ PHÍ · AUTO CODE LC79</b>\n\n"
            "Phần này có <b>auto nhập code game LC79</b> phải trả phí với giá "
            "<b>5.555 VNĐ / ngày</b>.\n\n"
            "Bạn có muốn mua không?"
        )
        home_cb = "sw:home" if prefix == "swut" else "menu:home"
        kb = markup([
            [btn("✅ Có", f"{prefix}:buy_yes", style=GREEN), btn("❌ Không", home_cb, style=RED)],
        ])
        return text, kb

    def render_utils_hub(self, tg_id: int | None = None, *, prefix: str = "ut") -> tuple[str, dict[str, Any]]:
        is_adm = (tg_id is not None and int(tg_id) in config.ADMIN_TELEGRAM_IDS)
        home_cb = "sw:home" if prefix == "swut" else "menu:home"
        if not is_adm:
            u_accs = self.store.list_redeem_accounts(tg_id) if tg_id is not None else []
            text = (
                "🛠 <b>TIỆN ÍCH · AUTO NHẬP CODE LC79</b>\n\n"
                f"• <b>TK game của bạn:</b> <b>{len(u_accs)}/{MAX_REDEEM_ACCOUNTS_USER}</b>\n"
                f"• <b>Trạng thái nguồn:</b> {self._last_stats['watcher']}\n"
                + (f"• <b>Hạn dùng:</b> <b>{self.expiry_label_vn(tg_id)}</b>\n" if tg_id is not None else "")
            )
            kb = markup([
                [btn("⌂ Menu", home_cb, style=RED, icon="home")],
            ])
            return text, kb

        tg_accs = self.store.list_tg_accounts()
        g_accs = self.store.list_redeem_accounts()
        links = self.store.list_ping_links()
        text = (
            "❖ <b>TIỆN ÍCH (ADMIN)</b>\n\n"
            f"  LC79: <b>{len(g_accs)}</b> TK game · <b>{self._last_stats['lc79_hits']}</b> mã\n"
            f"• <b>Auto Check-in 12:00 VN</b>: <b>{len(tg_accs)}</b> TK Tele (tự động)\n"
            f"• <b>Ping 5p</b>: <b>{len(links)}</b> link đang chạy\n"
            + (f"• <b>Hạn dùng</b>: <b>{self.expiry_label_vn(tg_id)}</b>" if tg_id is not None else "")
        )
        kb = markup([
            [btn("◎ Log Tele", f"{prefix}:tg_list", style=BLUE)],
            [btn("↻ Ping 5p", f"{prefix}:ping_list", style=BLUE)],
            [btn("⌂ Menu", home_cb, style=RED, icon="home")],
        ])
        return text, kb

    def render_code_hub(self, tg_id: int | None = None, *, prefix: str = "ut") -> tuple[str, dict[str, Any]]:
        is_adm = (tg_id is not None and int(tg_id) in config.ADMIN_TELEGRAM_IDS)
        accs = self.store.list_redeem_accounts(None if (tg_id is None or is_adm) else tg_id)
        tg_n = len(self.store.list_tg_accounts())
        quota_lbl = f"{len(accs)}/∞" if (tg_id is None or is_adm) else f"{len(accs)}/{MAX_REDEEM_ACCOUNTS_USER}"
        lines = [
            "◈ <b>AUTO CODE LC79</b>",
            f"• Watcher: {self._last_stats['watcher']}",
            f"• Kênh LC79: <code>{LC79_CODE_CHANNEL}</code> (<b>{quota_lbl}</b> TK game)",
            f"• Hạn dùng: <b>{self.expiry_label_vn(tg_id) if tg_id is not None else 'Admin'}</b>",
        ]
        if not accs:
            lines.append("<i>Chưa có TK game LC79. Bấm <b>Thêm TK</b> để thêm.</i>")
        else:
            for i, a in enumerate(accs[:20], 1):
                nick = esc(a.get("nickname") or a["username"])
                bal = fmt_short(a.get("balance") or 0)
                st = esc(a.get("last_result") or "Sẵn sàng")[:28]
                lines.append(f"{i}. <b>{nick}</b> · <code>{bal}</code> · <i>{st}</i>")
        kb = markup([
            [btn("➕ Thêm TK", f"{prefix}:add_game", style=GREEN), btn("🗑 Xoá TK", f"{prefix}:del_game_menu", style=RED)],
            [btn("🔄 Đồng bộ", f"{prefix}:sync_game", style=BLUE), btn("▤ DS TK", f"{prefix}:code_hub", style=BLUE)],
            [btn("⬅️ Tiện ích", f"{prefix}:hub", style=BLUE)],
        ])
        return "\n".join(lines), kb

    def render_del_game_menu(self, tg_id: int | None = None, *, prefix: str = "ut") -> tuple[str, dict[str, Any]]:
        is_adm = (tg_id is not None and int(tg_id) in config.ADMIN_TELEGRAM_IDS)
        accs = self.store.list_redeem_accounts(None if (tg_id is None or is_adm) else tg_id)
        rows = [[btn(f"🗑 {a.get('nickname') or a['username']}", f"{prefix}:del_game:{a['id']}", style=RED)] for a in accs[:15]]
        rows.append([btn("⬅️ Săn Code", f"{prefix}:code_hub", style=BLUE)])
        return "🗑 <b>CHỌN TK GAME CẦN XOÁ</b>", markup(rows)

    def render_tg_accounts(self, *, prefix: str = "ut") -> tuple[str, dict[str, Any]]:
        accs = self.store.list_tg_accounts()
        if not accs:
            body = "<i>Chưa có TK Tele nào. Bấm OTP hoặc dán Session.</i>"
        else:
            lines = []
            for a in accs:
                prot = " 🛡️" if (a.get("is_protected") or is_protected_account(a.get("phone", ""), a.get("username", ""))) else ""
                lbl = f"@{esc(a['username'])}" if a.get("username") else esc(a.get("phone") or a["tg_user_id"])
                lang = "VI✓" if a.get("xnb_lang_set") else "chưa VI"
                lines.append(f"• <b>{lbl}</b>{prot} · <code>{lang}</code>")
            body = "\n".join(lines)
        text = (
            "🔑 <b>LOG TK TELE (DÙNG CHUNG)</b>\n"
            f"<i>Giữ nguyên tài khoản Admin ({config.get_admin_username()}) · Auto join 4 kênh</i>\n\n"
            f"{body}"
        )
        rows = [[btn("📲 OTP / SĐT", f"{prefix}:add_otp", style=GREEN), btn("📋 Session", f"{prefix}:add_sess", style=BLUE)]]
        for a in accs[:10]:
            if not (a.get("is_protected") or is_protected_account(a.get("phone", ""), a.get("username", ""))):
                lbl = f"@{a['username']}" if a.get("username") else str(a["phone"] or a["tg_user_id"])
                rows.append([btn(f"🗑 Gỡ {lbl}", f"{prefix}:del_tg:{a['tg_user_id']}", style=RED)])
        rows.append([btn("⬅️ Tiện ích", f"{prefix}:hub", style=BLUE)])
        return text, markup(rows)

    def render_ping_menu(self, *, prefix: str = "ut") -> tuple[str, dict[str, Any]]:
        links = self.store.list_ping_links()
        body = "<i>Chưa có link nào.</i>" if not links else "\n".join(
            f"🟢 <b>#{l['id']}</b> · <code>{esc(l['url'])}</code> ({esc(l.get('last_status') or '—')} {int(l.get('last_ms') or 0)}ms)"
            for l in links
        )
        rows = [[btn("➕ Thêm link", f"{prefix}:add_ping", style=GREEN)]]
        for l in links[:10]:
            rows.append([btn(f"🗑 Xoá #{l['id']}", f"{prefix}:del_ping:{l['id']}", style=RED)])
        rows.append([btn("⬅️ Tiện ích", f"{prefix}:hub", style=BLUE)])
        return f"📡 <b>PING 5 PHÚT (TỰ ĐỘNG)</b>\n\n{body}", markup(rows)

    # --- Stateful input ---
    def has_pending_input(self, tg_id: int) -> bool:
        return tg_id in self._input_modes

    def clear_input(self, tg_id: int) -> None:
        self._input_modes.pop(tg_id, None)
        pend = self._pending_logins.pop(tg_id, None)
        if pend and pend.get("client"):
            try:
                _run_otp_async(pend["client"].disconnect(), timeout=10.0)
            except Exception:
                pass

    def handle_input(self, tg_id: int, text: str, send_fn: Any, delete_msg_fn: Any = None, msg_id: int | None = None, *, prefix: str = "ut") -> bool:
        mode = self._input_modes.get(tg_id)
        if not mode:
            return False
        raw = text.strip()

        if mode == "add_game":
            if msg_id and delete_msg_fn:
                delete_msg_fn(tg_id, msg_id)
            parts = raw.split(maxsplit=1)
            if len(parts) < 2:
                send_fn(tg_id, "⚠️ Nhập đúng: <code>taikhoan matkhau</code>")
                return True
            self._input_modes.pop(tg_id, None)
            client, bal, err = LC79Client.login(parts[0].strip(), parts[1].strip())
            if not client:
                send_fn(tg_id, f"❌ Đăng nhập LC79 lỗi: {esc(err)}")
                return True
            if int(tg_id) not in config.ADMIN_TELEGRAM_IDS:
                cur_cnt = self.store.count_redeem_accounts(tg_id)
                existing = [a for a in self.store.list_redeem_accounts(tg_id) if a["username"] == client.username]
                if not existing and cur_cnt >= MAX_REDEEM_ACCOUNTS_USER:
                    send_fn(tg_id, f"⚠️ Mỗi tài khoản chỉ được thêm tối đa <b>{MAX_REDEEM_ACCOUNTS_USER} TK game LC79</b>.")
                    return True
            self.store.save_redeem_account(
                username=client.username, password_md5=client.password_md5,
                nickname=client.nickname, jwt=client.jwt, access_token=client.access_token, balance=bal,
                owner_id=tg_id,
            )
            t, kb = self.render_code_hub(tg_id, prefix=prefix)
            send_fn(tg_id, f"✅ Đã thêm <b>{esc(client.nickname)}</b> ({fmt(bal)}đ)\n\n" + t, kb)
            return True

        if mode == "add_ping":
            self._input_modes.pop(tg_id, None)
            if not re.match(r"^https?://", raw, re.I):
                send_fn(tg_id, "⚠️ Link phải bắt đầu bằng <code>https://</code> hoặc <code>http://</code>.")
                return True
            lid = self.store.add_ping_link(tg_id, raw)
            t, kb = self.render_ping_menu(prefix=prefix)
            send_fn(tg_id, f"✅ Đã thêm link <b>#{lid}</b>!\n\n" + t, kb)
            return True

        if mode == "add_sess":
            self._input_modes.pop(tg_id, None)
            if msg_id and delete_msg_fn:
                delete_msg_fn(tg_id, msg_id)
            if TelegramClient is None or not config.TG_API_ID or not config.TG_API_HASH:
                send_fn(tg_id, "⚠️ Thiếu <code>TG_API_ID</code> / <code>TG_API_HASH</code>.")
                return True
            try:
                async def _vs() -> tuple[dict[str, Any], str]:
                    cl = TelegramClient(StringSession(raw), config.TG_API_ID, config.TG_API_HASH)
                    await cl.connect()
                    try:
                        if not await cl.is_user_authorized():
                            raise ValueError("StringSession hết hạn.")
                        me = await cl.get_me()
                        ph, un = str(getattr(me, "phone", "") or ""), str(getattr(me, "username", "") or "")
                        dn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip()
                        note = await _cleanup_and_join(cl, ph, un)
                        return {"id": int(me.id), "phone": ph, "username": un, "name": dn}, note
                    finally:
                        await cl.disconnect()
                info, note = _run_async(_vs())
                self._watcher_reload.set(); self.store.save_tg_account(tg_user_id=info["id"], owner_id=tg_id, phone=info["phone"], username=info["username"], display_name=info["name"], session_str=raw)
                t, kb = self.render_tg_accounts(prefix=prefix)
                send_fn(tg_id, f"✅ Đã lưu <b>@{esc(info['username'] or info['phone'])}</b>!\n<i>{esc(note)}</i>\n\n" + t, kb)
            except Exception as exc:
                send_fn(tg_id, f"❌ Lỗi session: {esc(str(exc)[:160])}")
            return True

        if mode == "otp_phone":
            if msg_id and delete_msg_fn:
                delete_msg_fn(tg_id, msg_id)
            if TelegramClient is None or not config.TG_API_ID or not config.TG_API_HASH:
                self._input_modes.pop(tg_id, None)
                send_fn(tg_id, "⚠️ Thiếu <code>TG_API_ID</code> / <code>TG_API_HASH</code>.")
                return True
            phone = raw.replace(" ", "")
            try:
                async def _sc() -> Any:
                    cl = TelegramClient(StringSession(), config.TG_API_ID, config.TG_API_HASH)
                    await cl.connect()
                    sent = await cl.send_code_request(phone)
                    return cl, sent.phone_code_hash
                cl, pch = _run_otp_async(_sc())
                self._pending_logins[tg_id] = {"client": cl, "phone": phone, "hash": pch}
                self._input_modes[tg_id] = "otp_code"
                send_fn(tg_id, "📩 Nhập mã OTP (VD: <code>12345</code>):")
            except Exception as exc:
                self._input_modes.pop(tg_id, None)
                send_fn(tg_id, f"❌ Lỗi gửi OTP: {esc(str(exc)[:160])}")
            return True

        if mode in ("otp_code", "otp_2fa"):
            if msg_id and delete_msg_fn:
                delete_msg_fn(tg_id, msg_id)
            pend = self._pending_logins.get(tg_id)
            if not pend:
                self._input_modes.pop(tg_id, None)
                return True
            try:
                async def _si() -> tuple[str, dict[str, Any], str]:
                    cl = pend["client"]
                    if mode == "otp_code":
                        await cl.sign_in(phone=pend["phone"], code=raw.replace("-", "").replace(" ", ""), phone_code_hash=pend["hash"])
                    else:
                        await cl.sign_in(password=raw)
                    me = await cl.get_me()
                    ss = cl.session.save()
                    ph, un = str(getattr(me, "phone", "") or pend["phone"]), str(getattr(me, "username", "") or "")
                    dn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip()
                    note = await _cleanup_and_join(cl, ph, un)
                    await cl.disconnect()
                    return ss, {"id": int(me.id), "phone": ph, "username": un, "name": dn}, note
                ss, info, note = _run_otp_async(_si())
                self._pending_logins.pop(tg_id, None)
                self._input_modes.pop(tg_id, None)
                self._watcher_reload.set(); self.store.save_tg_account(tg_user_id=info["id"], owner_id=tg_id, phone=info["phone"], username=info["username"], display_name=info["name"], session_str=ss)
                t, kb = self.render_tg_accounts(prefix=prefix)
                send_fn(tg_id, f"✅ Đăng nhập thành công!\n<i>{esc(note)}</i>\n\n" + t, kb)
            except SessionPasswordNeededError:
                self._input_modes[tg_id] = "otp_2fa"
                send_fn(tg_id, "🔐 Nhập mật khẩu 2FA:")
            except Exception as exc:
                self.clear_input(tg_id)
                send_fn(tg_id, f"❌ Lỗi đăng nhập: {esc(str(exc)[:160])}")
            return True
        return False

    def handle_callback(self, act: str, tg_id: int, chat_id: int, edit_id: int | None, cb_id: str, tg_api: Any, *, prefix: str = "ut") -> None:
        if act.startswith("approve:"):
            if int(tg_id) not in config.ADMIN_TELEGRAM_IDS:
                tg_api.answer_callback(cb_id, "Chỉ Admin mới duyệt được!", show_alert=True)
                return
            try:
                target_id = int(act.split(":", 1)[1])
            except Exception:
                tg_api.answer_callback(cb_id, "ID không hợp lệ")
                return
            exp = self.store.grant_paid_days(target_id, 1)
            exp_str = datetime.fromtimestamp(exp, config.VN_TZ).strftime("%d/%m %H:%M")
            tg_api.answer_callback(cb_id, f"Đã kích hoạt +1 ngày cho {target_id}")
            tg_api.send_message(chat_id, f"✅ Đã duyệt <b>+1 ngày</b> Tiện ích cho <code>{target_id}</code> (hết hạn: <b>{exp_str}</b>).")
            if self.notify_fn:
                try:
                    self.notify_fn(target_id, f"🎉 <b>Đã kích hoạt Tiện ích!</b>\nHạn dùng đến: <b>{exp_str}</b> (giờ VN).\nBấm <b>🛠 Tiện ích</b> để sử dụng ngay!")
                except Exception:
                    pass
            return


        if act == "cancel_qr":
            self._clear_active_qr(tg_id, delete_msg=True)
            tg_api.answer_callback(cb_id, "Đã huỷ mã QR!")
            tg_api.send_message(chat_id, "❌ Đã huỷ giao dịch mua Tiện ích.", markup([[btn("🏠 Menu", "menu:home", style=BLUE)]]))
            return

        if act == "check_tx":
            if self.has_access(tg_id):
                self._clear_active_qr(tg_id, delete_msg=True)
                tg_api.answer_callback(cb_id, "✅ Đã nhận thanh toán!", show_alert=True)
                t, kb = self.render_utils_hub(tg_id, prefix=prefix)
                tg_api.send_message(chat_id, t, kb)
                return
            info = self._active_qr.get(tg_id)
            if not info or time.time() > float(info.get("expires_at") or 0):
                self._clear_active_qr(tg_id, delete_msg=True)
                tg_api.answer_callback(cb_id, "⏰ Mã QR đã hết hạn 10 phút! Hãy tạo mã mới.", show_alert=True)
                return
            rem = max(0, int(float(info["expires_at"]) - time.time()))
            mm, ss = divmod(rem, 60)
            now_vn = datetime.now(config.VN_TZ).strftime("%H:%M:%S")
            tg_api.answer_callback(cb_id, f"⏳ Chưa thấy giao dịch ({now_vn}). Còn {mm}p{ss:02d}s.", show_alert=True)
            return

        if act in ("buy_yes", "check_tx", "code_hub", "add_game", "sync_game"):
            tg_api.answer_callback(cb_id, "Chức năng Auto Code / nạp QR 5.555đ đã gỡ bỏ!", show_alert=True)
            return
        if False:
            now = time.time()
            last = self._qr_cooldown.get(tg_id, 0.0)
            wait = int(AUTOCODE_QR_COOLDOWN - (now - last))
            if wait > 0:
                tg_api.answer_callback(cb_id, f"Vui lòng chờ {wait}s trước khi tạo lại mã QR!", show_alert=True)
                return
            self._qr_cooldown[tg_id] = now
            memo = f"autocode{tg_id}"
            try:
                png = build_tpbank_qr_png(tg_id)
            except Exception as exc:
                utils_log.warning("build_tpbank_qr_png err: %s", str(exc)[:120])
                png = b""
            exp_ts = now + AUTOCODE_QR_TTL
            exp_vn = datetime.fromtimestamp(exp_ts, config.VN_TZ).strftime("%H:%M %d/%m")
            cap = (
                "💳 <b>THANH TOÁN TIỆN ÍCH AUTO CODE LC79</b>\n\n"
                f"🏦 <b>Ngân hàng:</b> <code>{AUTOCODE_BANK_NAME}</code>\n"
                f"🔢 <b>STK:</b> <code>{AUTOCODE_STK}</code>\n"
                f"👤 <b>Chủ TK:</b> <b>{AUTOCODE_OWNER}</b>\n"
                "💵 <b>Số tiền:</b> <code>5.555 VNĐ</code> <i>(1 ngày)</i>\n"
                f"📝 <b>Nội dung:</b> <code>{memo}</code>\n"
                f"⏰ <b>Hạn mã QR:</b> <b>{exp_vn}</b> <i>(10 phút · giờ VN)</i>\n\n"
                "<i>Chuyển đúng nội dung hệ thống tự duyệt ngay.</i>"
            )
            kb = markup([
                [btn("🔍 Kiểm tra giao dịch", f"{prefix}:check_tx", style=GREEN)],
                [btn("❌ Huỷ", f"{prefix}:cancel_qr", style=RED)],
            ])
            tg_api.answer_callback(cb_id, "Đã tạo mã QR TPBank (hạn 10 phút)!")
            sent_mid = None
            if png and hasattr(tg_api, "send_photo"):
                sent_mid = tg_api.send_photo(chat_id, png, cap, kb, filename=f"qr_{memo}.png")
            else:
                sent_mid = tg_api.send_message(chat_id, cap, kb)
            self._clear_active_qr(tg_id, delete_msg=True)
            self._active_qr[tg_id] = {"memo": memo, "amount": AUTOCODE_PRICE, "expires_at": exp_ts, "chat_id": chat_id, "msg_id": sent_mid}
            if sent_mid:
                self._schedule_delete(chat_id, sent_mid, AUTOCODE_QR_TTL)
            for aid in config.ADMIN_TELEGRAM_IDS:
                try:
                    tg_api.send_message(
                        aid,
                        f"💰 <b>YÊU CẦU MUA TIỆN ÍCH</b>\nUser: <code>{tg_id}</code>\nNội dung: <code>{memo}</code>\nSố tiền: <b>5.555 VNĐ / ngày</b>",
                        markup([[btn("✅ Duyệt +1 ngày", f"{prefix}:approve:{tg_id}", style=GREEN)]]),
                    )
                except Exception:
                    pass
            return

        if not self.has_access(tg_id):
            tg_api.answer_callback(cb_id)
            t, kb = self.render_paywall_prompt(prefix=prefix)
            if edit_id:
                tg_api.edit_message(chat_id, edit_id, t, kb)
            else:
                tg_api.send_message(chat_id, t, kb)
            return

        _admin_only = act in ("tg_list", "add_otp", "add_sess", "ping_list", "add_ping", "ping_now", "run_ci") or act.startswith(("del_tg:", "del_ping:", "tog_ping:"))
        if _admin_only and int(tg_id) not in config.ADMIN_TELEGRAM_IDS:
            tg_api.answer_callback(cb_id, "Chỉ Admin mới cấu hình nguồn Tele & Ping!", show_alert=True)
            return

        if act == "hub":
            self.clear_input(tg_id)
            tg_api.answer_callback(cb_id)
            t, kb = self.render_utils_hub(tg_id, prefix=prefix)
        elif act == "code_hub":
            self.clear_input(tg_id)
            tg_api.answer_callback(cb_id)
            t, kb = self.render_code_hub(tg_id, prefix=prefix)
        elif act == "add_game":
            if int(tg_id) not in config.ADMIN_TELEGRAM_IDS and self.store.count_redeem_accounts(tg_id) >= MAX_REDEEM_ACCOUNTS_USER:
                tg_api.answer_callback(cb_id, f"Tối đa {MAX_REDEEM_ACCOUNTS_USER} TK game LC79!", show_alert=True)
                return
            self._input_modes[tg_id] = "add_game"
            tg_api.answer_callback(cb_id)
            tg_api.send_message(chat_id, "➕ <b>THÊM TK GAME LC79</b>\nNhập: <code>taikhoan matkhau</code>", markup([[btn("✖ Hủy", f"{prefix}:code_hub", style=RED)]]))
            return
        elif act == "del_game_menu":
            tg_api.answer_callback(cb_id)
            t, kb = self.render_del_game_menu(tg_id, prefix=prefix)
        elif act.startswith("del_game:"):
            self.store.delete_redeem_account(int(act.split(":", 1)[1]))
            tg_api.answer_callback(cb_id, "Đã xoá TK game")
            t, kb = self.render_code_hub(tg_id, prefix=prefix)
        elif act == "sync_game":
            tg_api.answer_callback(cb_id, "Đang đồng bộ...")
            res = self.sync_all_redeem_accounts(owner_id=tg_id)
            t, kb = self.render_code_hub(tg_id, prefix=prefix)
            t = f"✅ {res}\n\n" + t
        elif act == "tg_list":
            self.clear_input(tg_id)
            tg_api.answer_callback(cb_id)
            t, kb = self.render_tg_accounts(prefix=prefix)
        elif act == "add_otp":
            self._input_modes[tg_id] = "otp_phone"
            tg_api.answer_callback(cb_id)
            tg_api.send_message(chat_id, "📲 Nhập SĐT (VD: <code>+84987654321</code>):", markup([[btn("✖ Hủy", f"{prefix}:tg_list", style=RED)]]))
            return
        elif act == "add_sess":
            self._input_modes[tg_id] = "add_sess"
            tg_api.answer_callback(cb_id)
            tg_api.send_message(chat_id, "📋 Dán <b>StringSession</b> Telethon:", markup([[btn("✖ Hủy", f"{prefix}:tg_list", style=RED)]]))
            return
        elif act.startswith("del_tg:"):
            ok = self._watcher_reload.set(); self.store.delete_tg_account(int(act.split(":", 1)[1]))
            tg_api.answer_callback(cb_id, "Đã gỡ TK" if ok else "TK bảo vệ, không thể gỡ!", show_alert=not ok)
            t, kb = self.render_tg_accounts(prefix=prefix)
        elif act == "run_ci":
            tg_api.answer_callback(cb_id, "Đang chạy check-in...")
            threading.Thread(target=self.run_checkin_all, kwargs={"notify_chat": chat_id}, daemon=True).start()
            return
        elif act == "ping_list":
            self.clear_input(tg_id)
            tg_api.answer_callback(cb_id)
            t, kb = self.render_ping_menu(prefix=prefix)
        elif act == "add_ping":
            self._input_modes[tg_id] = "add_ping"
            tg_api.answer_callback(cb_id)
            tg_api.send_message(chat_id, "➕ Nhập URL (VD: <code>https://your-bot.onrender.com</code>):", markup([[btn("✖ Hủy", f"{prefix}:ping_list", style=RED)]]))
            return
        elif act == "ping_now":
            tg_api.answer_callback(cb_id, "Đang ping...")
            tg_api.send_message(chat_id, f"⚡ <b>PING NGAY</b>\n\n{self.ping_all_now()}")
            return
        elif act.startswith("tog_ping:"):
            self.store.toggle_ping_link(int(act.split(":", 1)[1]))
            tg_api.answer_callback(cb_id, "Đã đổi trạng thái")
            t, kb = self.render_ping_menu(prefix=prefix)
        elif act.startswith("del_ping:"):
            self.store.delete_ping_link(int(act.split(":", 1)[1]))
            tg_api.answer_callback(cb_id, "Đã xoá")
            t, kb = self.render_ping_menu(prefix=prefix)
        else:
            tg_api.answer_callback(cb_id)
            t, kb = self.render_utils_hub(tg_id, prefix=prefix)

        if edit_id:
            tg_api.edit_message(chat_id, edit_id, t, kb)
        else:
            tg_api.send_message(chat_id, t, kb)
