#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MindStudio-AFK-BOT ULTRA
Minecraft Java AFK bot boshqaruv tizimi: Telegram bot + Flask veb-panel.

Hamma Python kodi shu bitta faylda (app.py). Ishga tushirish:
    export TELEGRAM_BOT_TOKEN="..."
    export DASHBOARD_PASSWORD="..."
    python app.py
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import math
import os
import queue
import random
import re
import secrets
import socket
import sqlite3
import struct
import threading
import time
import uuid
import zlib
from functools import wraps

from flask import Flask, Response, abort, jsonify, redirect, request, session

try:  # python-telegram-bot ixtiyoriy import: panelsiz test uchun
    from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                          ReplyKeyboardMarkup, ReplyKeyboardRemove, Update)
    from telegram.error import BadRequest, Conflict
    from telegram.ext import (Application, ApplicationHandlerStop,
                              CallbackQueryHandler, CommandHandler,
                              ContextTypes, ConversationHandler, MessageHandler,
                              TypeHandler, filters)
    HAVE_PTB = True
except ImportError:  # pragma: no cover
    HAVE_PTB = False
    Conflict = BadRequest = Exception

# ============================================================================
# 1. SOZLAMALAR (muhit o'zgaruvchilari)
# ============================================================================
BRAND = "MindStudio"
DB_PATH = os.environ.get("DB_PATH", "mindstudio.db")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
# Admin = deko-team.aternos.me egasi (Telegram ID). Kerak bo'lsa ADMIN_TELEGRAM_ID bilan almashtiring.
ADMIN_ID = int(os.environ.get("ADMIN_TELEGRAM_ID", "8354817361"))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"
MAX_BOTS_PER_USER = int(os.environ.get("MAX_BOTS_PER_USER", "3"))

DEFAULT_HOST = "deko-team.aternos.me"
DEFAULT_PORT = 26569
DEFAULT_NICK = "MindStudioAFK"
DEFAULT_VERSION = "1.21.11"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("mindstudio")
logging.getLogger("httpx").setLevel(logging.WARNING)  # token URL ni loglarda ko'rsatmaslik uchun

# ============================================================================
# 2. MA'LUMOTLAR BAZASI (SQLite)
# ============================================================================
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
    tg_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    banned INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS bots(
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
    host TEXT NOT NULL, port INTEGER NOT NULL, nick TEXT NOT NULL, version TEXT NOT NULL,
    status TEXT DEFAULT 'stopped', walk INTEGER DEFAULT 1, jump INTEGER DEFAULT 1,
    speed REAL DEFAULT 1.0, move_interval REAL DEFAULT 8.0,
    created_at REAL, last_connected REAL,
    UNIQUE(owner_id, host, port, nick));
CREATE TABLE IF NOT EXISTS history(
    id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER, event TEXT, detail TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS logs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER, owner_id INTEGER,
    ts REAL, level TEXT, msg TEXT);
CREATE INDEX IF NOT EXISTS idx_logs_bot ON logs(bot_id, id);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


class DB:
    def __init__(self, path: str):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def execute(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    def all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.all(sql, args)
        return rows[0] if rows else None


db: DB | None = None


def init_db(path: str):
    global db
    db = DB(path)
    return db


def get_setting(key, default=None):
    r = db.one("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_setting(key, value):
    db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))


def upsert_user(tg_id, username, first_name):
    db.execute(
        "INSERT INTO users(tg_id,username,first_name,created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
        (tg_id, username or "", first_name or "", time.time()))


def is_banned(tg_id):
    r = db.one("SELECT banned FROM users WHERE tg_id=?", (tg_id,))
    return bool(r and r["banned"]) and tg_id != ADMIN_ID


def get_bot(bot_id):
    return db.one("SELECT * FROM bots WHERE id=?", (bot_id,))


def list_bots(owner_id=None):
    if owner_id is None:
        return db.all("SELECT * FROM bots ORDER BY id")
    return db.all("SELECT * FROM bots WHERE owner_id=? ORDER BY id", (owner_id,))


def count_bots(owner_id):
    return db.one("SELECT COUNT(*) AS c FROM bots WHERE owner_id=?", (owner_id,))["c"]


def create_bot(owner_id, host, port, nick, version):
    return db.execute(
        "INSERT INTO bots(owner_id,host,port,nick,version,created_at) VALUES(?,?,?,?,?,?)",
        (owner_id, host, port, nick, version, time.time()))


def update_bot(bot_id, **fields):
    allowed = {"status", "walk", "jump", "speed", "move_interval", "last_connected"}
    items = [(k, v) for k, v in fields.items() if k in allowed]
    if not items:
        return
    sql = "UPDATE bots SET " + ",".join(f"{k}=?" for k, _ in items) + " WHERE id=?"
    db.execute(sql, [v for _, v in items] + [bot_id])


def delete_bot(bot_id):
    db.execute("DELETE FROM logs WHERE bot_id=?", (bot_id,))
    db.execute("DELETE FROM history WHERE bot_id=?", (bot_id,))
    db.execute("DELETE FROM bots WHERE id=?", (bot_id,))


# ============================================================================
# 3. JONLI HODISALAR (SSE) VA LOG TIZIMI
# ============================================================================
class Hub:
    def __init__(self):
        self.subs = set()
        self.lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue(maxsize=500)
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def publish(self, ev):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass


hub = Hub()


def log_event(bot_id, msg, level="info"):
    """Logni bazaga yozadi va veb-panel/Telegram uchun tarqatadi."""
    bot = get_bot(bot_id)
    owner = bot["owner_id"] if bot else 0
    ts = time.time()
    db.execute("INSERT INTO logs(bot_id,owner_id,ts,level,msg) VALUES(?,?,?,?,?)",
               (bot_id, owner, ts, level, msg))
    db.execute("DELETE FROM logs WHERE bot_id=? AND id NOT IN "
               "(SELECT id FROM logs WHERE bot_id=? ORDER BY id DESC LIMIT 500)", (bot_id, bot_id))
    hub.publish({"type": "log", "bot_id": bot_id, "ts": ts, "level": level, "msg": msg,
                 "nick": bot["nick"] if bot else "?"})


def set_status(bot_id, status):
    if not get_bot(bot_id):
        return
    update_bot(bot_id, status=status)
    hub.publish({"type": "status", "bot_id": bot_id, "status": status})


def add_history(bot_id, event, detail=""):
    db.execute("INSERT INTO history(bot_id,event,detail,ts) VALUES(?,?,?,?)", (bot_id, event, detail, time.time()))


def get_logs(bot_id, limit=200):
    rows = db.all("SELECT ts,level,msg FROM logs WHERE bot_id=? ORDER BY id DESC LIMIT ?", (bot_id, limit))
    return list(reversed(rows))


# ============================================================================
# 4. MINECRAFT JAVA PROTOKOLI (o'zimizning minimal mijoz)
# ============================================================================
# Python uchun 1.21.x ni to'liq qo'llaydigan tayyor kutubxona yo'q, shuning uchun
# bu yerda real Java protokol mijozi yozilgan. Server holatini so'rash (ping) barcha
# versiyalarda ishlaydi. O'yinga kirish (login+play) faqat quyidagi PROTO jadvalidagi
# versiyalar uchun mavjud. Jadvalda yo'q versiyalar uchun bot UYDIRMA ULANISH
# KO'RSATMAYDI, balki ogohlantirish beradi.
MAX_PACKET = 8 * 1024 * 1024

VERSIONS = {
    "1.16.5": 754, "1.17": 755, "1.17.1": 756, "1.18": 757, "1.18.1": 757, "1.18.2": 758,
    "1.19": 759, "1.19.1": 760, "1.19.2": 760, "1.19.3": 761, "1.19.4": 762,
    "1.20": 763, "1.20.1": 763, "1.20.2": 764, "1.20.3": 765, "1.20.4": 765,
    "1.20.5": 766, "1.20.6": 766, "1.21": 767, "1.21.1": 767,
}
_CFG_764 = dict(disc=0x01, finish=0x02, ka=0x03, ping=0x04, packs=None,
                fin_sb=0x02, ka_sb=0x03, pong_sb=0x04, packs_sb=None)
_CFG_767 = dict(disc=0x02, finish=0x03, ka=0x04, ping=0x05, packs=0x0E,
                fin_sb=0x03, ka_sb=0x04, pong_sb=0x05, packs_sb=0x07)
# ka_sb/pos/posrot - serverga yuboriladigan; ka_cb/disc/poslook/join - serverdan keladigan paketlar.
PROTO = {
    754: dict(ka_sb=0x10, pos=0x12, posrot=0x13, ka_cb=0x1F, disc=0x19, poslook=0x34, join=0x24),
    757: dict(ka_sb=0x0F, pos=0x11, posrot=0x12, ka_cb=0x21, disc=0x1A, poslook=0x38, join=0x26),
    758: dict(ka_sb=0x0F, pos=0x11, posrot=0x12, ka_cb=0x21, disc=0x1A, poslook=0x38, join=0x26),
    760: dict(ka_sb=0x11, pos=0x13, posrot=0x14, ka_cb=0x1E, disc=0x19, poslook=0x39, join=0x25),
    763: dict(ka_sb=0x12, pos=0x14, posrot=0x15, ka_cb=0x23, disc=0x1A, poslook=0x3C, join=0x28),
    765: dict(ka_sb=0x15, pos=0x17, posrot=0x18, ka_cb=0x24, disc=0x1D, poslook=0x3E, join=0x29, cfg=_CFG_764),
    767: dict(ka_sb=0x18, pos=0x1A, posrot=0x1B, ka_cb=0x26, disc=0x1D, poslook=0x40, join=0x2B, cfg=_CFG_767),
}
SUPPORTED_VERSIONS = [v for v, p in VERSIONS.items() if p in PROTO]


class MCError(Exception):
    pass


class Kicked(MCError):
    pass


def write_varint(n: int) -> bytes:
    n &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def write_string(s: str) -> bytes:
    b = s.encode("utf-8")
    return write_varint(len(b)) + b


def read_varint(data: bytes, off: int = 0):
    result = shift = 0
    while True:
        if off >= len(data):
            raise MCError("Paket to'liq emas")
        b = data[off]
        off += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
        if shift > 35:
            raise MCError("VarInt juda uzun")
    if result & 0x80000000:
        result -= 1 << 32
    return result, off


def read_string(data: bytes, off: int = 0):
    n, off = read_varint(data, off)
    return data[off:off + n].decode("utf-8", "replace"), off + n


def offline_uuid(name: str) -> uuid.UUID:
    h = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode()).digest())
    h[6] = (h[6] & 0x0F) | 0x30
    h[8] = (h[8] & 0x3F) | 0x80
    return uuid.UUID(bytes=bytes(h))


def login_start_payload(proto: int, name: str) -> bytes:
    p = write_string(name)
    if proto >= 764:
        p += offline_uuid(name).bytes
    elif proto >= 761:
        p += b"\x01" + offline_uuid(name).bytes
    elif proto >= 759:
        p += b"\x00\x00"  # imzo ma'lumoti yo'q, UUID yo'q
    return p


def chat_text(j) -> str:
    if isinstance(j, str):
        return j
    if isinstance(j, list):
        return "".join(chat_text(x) for x in j)
    if isinstance(j, dict):
        s = str(j.get("text", "")) or str(j.get("translate", ""))
        return s + chat_text(j.get("extra", []))
    return str(j)


def reason_text(data: bytes, json_form: bool) -> str:
    if json_form:
        try:
            s, _ = read_string(data, 0)
            return chat_text(json.loads(s)) or s
        except Exception:
            pass
    runs = [r.decode("ascii", "ignore") for r in re.findall(rb"[ -~]{3,}", data)]
    runs = [r for r in runs if r not in ("text", "translate", "extra", "color")]
    return " ".join(runs)[:300] or "sabab ko'rsatilmadi"


class Conn:
    def __init__(self, sock):
        self.sock = sock
        self.threshold = -1
        self.wlock = threading.Lock()

    def _exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("Server ulanishni yopdi")
            buf += chunk
        return bytes(buf)

    def _varint(self):
        result = 0
        for i in range(5):
            b = self._exact(1)[0]
            result |= (b & 0x7F) << (7 * i)
            if not b & 0x80:
                return result
        raise MCError("VarInt juda uzun")

    def send(self, pid: int, payload: bytes = b""):
        data = write_varint(pid) + payload
        if self.threshold >= 0:
            if len(data) >= self.threshold:
                data = write_varint(len(data)) + zlib.compress(data)
            else:
                data = write_varint(0) + data
        with self.wlock:
            self.sock.sendall(write_varint(len(data)) + data)

    def recv(self):
        length = self._varint()
        if length <= 0 or length > MAX_PACKET:
            raise MCError("Noto'g'ri paket uzunligi")
        raw = self._exact(length)
        if self.threshold >= 0:
            dlen, off = read_varint(raw, 0)
            if dlen:
                raw = zlib.decompressobj().decompress(raw[off:], MAX_PACKET)
            else:
                raw = raw[off:]
        pid, off = read_varint(raw, 0)
        return pid, raw[off:]

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def server_status(host: str, port: int, timeout: float = 6.0) -> dict:
    """Server List Ping: barcha Java versiyalarda ishlaydi."""
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    c = Conn(sock)
    try:
        c.send(0x00, write_varint(765) + write_string(host) + struct.pack(">H", port) + write_varint(1))
        c.send(0x00)
        pid, data = c.recv()
        if pid != 0x00:
            raise MCError("Kutilmagan status javobi")
        js, _ = read_string(data, 0)
        info = json.loads(js)
        t0 = time.time()
        c.send(0x01, struct.pack(">q", int(t0 * 1000)))
        try:
            c.recv()
            latency = int((time.time() - t0) * 1000)
        except Exception:
            latency = -1
        players = info.get("players", {})
        ver = info.get("version", {})
        return {"version": ver.get("name", "?"), "protocol": ver.get("protocol", 0),
                "online": players.get("online", 0), "max": players.get("max", 0),
                "motd": chat_text(info.get("description", "")).strip()[:120], "latency": latency}
    finally:
        c.close()


def compat(version: str):
    """(protokol, qo'llab-quvvatlanadimi, uzbekcha xabar)."""
    if version == "auto":
        return None, None, "Versiya serverdan avtomatik aniqlanadi."
    proto = VERSIONS.get(version)
    if proto in PROTO:
        return proto, True, f"Versiya {version} (protokol {proto}) qo'llab-quvvatlanadi."
    sup = ", ".join(SUPPORTED_VERSIONS)
    if proto:
        return proto, False, (f"⚠️ {version} versiyasi tanish, lekin bu botda uning paket jadvali yo'q, "
                              f"shuning uchun o'yinga kirish ishlamaydi. Qo'llab-quvvatlanadi: {sup}.")
    return None, False, (f"⚠️ {version} versiyasi qo'llab-quvvatlanmaydi (1.21.2 dan keyingi va 26.x "
                         f"versiyalarda paket formati o'zgargan). Qo'llab-quvvatlanadi: {sup}. "
                         f"Server holatini tekshirish baribir ishlaydi. Server ViaVersion ishlatsa, "
                         f"qo'llab-quvvatlanadigan eng yaqin versiyani tanlashingiz mumkin.")


class MCClient(threading.Thread):
    MAX_RETRIES = 3
    RETRY_DELAY = 20

    def __init__(self, bot_id):
        super().__init__(daemon=True, name=f"mc-{bot_id}")
        self.bot_id = bot_id
        self.stop_ev = threading.Event()
        self.sess_ev = threading.Event()
        self.paused = threading.Event()
        self.conn = None
        self.state = "idle"
        self.pos = None
        self.yaw = 0.0
        self.pitch = 0.0
        self.plock = threading.Lock()
        self.connected_since = None
        self.server_info = None
        self.tbl = None
        self.proto = None
        self.was_online = False
        self.mover = None

    # ---- yordamchilar
    def log(self, msg, level="info"):
        log_event(self.bot_id, msg, level)

    def stop(self):
        self.stop_ev.set()
        self.sess_ev.set()
        c = self.conn
        if c:
            c.close()

    def send(self, pid, payload=b""):
        self.conn.send(pid, payload)

    # ---- asosiy sikl
    def run(self):
        final = "stopped"
        try:
            if not get_bot(self.bot_id):
                return
            set_status(self.bot_id, "connecting")
            self.log("Bot ishga tushdi")
            retries = 0
            while not self.stop_ev.is_set():
                bot = get_bot(self.bot_id)
                if not bot:
                    return
                self.was_online = False
                self.sess_ev = threading.Event()
                try:
                    self._session(bot)
                except Kicked as e:
                    self.log(f"Serverdan uzildi: {e}", "warn")
                    final = "disconnected"
                    break
                except MCError as e:
                    if not self.stop_ev.is_set():
                        self.log(f"Xatolik yuz berdi: {e}", "error")
                        final = "error"
                    break
                except (OSError, EOFError) as e:
                    if self.stop_ev.is_set():
                        break
                    self.log(f"Ulanish xatosi: {e}", "error")
                finally:
                    self._after_session()
                if self.stop_ev.is_set():
                    break
                retries = 1 if self.was_online else retries + 1
                if retries > self.MAX_RETRIES:
                    self.log("Qayta ulanish urinishlari tugadi.", "error")
                    final = "error"
                    break
                self.log(f"{self.RETRY_DELAY} soniyadan keyin qayta uriniladi ({retries}/{self.MAX_RETRIES})", "warn")
                set_status(self.bot_id, "connecting")
                if self.stop_ev.wait(self.RETRY_DELAY):
                    break
        except Exception:
            logger.exception("MCClient ichki xatolik")
            self.log("Kutilmagan ichki xatolik yuz berdi.", "error")
            final = "error"
        finally:
            set_status(self.bot_id, "stopped" if self.stop_ev.is_set() else final)
            if self.stop_ev.is_set():
                self.log("Bot to'xtatildi")
            elif final in ("error", "disconnected"):
                bot = get_bot(self.bot_id)
                if bot:
                    notify_owner(bot["owner_id"], f"🔴 <b>{html.escape(bot['nick'])}</b> ulanishi tugadi "
                                                  f"({'xatolik' if final == 'error' else 'serverdan uzildi'}). "
                                                  f"Loglarni botlar panelidan ko'ring.")

    def _after_session(self):
        self.sess_ev.set()
        c = self.conn
        if c:
            c.close()
        if self.connected_since:
            dur = int(time.time() - self.connected_since)
            add_history(self.bot_id, "disconnected", f"{dur}s")
            if not self.stop_ev.is_set():
                self.log(f"Serverdan uzildi (ulanish davomiyligi {dur} soniya)", "warn")
        self.connected_since = None
        self.pos = None
        self.state = "idle"

    def _session(self, bot):
        host, port, nick, ver = bot["host"], bot["port"], bot["nick"], bot["version"]
        st = None
        try:
            st = server_status(host, port)
            self.server_info = st
            self.log(f"Server javob berdi: {st['version']} (protokol {st['protocol']}), "
                     f"o'yinchilar {st['online']}/{st['max']}, {st['latency']} ms")
        except Exception as e:
            self.log(f"Server holati olinmadi ({e}). Server o'chiq yoki manzil noto'g'ri bo'lishi mumkin.", "warn")
        if self.stop_ev.is_set():
            return
        if ver == "auto":
            if not st:
                raise OSError("Server javob bermadi, versiyani aniqlab bo'lmadi")
            proto = st["protocol"]
            if proto not in PROTO:
                raise MCError(f"Server versiyasi ({st['version']}, protokol {proto}) qo'llab-quvvatlanmaydi. "
                              f"Qo'llab-quvvatlanadi: {', '.join(SUPPORTED_VERSIONS)}")
            self.log(f"Versiya avtomatik aniqlandi: {st['version']}")
        else:
            proto, ok, msg = compat(ver)
            if not ok:
                raise MCError(msg)
            if st and st["protocol"] != proto:
                self.log(f"Ogohlantirish: server protokoli {st['protocol']}, siz tanlagan {proto}. "
                         f"ViaVersion bo'lmasa ulanish rad etiladi.", "warn")
        self.proto = proto
        self.tbl = PROTO[proto]
        self.log("Serverga ulanmoqda")
        sock = socket.create_connection((host, port), timeout=10)
        sock.settimeout(40)
        c = Conn(sock)
        self.conn = c
        if self.stop_ev.is_set():
            return
        c.send(0x00, write_varint(proto) + write_string(host) + struct.pack(">H", port) + write_varint(2))
        c.send(0x00, login_start_payload(proto, nick))
        self.state = "login"
        while not self.stop_ev.is_set():
            pid, data = c.recv()
            self._handle(pid, data)

    # ---- paketlarni qayta ishlash
    def _handle(self, pid, data):
        c, t = self.conn, self.tbl
        if self.state == "login":
            if pid == 0x00:
                raise Kicked(reason_text(data, True))
            if pid == 0x01:
                raise MCError("Server online-mode (litsenziyali akkaunt) talab qilmoqda. Bu bot Microsoft "
                              "parolini so'ramaydi va autentifikatsiyani aylanib o'tmaydi. Faqat online-mode "
                              "o'chirilgan serverlarda ishlaydi.")
            if pid == 0x03:
                c.threshold, _ = read_varint(data, 0)
            elif pid == 0x02:
                self.log("Login qabul qilindi")
                if self.proto >= 764:
                    c.send(0x03)
                    self.state = "config"
                else:
                    self.state = "play"
        elif self.state == "config":
            cfg = t["cfg"]
            if pid == cfg["disc"]:
                raise Kicked(reason_text(data, False))
            if pid == cfg["ka"]:
                c.send(cfg["ka_sb"], data[:8])
            elif pid == cfg["ping"]:
                c.send(cfg["pong_sb"], data[:4])
            elif cfg["packs"] is not None and pid == cfg["packs"]:
                c.send(cfg["packs_sb"], write_varint(0))
            elif pid == cfg["finish"]:
                c.send(cfg["fin_sb"])
                self.state = "play"
        elif self.state == "play":
            if pid == t["ka_cb"]:
                c.send(t["ka_sb"], data[:8])
            elif pid == t["disc"]:
                raise Kicked(reason_text(data, self.proto < 765))
            elif pid == t["join"]:
                self._on_join()
            elif pid == t["poslook"]:
                self._on_poslook(data)

    def _on_join(self):
        if self.was_online:
            return
        self.was_online = True
        self.connected_since = time.time()
        bot = get_bot(self.bot_id)
        update_bot(self.bot_id, last_connected=self.connected_since)
        set_status(self.bot_id, "online")
        add_history(self.bot_id, "connected")
        self.log("Serverga ulandi")
        if bot:
            notify_owner(bot["owner_id"], f"🟢 <b>{html.escape(bot['nick'])}</b> serverga ulandi "
                                          f"({html.escape(bot['host'])}:{bot['port']}).")
        self.mover = threading.Thread(target=self._move_loop, args=(self.sess_ev,), daemon=True,
                                      name=f"move-{self.bot_id}")
        self.mover.start()

    def _on_poslook(self, d):
        x, y, z = struct.unpack_from(">ddd", d, 0)
        yaw, pitch = struct.unpack_from(">ff", d, 24)
        flags = d[32]
        tid, _ = read_varint(d, 33)
        with self.plock:
            first = self.pos is None
            ox, oy, oz = self.pos or (0.0, 0.0, 0.0)
            nx = ox + x if flags & 0x01 else x
            ny = oy + y if flags & 0x02 else y
            nz = oz + z if flags & 0x04 else z
            self.yaw = self.yaw + yaw if flags & 0x08 else yaw
            self.pitch = self.pitch + pitch if flags & 0x10 else pitch
            self.pos = (nx, ny, nz)
            yw, pt = self.yaw, self.pitch
        self.send(0x00, write_varint(tid))  # teleport confirm
        self.send(self.tbl["posrot"], struct.pack(">dddffB", nx, ny, nz, yw, pt, 1))
        if first:
            self.log(f"Koordinatalar: X={nx:.1f} Y={ny:.1f} Z={nz:.1f}")

    # ---- harakat tizimi
    def _move_loop(self, sess_ev):
        try:
            while not (self.stop_ev.is_set() or sess_ev.is_set()):
                cfg = get_bot(self.bot_id)
                if not cfg:
                    return
                base = max(2.0, float(cfg["move_interval"]))
                if sess_ev.wait(random.uniform(base * 0.6, base * 1.4)) or self.stop_ev.is_set():
                    return
                if self.paused.is_set() or self.pos is None or self.state != "play":
                    continue
                if cfg["walk"]:
                    self._walk(cfg, sess_ev)
                if cfg["jump"] and random.random() < 0.6 and not self.paused.is_set():
                    self._jump(sess_ev)
        except (OSError, AttributeError):
            pass  # ulanish yopilgan, asosiy sikl hal qiladi

    def _step(self, dx, dy, dz, yaw=None):
        with self.plock:
            if self.pos is None:
                return False
            x, y, z = self.pos
            self.pos = (x + dx, y + dy, z + dz)
            if yaw is not None:
                self.yaw = yaw
            nx, ny, nz = self.pos
            yw, pt = self.yaw, self.pitch
        self.send(self.tbl["posrot"], struct.pack(">dddffB", nx, ny, nz, yw, pt, 1 if dy == 0 else 0))
        return True

    def _walk(self, cfg, sess_ev):
        speed = min(1.5, max(0.2, float(cfg["speed"])))
        yaw = random.uniform(-180, 180)  # tasodifiy burilish
        self.log("Harakat boshlandi")
        step = 0.2158 * speed
        rad = math.radians(yaw)
        for _ in range(random.randint(8, 20)):
            if self.paused.is_set() or sess_ev.is_set() or self.stop_ev.is_set():
                return
            if not self._step(-math.sin(rad) * step, 0.0, math.cos(rad) * step, yaw):
                return
            time.sleep(0.05)

    def _jump(self, sess_ev):
        prev = 0.0
        for h in (0.42, 0.7532, 1.0013, 1.1661, 1.2492, 1.1661, 1.0013, 0.7532, 0.42, 0.0):
            if sess_ev.is_set() or self.stop_ev.is_set():
                return
            if not self._step(0.0, h - prev, 0.0):
                return
            prev = h
            time.sleep(0.05)
        # yerga qo'nish: onGround=1 bilan tasdiqlash
        self._step(0.0, 0.0, 0.0)
        self.log("Sakrash amalga oshirildi")


# ============================================================================
# 5. BOT MENEJERI
# ============================================================================
class Manager:
    def __init__(self):
        self.lock = threading.RLock()
        self.clients: dict[int, MCClient] = {}

    def _alive(self, bot_id):
        c = self.clients.get(bot_id)
        return c if c and c.is_alive() else None

    def is_running(self, bot_id):
        with self.lock:
            return self._alive(bot_id) is not None

    def start(self, bot_id):
        with self.lock:
            if self._alive(bot_id):
                return False, "Bot allaqachon ishlayapti."
            if not get_bot(bot_id):
                return False, "Bot topilmadi."
            c = MCClient(bot_id)
            self.clients[bot_id] = c
            set_status(bot_id, "connecting")
            c.start()
            return True, "Bot ishga tushirildi."

    def stop(self, bot_id):
        with self.lock:
            c = self._alive(bot_id)
        if not c:
            set_status(bot_id, "stopped")
            return False, "Bot ishlamayapti."
        c.stop()
        c.join(6)
        return True, "Bot to'xtatildi."

    def restart(self, bot_id):
        self.stop(bot_id)
        return self.start(bot_id)

    def set_paused(self, bot_id, paused):
        with self.lock:
            c = self._alive(bot_id)
        if not c:
            return False
        c.paused.set() if paused else c.paused.clear()
        return True

    def info(self, bot_id):
        with self.lock:
            c = self._alive(bot_id)
        if not c:
            return {"running": False, "pos": None, "connected_since": None, "paused": False, "server": None}
        pos = c.pos
        return {"running": True, "pos": list(pos) if pos else None, "connected_since": c.connected_since,
                "paused": c.paused.is_set(), "server": c.server_info}

    def stop_all(self):
        with self.lock:
            ids = [i for i, c in self.clients.items() if c.is_alive()]
        for i in ids:
            self.stop(i)
        return len(ids)


manager = Manager()

# ============================================================================
# 6. TEKSHIRUV (validation)
# ============================================================================
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9._\-]*[A-Za-z0-9])?$")
NICK_RE = re.compile(r"^[A-Za-z0-9_]{3,16}$")
VER_RE = re.compile(r"^\d{1,2}(\.\d{1,2}){1,2}$")


def validate_bot_input(host, port, nick, version):
    host = str(host or "").strip()
    nick = str(nick or "").strip()
    version = str(version or "").strip().lower()
    if not HOST_RE.match(host):
        return None, "Server IP/manzili noto'g'ri. Masalan: deko-team.aternos.me"
    try:
        port = int(str(port).strip())
    except (TypeError, ValueError):
        return None, "Port raqam bo'lishi kerak."
    if not 1 <= port <= 65535:
        return None, "Port 1 dan 65535 gacha bo'lishi kerak."
    if not NICK_RE.match(nick):
        return None, "Nik 3-16 ta belgi bo'lishi va faqat harf, raqam yoki _ dan iborat bo'lishi kerak."
    if version != "auto" and not VER_RE.match(version):
        return None, "Versiya noto'g'ri. Masalan: 1.20.4 yoki auto"
    return {"host": host, "port": port, "nick": nick, "version": version}, None


def fmt_dur(sec):
    sec = int(max(0, sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}s {m}d {s}s" if h else (f"{m}d {s}s" if m else f"{s}s")


STATUS_UZ = {"stopped": "⚪ To'xtatilgan", "connecting": "🟡 Ulanmoqda", "online": "🟢 Ulangan",
             "error": "🔴 Xatolik", "disconnected": "🟠 Uzilgan"}

# ============================================================================
# 7. TELEGRAM BOT (asosiy boshqaruv markazi)
# ============================================================================
TG = {"app": None, "loop": None, "status": "o'chiq", "error": "", "username": ""}


def notify_owner(owner_id, text):
    app_, loop = TG["app"], TG["loop"]
    if not app_ or not loop or not owner_id:
        return
    try:
        fut = asyncio.run_coroutine_threadsafe(app_.bot.send_message(owner_id, text, parse_mode="HTML"), loop)
        fut.add_done_callback(lambda f: f.exception() and logger.warning('Telegram xabari yuborilmadi: %s', f.exception()))
    except Exception:
        pass


B_NEW, B_MY, B_SET = "🤖 AFK BOT YARATISH", "📊 MENING BOTLARIM", "⚙️ SOZLAMALAR"
B_HELP, B_ABOUT, B_ADMIN = "📖 QO'LLANMA", "ℹ️ LOYIHA HAQIDA", "👑 ADMIN PANEL"
B_CANCEL, B_OK = "❌ Bekor qilish", "✅ Tasdiqlash"
MENU_BUTTONS = [B_NEW, B_MY, B_SET, B_HELP, B_ABOUT, B_ADMIN]
# Tanlangan bot uchun oddiy (pastki) boshqaruv tugmalari
C_STATUS, C_START, C_STOP = "🟢 Bot holati", "▶️ Botni ishga tushirish", "⏹ Botni to'xtatish"
C_RESTART, C_WALK, C_JUMP = "🔄 Qayta ulash", "🚶 Avtomatik yurish", "🦘 Avtomatik sakrash"
C_COORDS, C_LOGS, C_DEL = "📍 Koordinatalar", "📜 Jonli loglar", "🗑 Botni o'chirish"
C_PANEL, C_BACK = "🎛 Inline panel", "⬅️ Asosiy menyu"
CTRL_BUTTONS = [C_STATUS, C_START, C_STOP, C_RESTART, C_WALK, C_JUMP, C_COORDS, C_LOGS, C_DEL, C_PANEL, C_BACK]
S_IP, S_PORT, S_NICK, S_VER, S_CONF = range(5)
BC_TEXT = 10
esc = html.escape


def main_menu(uid):
    rows = [[B_NEW], [B_MY, B_SET], [B_HELP, B_ABOUT]]
    if uid == ADMIN_ID:
        rows.append([B_ADMIN])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def control_menu():
    return ReplyKeyboardMarkup([[C_STATUS], [C_START, C_STOP], [C_RESTART, C_WALK], [C_JUMP, C_COORDS],
                                [C_LOGS, C_DEL], [C_PANEL, C_BACK]], resize_keyboard=True)


def can_access(uid, bot):
    return bool(bot) and (bot["owner_id"] == uid or uid == ADMIN_ID)


def _btn(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def bot_panel(bot):
    info = manager.info(bot["id"])
    bid = bot["id"]
    up = f"\n⏱ Ulanish davomiyligi: {fmt_dur(time.time() - info['connected_since'])}" if info["connected_since"] else ""
    text = (f"🤖 <b>{esc(bot['nick'])}</b>\n"
            f"🌐 Server: <code>{esc(bot['host'])}:{bot['port']}</code>\n"
            f"🎮 Versiya: {esc(bot['version'])}\n"
            f"📶 Holat: {STATUS_UZ.get(bot['status'], bot['status'])}{up}\n"
            f"🚶 Yurish: {'yoqilgan' if bot['walk'] else 'o‘chirilgan'} | "
            f"🦘 Sakrash: {'yoqilgan' if bot['jump'] else 'o‘chirilgan'}"
            f"{' | ⏸ Pauza' if info['paused'] else ''}")
    kb = [
        [_btn("🟢 Bot holati", f"act:status:{bid}")],
        [_btn("▶️ Botni ishga tushirish", f"act:start:{bid}"), _btn("⏹ Botni to'xtatish", f"act:stop:{bid}")],
        [_btn("🔄 Qayta ulash", f"act:restart:{bid}"),
         _btn(f"🚶 Avtomatik yurish {'✅' if bot['walk'] else '❌'}", f"act:walk:{bid}")],
        [_btn(f"🦘 Avtomatik sakrash {'✅' if bot['jump'] else '❌'}", f"act:jump:{bid}"),
         _btn("▶️ Davom ettirish" if info["paused"] else "⏸ Harakatni to'xtatib turish", f"act:pause:{bid}")],
        [_btn("📍 Koordinatalar", f"act:coords:{bid}"), _btn("📜 Jonli loglar", f"act:logs:{bid}")],
        [_btn("⚙️ Harakat sozlamalari", f"act:set:{bid}"), _btn("🗑 Botni o'chirish", f"act:del:{bid}")],
        [_btn("⬅️ Botlar ro'yxati", "act:list:0")],
    ]
    return text, InlineKeyboardMarkup(kb)


def settings_panel(bot):
    bid = bot["id"]
    text = (f"⚙️ <b>{esc(bot['nick'])}</b> harakat sozlamalari\n\n"
            f"⏱ Harakat oralig'i: <b>{bot['move_interval']:.0f} soniya</b>\n"
            f"⚡ Harakat tezligi: <b>{bot['speed']:.1f}x</b>\n\n"
            f"Katta tezlik serverning anti-cheat tizimini ishga tushirishi mumkin. "
            f"Server qoidalariga rioya qiling.")
    kb = [[_btn("⏱ −2s", f"act:int-:{bid}"), _btn("⏱ +2s", f"act:int+:{bid}")],
          [_btn("⚡ −0.1", f"act:spd-:{bid}"), _btn("⚡ +0.1", f"act:spd+:{bid}")],
          [_btn("⬅️ Panelga qaytish", f"act:open:{bid}")]]
    return text, InlineKeyboardMarkup(kb)


def bots_list_markup(uid):
    bots = list_bots(uid)
    rows = [[_btn(f"{STATUS_UZ.get(b['status'], '?').split()[0]} {b['nick']} — {b['host']}:{b['port']}",
                  f"act:open:{b['id']}")] for b in bots]
    return bots, InlineKeyboardMarkup(rows) if rows else None


async def safe_edit(q, text, markup=None):
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def tg_gate(update: Update, ctx):
    """Foydalanuvchini ro'yxatga olish va bloklanganlarni to'xtatish."""
    u = update.effective_user
    if not u:
        return
    upsert_user(u.id, u.username, u.first_name)
    if is_banned(u.id):
        if update.effective_message:
            await update.effective_message.reply_text("🚫 Siz bloklangansiz.")
        raise ApplicationHandlerStop


async def cmd_start(update: Update, ctx):
    uid = update.effective_user.id
    extra = "\n👑 Siz adminsiz: <b>ADMIN PANEL</b> tugmasi mavjud." if uid == ADMIN_ID else ""
    await update.message.reply_text(
        f"👋 Assalomu alaykum, <b>{esc(update.effective_user.first_name or '')}</b>!\n\n"
        f"<b>{BRAND}-AFK-BOT</b> ga xush kelibsiz. Bu yerda Minecraft Java serveringiz uchun AFK bot "
        f"yaratib, boshqarishingiz mumkin.{extra}\n\nQuyidagi menyudan tanlang 👇",
        parse_mode="HTML", reply_markup=main_menu(uid))


async def show_menu(update: Update, ctx):
    await update.message.reply_text("Asosiy menyu 👇", reply_markup=main_menu(update.effective_user.id))


# ---- bot yaratish suhbati
async def nb_start(update: Update, ctx):
    uid = update.effective_user.id
    if uid != ADMIN_ID and count_bots(uid) >= MAX_BOTS_PER_USER:
        await update.message.reply_text(f"Siz maksimal {MAX_BOTS_PER_USER} ta bot yaratishingiz mumkin. "
                                        f"Keraksiz botni o'chiring.", reply_markup=main_menu(uid))
        return ConversationHandler.END
    ctx.user_data["nb"] = {}
    await update.message.reply_text(
        "🌐 <b>1/4</b> — Minecraft server IP yoki manzilini yuboring.\nMasalan: <code>deko-team.aternos.me</code>",
        parse_mode="HTML", reply_markup=ReplyKeyboardMarkup([[DEFAULT_HOST], [B_CANCEL]], resize_keyboard=True))
    return S_IP


async def nb_ip(update: Update, ctx):
    host = update.message.text.strip()
    if not HOST_RE.match(host):
        await update.message.reply_text("❌ Manzil noto'g'ri. Qaytadan yuboring.")
        return S_IP
    ctx.user_data["nb"]["host"] = host
    await update.message.reply_text("🔌 <b>2/4</b> — Server portini yuboring (odatda 25565).", parse_mode="HTML",
                                    reply_markup=ReplyKeyboardMarkup([[str(DEFAULT_PORT), "25565"], [B_CANCEL]],
                                                                     resize_keyboard=True))
    return S_PORT


async def nb_port(update: Update, ctx):
    t = update.message.text.strip()
    if not t.isdigit() or not 1 <= int(t) <= 65535:
        await update.message.reply_text("❌ Port 1 dan 65535 gacha raqam bo'lishi kerak.")
        return S_PORT
    ctx.user_data["nb"]["port"] = int(t)
    await update.message.reply_text("👤 <b>3/4</b> — Bot nikini yuboring (3-16 belgi: harf, raqam, _).",
                                    parse_mode="HTML",
                                    reply_markup=ReplyKeyboardMarkup([[DEFAULT_NICK], [B_CANCEL]], resize_keyboard=True))
    return S_NICK


async def nb_nick(update: Update, ctx):
    t = update.message.text.strip()
    if not NICK_RE.match(t):
        await update.message.reply_text("❌ Nik 3-16 ta belgi bo'lib, faqat harf, raqam va _ dan iborat bo'lishi kerak.")
        return S_NICK
    ctx.user_data["nb"]["nick"] = t
    vers = [SUPPORTED_VERSIONS[i:i + 3] for i in range(0, len(SUPPORTED_VERSIONS), 3)]
    kb = [["auto", DEFAULT_VERSION]] + vers + [[B_CANCEL]]
    await update.message.reply_text(
        "🎮 <b>4/4</b> — Minecraft Java versiyasini tanlang yoki yozing.\n"
        "<code>auto</code> — versiya serverdan avtomatik aniqlanadi.",
        parse_mode="HTML", reply_markup=ReplyKeyboardMarkup(kb, resize_keyboard=True))
    return S_VER


async def nb_ver(update: Update, ctx):
    t = update.message.text.strip().lower()
    if t != "auto" and not VER_RE.match(t):
        await update.message.reply_text("❌ Versiya noto'g'ri. Masalan: 1.20.4 yoki auto")
        return S_VER
    nb = ctx.user_data["nb"]
    nb["version"] = t
    _, ok, msg = compat(t)
    warn = f"\n\n{esc(msg)}" if ok is False else ""
    await update.message.reply_text(
        f"📋 <b>Kiritilgan ma'lumotlar</b>\n\n🌐 Server: <code>{esc(nb['host'])}</code>\n🔌 Port: <code>{nb['port']}</code>\n"
        f"👤 Nik: <code>{esc(nb['nick'])}</code>\n🎮 Versiya: <code>{esc(t)}</code>{warn}\n\nTasdiqlaysizmi?",
        parse_mode="HTML", reply_markup=ReplyKeyboardMarkup([[B_OK], [B_CANCEL]], resize_keyboard=True))
    return S_CONF


async def nb_confirm(update: Update, ctx):
    uid = update.effective_user.id
    nb = ctx.user_data.pop("nb", None)
    if not nb:
        await update.message.reply_text("Ma'lumot topilmadi, qaytadan boshlang.", reply_markup=main_menu(uid))
        return ConversationHandler.END
    clean, err = validate_bot_input(nb["host"], nb["port"], nb["nick"], nb["version"])
    if err:
        await update.message.reply_text(f"❌ {err}", reply_markup=main_menu(uid))
        return ConversationHandler.END
    try:
        bid = create_bot(uid, **clean)
    except sqlite3.IntegrityError:
        await update.message.reply_text("⚠️ Bunday bot allaqachon mavjud (server, port va nik bir xil).",
                                        reply_markup=main_menu(uid))
        return ConversationHandler.END
    log_event(bid, "Bot sozlandi")
    ctx.user_data["sel"] = bid
    await update.message.reply_text("✅ Bot yaratildi! Pastdagi tugmalar bilan boshqaring (▶️ Botni ishga tushirish).",
                                    reply_markup=control_menu())
    text, markup = bot_panel(get_bot(bid))
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)
    return ConversationHandler.END


async def conv_cancel(update: Update, ctx):
    ctx.user_data.pop("nb", None)
    await update.message.reply_text("Bekor qilindi.", reply_markup=main_menu(update.effective_user.id))
    return ConversationHandler.END


# ---- menyu tugmalari
async def my_bots(update: Update, ctx):
    uid = update.effective_user.id
    bots, markup = bots_list_markup(uid)
    if not bots:
        await update.message.reply_text("Sizda hali bot yo'q. «🤖 AFK BOT YARATISH» tugmasini bosing.")
        return
    await update.message.reply_text("📊 <b>Sizning botlaringiz:</b>", parse_mode="HTML", reply_markup=markup)


async def settings_menu(update: Update, ctx):
    uid = update.effective_user.id
    bots = list_bots(uid)
    if not bots:
        await update.message.reply_text("⚙️ Sozlash uchun avval bot yarating.")
        return
    rows = [[_btn(f"⚙️ {b['nick']} — {b['host']}", f"act:set:{b['id']}")] for b in bots]
    await update.message.reply_text("⚙️ <b>Sozlamalar</b>\nQaysi botning harakat sozlamalarini o'zgartirasiz?",
                                    parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def help_text(update: Update, ctx):
    await update.message.reply_text(
        "📖 <b>Qo'llanma</b>\n\n"
        "1️⃣ «🤖 AFK BOT YARATISH» — server IP, port, nik va versiyani kiriting.\n"
        "2️⃣ «📊 MENING BOTLARIM» — botni tanlang; pastda boshqaruv tugmalari chiqadi (▶️ Botni ishga tushirish va h.k.). "
        "Natija va xato sababi chatga yoziladi.\n"
        "3️⃣ Panel orqali holat, koordinata va loglarni ko'ring, yurish/sakrashni yoqing yoki o'chiring.\n\n"
        "⚠️ <b>Muhim:</b>\n• Server yoqilgan bo'lishi kerak (bot serverni yoqmaydi).\n"
        "• Bot faqat online-mode o'chirilgan (cracked ruxsat berilgan) serverlarga kira oladi; "
        "Microsoft parolini so'ramaydi.\n"
        f"• Qo'llab-quvvatlanadigan versiyalar: {esc(', '.join(SUPPORTED_VERSIONS))}.\n"
        "• Server qoidalariga rioya qiling.", parse_mode="HTML")


async def about_text(update: Update, ctx):
    await update.message.reply_text(
        f"ℹ️ <b>{BRAND}-AFK-BOT ULTRA</b>\n\nMinecraft Java AFK botlarini Telegram va veb-panel orqali "
        f"boshqarish tizimi. Telegram va veb-panel bir xil ma'lumotlar bazasi va holatdan foydalanadi.\n\n"
        f"Brend: {BRAND}", parse_mode="HTML")


# ---- inline tugmalar (bot boshqaruvi)
async def on_action(update: Update, ctx):
    q = update.callback_query
    uid = q.from_user.id
    try:
        _, action, sid = q.data.split(":", 2)
        bid = int(sid)
    except ValueError:
        await q.answer()
        return
    if action == "list":
        bots, markup = bots_list_markup(uid)
        await q.answer()
        await safe_edit(q, "📊 <b>Sizning botlaringiz:</b>" if bots else "Sizda hali bot yo'q.", markup)
        return
    bot = get_bot(bid)
    if not can_access(uid, bot):
        await q.answer("Bu bot sizga tegishli emas yoki topilmadi.", show_alert=True)
        return

    async def refresh(prefix_answer=None):
        b = get_bot(bid)
        if not b:
            return
        text, markup = bot_panel(b)
        await safe_edit(q, text, markup)

    if action == "open":
        await q.answer()
        await refresh()
        if ctx is not None and ctx.user_data.get("sel") != bid:
            ctx.user_data["sel"] = bid
            await q.message.reply_text(f"🎛 <b>{esc(bot['nick'])}</b> tanlandi. Pastdagi tugmalar bilan ham boshqarishingiz mumkin.",
                                       parse_mode="HTML", reply_markup=control_menu())
    elif action == "status":
        info = manager.info(bid)
        txt = f"{STATUS_UZ.get(bot['status'], bot['status'])}"
        try:
            st = await asyncio.to_thread(server_status, bot["host"], bot["port"])
            txt += f"\nServer: {st['version']}, {st['online']}/{st['max']} o'yinchi, {st['latency']} ms"
        except Exception:
            txt += "\nServer javob bermadi (o'chiq bo'lishi mumkin)."
        if info["connected_since"]:
            txt += f"\nDavomiyligi: {fmt_dur(time.time() - info['connected_since'])}"
        await q.answer(txt[:200], show_alert=True)
        await refresh()
    elif action in ("start", "restart"):
        await q.answer("Ishga tushirilmoqda...")

        async def _send(t):
            await q.message.reply_text(t, parse_mode="HTML")

        await start_report(_send, bid, action == "restart")
        await refresh()
    elif action == "stop":
        ok, msg = await asyncio.to_thread(manager.stop, bid)
        await q.answer(msg)
        await refresh()
    elif action in ("walk", "jump"):
        update_bot(bid, **{action: 0 if bot[action] else 1})
        await q.answer("Sozlama yangilandi.")
        await refresh()
    elif action == "pause":
        info = manager.info(bid)
        if not info["running"]:
            await q.answer("Bot ishlamayapti.", show_alert=True)
        else:
            manager.set_paused(bid, not info["paused"])
            await q.answer("Harakat to'xtatib turildi." if not info["paused"] else "Harakat davom etmoqda.")
            await refresh()
    elif action == "coords":
        pos = manager.info(bid)["pos"]
        await q.answer(f"X={pos[0]:.1f}  Y={pos[1]:.1f}  Z={pos[2]:.1f}" if pos
                       else "Koordinatalar hali mavjud emas (bot serverda emas).", show_alert=True)
    elif action == "logs":
        rows = get_logs(bid, 15)
        body = "\n".join(f"[{time.strftime('%H:%M:%S', time.localtime(r['ts']))}] {r['msg']}" for r in rows) or "Loglar yo'q."
        kb = InlineKeyboardMarkup([[_btn("🔄 Yangilash", f"act:logs:{bid}"), _btn("🧹 Tozalash", f"act:clr:{bid}")],
                                   [_btn("⬅️ Panelga qaytish", f"act:open:{bid}")]])
        await q.answer()
        await safe_edit(q, f"📜 <b>{esc(bot['nick'])}</b> — oxirgi loglar\n<pre>{esc(body)[:3500]}</pre>", kb)
    elif action == "clr":
        db.execute("DELETE FROM logs WHERE bot_id=?", (bid,))
        await q.answer("Loglar tozalandi.")
        await safe_edit(q, "📜 Loglar tozalandi.",
                        InlineKeyboardMarkup([[_btn("⬅️ Panelga qaytish", f"act:open:{bid}")]]))
    elif action == "set":
        await q.answer()
        text, markup = settings_panel(bot)
        await safe_edit(q, text, markup)
    elif action in ("int+", "int-", "spd+", "spd-"):
        if action.startswith("int"):
            val = min(120.0, max(2.0, bot["move_interval"] + (2 if action == "int+" else -2)))
            update_bot(bid, move_interval=val)
        else:
            val = round(min(1.5, max(0.2, bot["speed"] + (0.1 if action == "spd+" else -0.1))), 1)
            update_bot(bid, speed=val)
        await q.answer("Saqlandi.")
        text, markup = settings_panel(get_bot(bid))
        await safe_edit(q, text, markup)
    elif action == "del":
        await q.answer()
        await safe_edit(q, f"🗑 <b>{esc(bot['nick'])}</b> botini o'chirishni tasdiqlaysizmi? Loglar ham o'chadi.",
                        InlineKeyboardMarkup([[_btn("✅ Ha, o'chirish", f"act:delyes:{bid}"),
                                               _btn("❌ Yo'q", f"act:open:{bid}")]]))
    elif action == "delyes":
        await asyncio.to_thread(manager.stop, bid)
        delete_bot(bid)
        await q.answer("Bot o'chirildi.")
        await safe_edit(q, "🗑 Bot o'chirildi.")
    else:
        await q.answer()


async def selected_bot(update, ctx):
    uid = update.effective_user.id
    bot = get_bot(ctx.user_data.get("sel") or 0)
    if can_access(uid, bot):
        return bot
    bots = list_bots(uid)
    if len(bots) == 1:
        ctx.user_data["sel"] = bots[0]["id"]
        return bots[0]
    ctx.user_data.pop("sel", None)
    await update.message.reply_text(
        "Avval «📊 MENING BOTLARIM» dan botni tanlang." if bots else "Sizda hali bot yo'q. «🤖 AFK BOT YARATISH» ni bosing.",
        reply_markup=main_menu(uid))
    return None


def log_tail(bid, n=6):
    rows = get_logs(bid, n)
    return "\n".join(f"[{time.strftime('%H:%M:%S', time.localtime(r['ts']))}] {r['msg']}" for r in rows) or "Loglar yo'q."


async def start_report(send, bid, restart=False):
    """Botni ishga tushiradi va NATIJANI chatga yozadi (muvaffaqiyat yoki xato sababi)."""
    ok, msg = await asyncio.to_thread(manager.restart if restart else manager.start, bid)
    await send(("⏳ " + msg + " Natija kutilmoqda...") if ok else ("ℹ️ " + msg))
    if not ok:
        return
    for _ in range(30):  # ~15 soniya
        await asyncio.sleep(0.5)
        b = get_bot(bid)
        if not b or b["status"] in ("online", "error", "disconnected", "stopped"):
            break
    b = get_bot(bid)
    if b:
        extra = "" if b["status"] != "connecting" else "\n(Hali ulanmoqda, holatni «🟢 Bot holati» bilan tekshiring.)"
        await send(f"{STATUS_UZ.get(b['status'], b['status'])}{extra}\n<pre>{esc(log_tail(bid))}</pre>")


async def ctrl_handler(update: Update, ctx):
    uid = update.effective_user.id
    text = update.message.text
    if text == C_BACK:
        ctx.user_data.pop("sel", None)
        await update.message.reply_text("Asosiy menyu 👇", reply_markup=main_menu(uid))
        return
    bot = await selected_bot(update, ctx)
    if not bot:
        return
    bid = bot["id"]

    async def send(t, markup=None):
        await update.message.reply_text(t, parse_mode="HTML", reply_markup=markup)

    if text == C_START:
        await start_report(send, bid, False)
    elif text == C_RESTART:
        await start_report(send, bid, True)
    elif text == C_STOP:
        ok, msg = await asyncio.to_thread(manager.stop, bid)
        await send(("⏹ " if ok else "ℹ️ ") + msg)
    elif text == C_STATUS:
        info = manager.info(bid)
        t = f"🤖 <b>{esc(bot['nick'])}</b>\n📶 {STATUS_UZ.get(bot['status'], bot['status'])}"
        if info["connected_since"]:
            t += f"\n⏱ Davomiyligi: {fmt_dur(time.time() - info['connected_since'])}"
        try:
            st = await asyncio.to_thread(server_status, bot["host"], bot["port"])
            t += f"\n🌐 Server: {esc(st['version'])}, {st['online']}/{st['max']} o'yinchi, {st['latency']} ms"
        except Exception:
            t += "\n🌐 Server javob bermadi (o'chiq bo'lishi mumkin)."
        await send(t + f"\n<pre>{esc(log_tail(bid, 4))}</pre>")
    elif text in (C_WALK, C_JUMP):
        key = "walk" if text == C_WALK else "jump"
        new = 0 if bot[key] else 1
        update_bot(bid, **{key: new})
        await send(f"{text}: <b>{'yoqildi ✅' if new else 'o‘chirildi ❌'}</b>")
    elif text == C_COORDS:
        pos = manager.info(bid)["pos"]
        await send(f"📍 X={pos[0]:.1f}  Y={pos[1]:.1f}  Z={pos[2]:.1f}" if pos
                   else "📍 Koordinatalar hali mavjud emas (bot serverda emas).")
    elif text == C_LOGS:
        kb = InlineKeyboardMarkup([[_btn("🔄 Yangilash", f"act:logs:{bid}"), _btn("🧹 Tozalash", f"act:clr:{bid}")]])
        await send(f"📜 <b>{esc(bot['nick'])}</b> — oxirgi loglar\n<pre>{esc(log_tail(bid, 15))[:3500]}</pre>", kb)
    elif text == C_DEL:
        await send(f"🗑 <b>{esc(bot['nick'])}</b> botini o'chirishni tasdiqlaysizmi?",
                   InlineKeyboardMarkup([[_btn("✅ Ha, o'chirish", f"act:delyes:{bid}"), _btn("❌ Yo'q", f"act:open:{bid}")]]))
    elif text == C_PANEL:
        t, mk = bot_panel(bot)
        await send(t, mk)


# ---- admin panel
def admin_markup():
    return InlineKeyboardMarkup([
        [_btn("📈 Statistika", "adm:stats"), _btn("👥 Foydalanuvchilar", "adm:users")],
        [_btn("🤖 Barcha botlar", "adm:bots"), _btn("🖥 Server holati", "adm:ping")],
        [_btn("⏹ Hammasini to'xtatish", "adm:stopall"), _btn("📢 Xabar yuborish", "adm:bc")],
    ])


async def admin_panel(update: Update, ctx):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Bu bo'lim faqat admin uchun.")
        return
    await update.message.reply_text("👑 <b>ADMIN PANEL</b>", parse_mode="HTML", reply_markup=admin_markup())


async def on_admin(update: Update, ctx):
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer("Faqat admin uchun.", show_alert=True)
        return
    parts = q.data.split(":")
    action = parts[1]
    back = InlineKeyboardMarkup([[_btn("⬅️ Admin panel", "adm:home")]])
    await q.answer()
    if action == "home":
        await safe_edit(q, "👑 <b>ADMIN PANEL</b>", admin_markup())
    elif action == "stats":
        users = db.one("SELECT COUNT(*) c FROM users")["c"]
        bots = list_bots()
        online = sum(1 for b in bots if manager.is_running(b["id"]) and b["status"] == "online")
        await safe_edit(q, f"📈 <b>Statistika</b>\n\n👥 Foydalanuvchilar: {users}\n🤖 Jami botlar: {len(bots)}\n"
                           f"🟢 Ulangan: {online}\n⚪ Ulanmagan: {len(bots) - online}", back)
    elif action == "users":
        rows = db.all("SELECT * FROM users ORDER BY created_at DESC LIMIT 20")
        kb = []
        for u in rows:
            if u["tg_id"] == ADMIN_ID:
                continue
            label = f"{'✅ Blokdan chiqarish' if u['banned'] else '🚫 Bloklash'}: {u['first_name'] or u['tg_id']}"
            kb.append([_btn(label[:60], f"adm:ban:{u['tg_id']}")])
        kb.append([_btn("⬅️ Admin panel", "adm:home")])
        await safe_edit(q, f"👥 <b>Foydalanuvchilar</b> (oxirgi {len(rows)} ta)", InlineKeyboardMarkup(kb))
    elif action == "ban" and len(parts) == 3:
        tid = int(parts[2])
        if tid != ADMIN_ID:
            u = db.one("SELECT banned FROM users WHERE tg_id=?", (tid,))
            if u:
                db.execute("UPDATE users SET banned=? WHERE tg_id=?", (0 if u["banned"] else 1, tid))
                if not u["banned"]:
                    for b in list_bots(tid):
                        await asyncio.to_thread(manager.stop, b["id"])
        q.data = "adm:users"
        await on_admin(update, ctx)
    elif action == "bots":
        bots = list_bots()
        kb = [[_btn(f"{STATUS_UZ.get(b['status'], '?').split()[0]} {b['nick']} ({b['owner_id']})", f"act:open:{b['id']}")]
              for b in bots[:40]]
        kb.append([_btn("⬅️ Admin panel", "adm:home")])
        await safe_edit(q, f"🤖 <b>Barcha botlar</b> ({len(bots)} ta)", InlineKeyboardMarkup(kb))
    elif action == "ping":
        try:
            st = await asyncio.to_thread(server_status, DEFAULT_HOST, DEFAULT_PORT)
            txt = (f"🟢 <b>{DEFAULT_HOST}:{DEFAULT_PORT}</b>\nVersiya: {esc(st['version'])}\n"
                   f"O'yinchilar: {st['online']}/{st['max']}\nPing: {st['latency']} ms\nMOTD: {esc(st['motd'])}")
        except Exception as e:
            txt = f"🔴 <b>{DEFAULT_HOST}:{DEFAULT_PORT}</b> javob bermadi.\n{esc(str(e))}"
        await safe_edit(q, txt, back)
    elif action == "stopall":
        n = await asyncio.to_thread(manager.stop_all)
        await safe_edit(q, f"⏹ {n} ta bot to'xtatildi.", back)


async def bc_start(update: Update, ctx):
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer("Faqat admin uchun.", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    await q.message.reply_text("📢 Barcha foydalanuvchilarga yuboriladigan xabar matnini yozing.\nBekor qilish: /cancel",
                               reply_markup=ReplyKeyboardMarkup([[B_CANCEL]], resize_keyboard=True))
    return BC_TEXT


async def bc_send(update: Update, ctx):
    text = update.message.text
    users = db.all("SELECT tg_id FROM users WHERE banned=0")
    sent = 0
    for u in users:
        try:
            await ctx.bot.send_message(u["tg_id"], f"📢 <b>{BRAND}</b>\n\n{esc(text)}", parse_mode="HTML")
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"✅ {sent}/{len(users)} ta foydalanuvchiga yuborildi.", reply_markup=main_menu(ADMIN_ID))
    return ConversationHandler.END


async def tg_error(update, ctx):
    if isinstance(ctx.error, Conflict):
        TG["error"] = "Conflict: shu token bilan boshqa joyda ham bot ishlayapti"
        logger.error("Telegram Conflict: shu token bilan boshqa joyda (boshqa kompyuter, Render, eski jarayon) "
                     "bot ishlayapti. Faqat bittasini qoldiring.")
        return
    logger.error("Telegram xatolik: %s", ctx.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("⚠️ Kutilmagan xatolik yuz berdi. Keyinroq qayta urinib ko'ring.")
    except Exception:
        pass


def build_application():
    async def post_init(application):
        TG["loop"] = asyncio.get_running_loop()
        TG["status"], TG["error"] = "ishlayapti", ""
        logger.info("Telegram bot ishga tushdi: @%s — unga /start yuboring", TG["username"] or "?")

    application = Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(post_init).build()
    TG["app"] = application
    application.add_handler(TypeHandler(Update, tg_gate), group=-1)

    menu_filter = filters.Text(MENU_BUTTONS + CTRL_BUTTONS)
    fallbacks = [CommandHandler("cancel", conv_cancel), MessageHandler(filters.Text([B_CANCEL]), conv_cancel),
                 MessageHandler(menu_filter, conv_cancel)]
    txt = filters.TEXT & ~filters.COMMAND & ~menu_filter & ~filters.Text([B_CANCEL])
    application.add_handler(ConversationHandler(
        entry_points=[MessageHandler(filters.Text([B_NEW]), nb_start), CommandHandler("newbot", nb_start)],
        states={S_IP: [MessageHandler(txt, nb_ip)], S_PORT: [MessageHandler(txt, nb_port)],
                S_NICK: [MessageHandler(txt, nb_nick)], S_VER: [MessageHandler(txt, nb_ver)],
                S_CONF: [MessageHandler(filters.Text([B_OK]), nb_confirm)]},
        fallbacks=fallbacks, name="newbot", persistent=False))
    application.add_handler(ConversationHandler(
        entry_points=[CallbackQueryHandler(bc_start, pattern=r"^adm:bc$")],
        states={BC_TEXT: [MessageHandler(txt, bc_send)]}, fallbacks=fallbacks, name="broadcast", persistent=False))

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("menu", show_menu))
    application.add_handler(MessageHandler(filters.Text([B_MY]), my_bots))
    application.add_handler(MessageHandler(filters.Text([B_SET]), settings_menu))
    application.add_handler(MessageHandler(filters.Text([B_HELP]), help_text))
    application.add_handler(MessageHandler(filters.Text([B_ABOUT]), about_text))
    application.add_handler(MessageHandler(filters.Text([B_ADMIN]), admin_panel))
    application.add_handler(MessageHandler(filters.Text(CTRL_BUTTONS), ctrl_handler))
    application.add_handler(CallbackQueryHandler(on_action, pattern=r"^act:"))
    application.add_handler(CallbackQueryHandler(on_admin, pattern=r"^adm:"))
    application.add_error_handler(tg_error)
    return application


def tg_check_token():
    """Token to'g'riligini va Telegram API ga ulanishni tekshiradi (tokenni logga yozmaydi)."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getMe", timeout=15) as r:
            return True, json.loads(r.read()).get("result", {}).get("username", "")
    except urllib.error.HTTPError as e:
        return False, "TOKEN_INVALID" if e.code in (401, 404) else f"HTTP {e.code}"
    except Exception as e:
        return False, f"NET:{e.__class__.__name__}"


def run_telegram():
    delay = 5
    while True:
        TG["status"] = "tekshirilmoqda"
        ok, info = tg_check_token()
        if not ok and info == "TOKEN_INVALID":
            TG["status"], TG["error"] = "xato", "Token noto'g'ri"
            logger.error("TELEGRAM_BOT_TOKEN noto'g'ri yoki bekor qilingan. @BotFather dan tokenni qayta tekshiring.")
            return
        if not ok:
            TG["status"], TG["error"] = "ulanmagan", f"Telegram API ga ulanib bo'lmadi ({info})"
            logger.error("Telegram API ga ulanib bo'lmadi (%s). %s soniyadan keyin qayta uriniladi.", info, delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)
            continue
        TG["username"] = info
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            application = build_application()
            application.run_polling(stop_signals=None, close_loop=False, drop_pending_updates=True)
            return
        except Exception as e:
            TG["status"], TG["error"] = "xato", f"Polling to'xtadi: {e.__class__.__name__}"
            logger.exception("Telegram polling to'xtadi, 15 soniyadan keyin qayta uriniladi")
        finally:
            TG["loop"] = None
            try:
                loop.close()
            except Exception:
                pass
        time.sleep(15)


# ============================================================================
# 8. FLASK VEB-PANEL (API + xavfsizlik)
# ============================================================================
app = Flask(__name__)
LOGIN_ATTEMPTS: dict[str, list] = {}
LOGIN_LOCK = threading.Lock()


def configure_app():
    key = get_setting("secret_key")
    if not key:
        key = secrets.token_hex(32)
        set_setting("secret_key", key)
    app.secret_key = key
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=COOKIE_SECURE, PERMANENT_SESSION_LIFETIME=12 * 3600,
                      MAX_CONTENT_LENGTH=64 * 1024)


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


@app.before_request
def _csrf_guard():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf") or ""
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            return jsonify(error="CSRF tekshiruvi muvaffaqiyatsiz. Sahifani yangilang."), 403


@app.after_request
def _headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                                "connect-src 'self'; frame-ancestors 'none'")
    return resp


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("auth"):
            if request.path.startswith("/api/"):
                return jsonify(error="Avtorizatsiya talab qilinadi."), 401
            return redirect("/login")
        return f(*a, **kw)
    return wrapper


@app.errorhandler(Exception)
def _err(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify(error=e.description), e.code
        return e
    logger.exception("Veb xatolik")
    return jsonify(error="Ichki xatolik yuz berdi."), 500


def bot_view(b):
    info = manager.info(b["id"])
    status = b["status"]
    if not info["running"] and status in ("online", "connecting"):
        status = "stopped"
    return {"id": b["id"], "owner_id": b["owner_id"], "nick": b["nick"], "host": b["host"], "port": b["port"],
            "version": b["version"], "status": status, "connected_since": info["connected_since"],
            "walk": bool(b["walk"]), "jump": bool(b["jump"]), "speed": b["speed"], "interval": b["move_interval"],
            "paused": info["paused"], "pos": info["pos"], "running": info["running"],
            "compat": compat(b["version"])[2]}


def get_bot_or_404(bid):
    b = get_bot(bid)
    if not b:
        abort(404, description="Bot topilmadi.")
    return b


@app.route("/login", methods=["GET", "POST"])
def login():
    token = csrf_token()
    error = ""
    if request.method == "POST":
        ip = request.remote_addr or "?"
        now = time.time()
        with LOGIN_LOCK:
            tries = [t for t in LOGIN_ATTEMPTS.get(ip, []) if now - t < 300]
            LOGIN_ATTEMPTS[ip] = tries
            blocked = len(tries) >= 5
        if blocked:
            error = "Juda ko'p urinish. 5 daqiqadan keyin qayta urinib ko'ring."
        elif not DASHBOARD_PASSWORD:
            error = "DASHBOARD_PASSWORD o'rnatilmagan. Server sozlamalarini tekshiring."
        elif secrets.compare_digest(request.form.get("password", "").encode(), DASHBOARD_PASSWORD.encode()):
            session.clear()
            session["auth"] = True
            session.permanent = True
            csrf_token()
            return redirect("/")
        else:
            with LOGIN_LOCK:
                LOGIN_ATTEMPTS[ip].append(now)
            error = "Parol noto'g'ri."
    return Response(LOGIN_HTML.replace("__CSRF__", token).replace("__ERROR__", html.escape(error)),
                    mimetype="text/html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.get("/")
@login_required
def index():
    return Response(APP_HTML.replace("__CSRF__", csrf_token()).replace("__ADMIN__", str(ADMIN_ID))
                    .replace("__VERSIONS__", json.dumps(SUPPORTED_VERSIONS))
                    .replace("__DEFAULTS__", json.dumps({"host": DEFAULT_HOST, "port": DEFAULT_PORT,
                                                         "nick": DEFAULT_NICK, "version": DEFAULT_VERSION})),
                    mimetype="text/html")


@app.get("/health")
def health():
    """Ochiq diagnostika (maxfiy ma'lumotsiz): Telegram bot ishga tushganini tekshirish uchun."""
    return jsonify(telegram=TG["status"], username=TG["username"], error=TG["error"], ptb_installed=HAVE_PTB,
                   token_set=bool(TELEGRAM_BOT_TOKEN))


@app.get("/api/state")
@login_required
def api_state():
    bots = [bot_view(b) for b in list_bots()]
    last = db.one("SELECT ts,msg FROM logs ORDER BY id DESC LIMIT 1")
    online = sum(1 for b in bots if b["status"] == "online")
    return jsonify(bots=bots, stats={
        "total": len(bots), "online": online, "offline": len(bots) - online,
        "servers": len({(b["host"], b["port"]) for b in bots}),
        "last": last}, telegram={"status": TG["status"], "username": TG["username"], "error": TG["error"]})


@app.get("/api/compat")
@login_required
def api_compat():
    v = (request.args.get("version") or "").strip().lower()
    if v != "auto" and not VER_RE.match(v):
        return jsonify(error="Versiya noto'g'ri."), 400
    _, ok, msg = compat(v)
    return jsonify(ok=ok, message=msg)


@app.post("/api/bots")
@login_required
def api_create():
    data = request.get_json(silent=True) or {}
    clean, err = validate_bot_input(data.get("host"), data.get("port"), data.get("nick"), data.get("version"))
    if err:
        return jsonify(error=err), 400
    try:
        bid = create_bot(ADMIN_ID, **clean)
    except sqlite3.IntegrityError:
        return jsonify(error="Bunday bot allaqachon mavjud."), 409
    log_event(bid, "Bot sozlandi")
    return jsonify(bot=bot_view(get_bot(bid))), 201


@app.post("/api/bots/<int:bid>/<action>")
@login_required
def api_action(bid, action):
    get_bot_or_404(bid)
    if action == "start":
        ok, msg = manager.start(bid)
    elif action == "stop":
        ok, msg = manager.stop(bid)
    elif action == "restart":
        ok, msg = manager.restart(bid)
    elif action in ("pause", "resume"):
        ok = manager.set_paused(bid, action == "pause")
        msg = "Bajarildi." if ok else "Bot ishlamayapti."
    else:
        abort(404, description="Noma'lum amal.")
    return jsonify(ok=ok, message=msg), (200 if ok else 409)


@app.post("/api/bots/<int:bid>/settings")
@login_required
def api_settings(bid):
    get_bot_or_404(bid)
    d = request.get_json(silent=True) or {}
    upd = {}
    try:
        if "walk" in d:
            upd["walk"] = 1 if d["walk"] else 0
        if "jump" in d:
            upd["jump"] = 1 if d["jump"] else 0
        if "speed" in d:
            s = float(d["speed"])
            if not 0.2 <= s <= 1.5:
                return jsonify(error="Tezlik 0.2 dan 1.5 gacha bo'lishi kerak."), 400
            upd["speed"] = s
        if "interval" in d:
            i = float(d["interval"])
            if not 2 <= i <= 120:
                return jsonify(error="Interval 2 dan 120 soniyagacha bo'lishi kerak."), 400
            upd["move_interval"] = i
    except (TypeError, ValueError):
        return jsonify(error="Qiymat noto'g'ri."), 400
    update_bot(bid, **upd)
    return jsonify(bot=bot_view(get_bot(bid)))


@app.delete("/api/bots/<int:bid>")
@login_required
def api_delete(bid):
    get_bot_or_404(bid)
    manager.stop(bid)
    delete_bot(bid)
    return jsonify(ok=True)


@app.get("/api/bots/<int:bid>/logs")
@login_required
def api_logs(bid):
    get_bot_or_404(bid)
    return jsonify(logs=get_logs(bid, 200))


@app.delete("/api/bots/<int:bid>/logs")
@login_required
def api_clear_logs(bid):
    get_bot_or_404(bid)
    db.execute("DELETE FROM logs WHERE bot_id=?", (bid,))
    return jsonify(ok=True)


@app.get("/api/events")
@login_required
def api_events():
    q = hub.subscribe()

    def gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    yield f"data: {json.dumps(q.get(timeout=15))}\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            hub.unsubscribe(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ============================================================================
# 9. HTML / CSS / JS (hammasi app.py ichida)
# ============================================================================
BASE_CSS = """
:root{--bg:#07070a;--bg2:#101015;--card:rgba(255,255,255,.045);--line:rgba(255,255,255,.09);--red:#ff2d3d;--red2:#b4101e;
--silver:#d5d9e0;--mute:#8b909b;--ok:#2ee59d;--warn:#ffb020;color-scheme:dark}
*{box-sizing:border-box;margin:0}
body{font-family:Inter,"Segoe UI",system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--silver);min-height:100vh;overflow-x:hidden}
body::before,body::after{content:"";position:fixed;width:520px;height:520px;border-radius:50%;filter:blur(120px);opacity:.28;z-index:0;pointer-events:none;animation:drift 18s ease-in-out infinite alternate}
body::before{background:var(--red2);top:-160px;left:-120px}
body::after{background:#394055;bottom:-200px;right:-120px;animation-delay:-9s}
@keyframes drift{to{transform:translate(90px,70px) scale(1.15)}}
.glass{background:var(--card);border:1px solid var(--line);border-radius:18px;backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);box-shadow:0 10px 40px rgba(0,0,0,.35)}
.btn{border:1px solid var(--line);background:rgba(255,255,255,.06);color:var(--silver);padding:9px 14px;border-radius:11px;cursor:pointer;font-weight:600;font-size:13px;transition:.2s;position:relative;overflow:hidden}
.btn:hover{transform:translateY(-1px);border-color:rgba(255,255,255,.25)}
.btn.red{background:linear-gradient(135deg,var(--red),var(--red2));border:0;color:#fff;box-shadow:0 6px 22px rgba(255,45,61,.35)}
.btn.red::after{content:"";position:absolute;inset:0;background:linear-gradient(110deg,transparent 30%,rgba(255,255,255,.28) 50%,transparent 70%);transform:translateX(-120%);transition:.6s}
.btn.red:hover::after{transform:translateX(120%)}
.btn.sm{padding:6px 10px;font-size:12px}
input,select{width:100%;background:rgba(0,0,0,.4);border:1px solid var(--line);border-radius:11px;color:var(--silver);padding:11px 13px;font-size:14px;outline:0;transition:.2s}
input:focus,select:focus{border-color:var(--red);box-shadow:0 0 0 3px rgba(255,45,61,.18)}
label{font-size:12px;color:var(--mute);display:block;margin:12px 0 6px;letter-spacing:.04em;text-transform:uppercase}
"""

LOGIN_HTML = """<!doctype html><html lang="uz"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MindStudio — Kirish</title><style>""" + BASE_CSS + """
.wrap{position:relative;z-index:1;min-height:100vh;display:grid;place-items:center;padding:20px}
.box{width:100%;max-width:400px;padding:36px;animation:in .6s ease}
@keyframes in{from{opacity:0;transform:translateY(18px)}}
h1{font-size:26px;color:#fff;margin-bottom:4px}h1 b{color:var(--red)}p{color:var(--mute);font-size:13px;margin-bottom:10px}
.err{color:#ff6b76;font-size:13px;margin-top:12px;min-height:18px}
</style></head><body><div class="wrap"><form class="box glass" method="post" action="/login">
<h1>Mind<b>Studio</b> AFK</h1><p>Boshqaruv paneliga kirish</p>
<input type="hidden" name="csrf" value="__CSRF__">
<label>Parol</label><input type="password" name="password" autofocus required autocomplete="current-password">
<button class="btn red" style="width:100%;margin-top:18px;padding:12px">Kirish</button>
<div class="err">__ERROR__</div></form></div></body></html>"""

APP_HTML = """<!doctype html><html lang="uz"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MindStudio AFK Boshqaruv</title><style>""" + BASE_CSS + """
.app{position:relative;z-index:1;display:grid;grid-template-columns:230px 1fr;min-height:100vh}
nav{padding:22px 16px;border-right:1px solid var(--line);background:rgba(8,8,12,.7);position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:6px}
.logo{font-size:20px;font-weight:800;color:#fff;margin:0 8px 22px}.logo b{color:var(--red)}.logo small{display:block;font-size:10px;color:var(--mute);letter-spacing:.2em;font-weight:500}
nav a{display:flex;gap:10px;align-items:center;padding:11px 12px;border-radius:12px;color:var(--mute);text-decoration:none;font-weight:600;font-size:14px;cursor:pointer;transition:.2s}
nav a svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:1.8}
nav a:hover{background:rgba(255,255,255,.05);color:#fff}
nav a.on{background:linear-gradient(135deg,rgba(255,45,61,.22),rgba(255,45,61,.05));color:#fff;box-shadow:inset 3px 0 0 var(--red)}
.sp{flex:1}
main{padding:30px;max-width:1200px;width:100%}
h2{font-size:24px;color:#fff;margin-bottom:4px}.sub{color:var(--mute);font-size:13px;margin-bottom:22px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:14px;margin-bottom:22px}
.stat{padding:20px;animation:in .5s ease both}.stat .n{font-size:34px;font-weight:800;color:#fff}.stat .l{font-size:12px;color:var(--mute);text-transform:uppercase;letter-spacing:.06em}
.stat.red .n{color:var(--red)}.stat .t{font-size:13px;margin-top:6px;color:var(--silver);word-break:break-word}
@keyframes in{from{opacity:0;transform:translateY(14px)}}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:16px}
.bot{padding:20px;transition:.25s;animation:in .5s ease both}.bot:hover{transform:translateY(-4px);border-color:rgba(255,45,61,.45)}
.bot h3{color:#fff;font-size:18px;display:flex;justify-content:space-between;align-items:center;gap:8px}
.kv{display:grid;grid-template-columns:auto 1fr;gap:5px 14px;font-size:13px;margin:14px 0}.kv span:nth-child(odd){color:var(--mute)}
.badge{font-size:11px;padding:4px 10px;border-radius:99px;font-weight:700;display:inline-flex;gap:6px;align-items:center;border:1px solid var(--line)}
.badge i{width:7px;height:7px;border-radius:50%;background:var(--mute)}
.badge.online{color:var(--ok);border-color:rgba(46,229,157,.4)}.badge.online i{background:var(--ok);animation:pulse 1.6s infinite}
.badge.connecting{color:var(--warn)}.badge.connecting i{background:var(--warn);animation:pulse 1s infinite}
.badge.error{color:#ff6b76}.badge.error i{background:#ff6b76}.badge.disconnected{color:var(--warn)}
@keyframes pulse{50%{box-shadow:0 0 0 6px transparent;opacity:.5}}
.acts{display:flex;flex-wrap:wrap;gap:7px}
.form{padding:26px;max-width:560px}.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.hint{font-size:12px;margin-top:6px;color:var(--mute)}.hint.bad{color:var(--warn)}.hint.ok{color:var(--ok)}
.feed{padding:8px;max-height:65vh;overflow:auto}.ev{padding:9px 12px;border-bottom:1px solid var(--line);font-size:13px;display:flex;gap:10px;animation:in .3s ease}
.ev time{color:var(--mute);font-variant-numeric:tabular-nums}.ev b{color:#fff}.ev.error{color:#ff8b94}.ev.warn{color:var(--warn)}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.7);display:none;place-items:center;z-index:50;padding:16px}.modal.on{display:grid}
.modal .glass{width:100%;max-width:720px;padding:22px;background:#0d0d12}
pre{background:#000;border:1px solid var(--line);border-radius:12px;padding:12px;max-height:50vh;overflow:auto;font-size:12px;line-height:1.6;margin:14px 0;white-space:pre-wrap}
.toast{position:fixed;right:18px;bottom:18px;padding:12px 18px;border-radius:12px;background:#15151b;border:1px solid var(--red);color:#fff;z-index:99;font-size:14px;animation:in .3s}
.empty{padding:50px;text-align:center;color:var(--mute)}
@media(max-width:800px){.app{grid-template-columns:1fr}nav{position:fixed;bottom:0;top:auto;height:auto;flex-direction:row;z-index:20;width:100%;border-top:1px solid var(--line);border-right:0;padding:8px;justify-content:space-around}
.logo,.sp,nav form{display:none}nav a{flex-direction:column;font-size:10px;padding:6px 8px;gap:3px}main{padding:18px 14px 100px}.row{grid-template-columns:1fr}}
</style></head><body><div class="app">
<nav><div class="logo">Mind<b>Studio</b><small>AFK BOSHQARUV</small></div>
<a data-p="home"><svg viewBox="0 0 24 24"><path d="M3 11l9-8 9 8v10H3z"/></svg>Bosh sahifa</a>
<a data-p="bots"><svg viewBox="0 0 24 24"><rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 3v4M9 13h.01M15 13h.01"/></svg>Mening botlarim</a>
<a data-p="new"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 8v8M8 12h8"/></svg>Yangi bot</a>
<a data-p="mon"><svg viewBox="0 0 24 24"><path d="M3 12h4l3-8 4 16 3-8h4"/></svg>Monitoring</a>
<div class="sp"></div><form method="post" action="/logout"><input type="hidden" name="csrf" value="__CSRF__"><button class="btn" style="width:100%">Chiqish</button></form></nav>
<main id="main"></main></div>
<div class="modal" id="modal"><div class="glass"><h3 id="mt" style="color:#fff"></h3><pre id="mp"></pre>
<div class="acts"><button class="btn sm" id="mr">🔄 Yangilash</button><button class="btn sm" id="mc">🧹 Loglarni tozalash</button><button class="btn sm" id="mx">Yopish</button></div></div></div>
<script>
const CSRF="__CSRF__",ADMIN="__ADMIN__",VERS=__VERSIONS__,DEF=__DEFAULTS__;
const ST={stopped:"To'xtatilgan",connecting:"Ulanmoqda",online:"Ulangan",error:"Xatolik",disconnected:"Uzilgan"};
let S={bots:[],stats:{}},page=location.hash.slice(1)||"home",feed=[],logBot=null,t0=null;
const $=s=>document.querySelector(s);
function h(tag,a={},...k){const e=document.createElement(tag);for(const[x,v]of Object.entries(a)){if(x==="class")e.className=v;else if(x.startsWith("on"))e.addEventListener(x.slice(2),v);else e.setAttribute(x,v)}
for(const c of k.flat()){if(c==null)continue;e.append(c.nodeType?c:document.createTextNode(String(c)))}return e}
async function api(p,m="GET",b){const r=await fetch(p,{method:m,credentials:"same-origin",headers:{"Content-Type":"application/json","X-CSRF-Token":CSRF},body:b?JSON.stringify(b):undefined});
let d={};try{d=await r.json()}catch(e){}if(r.status===401){location="/login";throw new Error("auth")}if(!r.ok)throw new Error(d.error||d.message||"Xatolik yuz berdi");return d}
function toast(m){const t=h("div",{class:"toast"},m);document.body.append(t);setTimeout(()=>t.remove(),3200)}
const tm=ts=>new Date(ts*1000).toLocaleTimeString("uz-UZ",{hour12:false});
function dur(s){s=Math.max(0,Math.floor(s));const H=Math.floor(s/3600),M=Math.floor(s%3600/60),X=s%60;return H?`${H}s ${M}d ${X}s`:M?`${M}d ${X}s`:`${X}s`}
async function load(){const d=await api("/api/state");S=d;render()}
async function act(id,a){try{const r=await api(`/api/bots/${id}/${a}`,"POST");toast(r.message);setTimeout(load,700)}catch(e){toast(e.message)}}
async function setx(id,o){try{await api(`/api/bots/${id}/settings`,"POST",o);load()}catch(e){toast(e.message)}}
async function del(id,n){if(!confirm(n+" botini o'chirasizmi?"))return;try{await api(`/api/bots/${id}`,"DELETE");toast("Bot o'chirildi");load()}catch(e){toast(e.message)}}
async function showLogs(id,nick){logBot=id;$("#mt").textContent="📜 "+nick+" — loglar";$("#modal").classList.add("on");
try{const d=await api(`/api/bots/${id}/logs`);$("#mp").textContent=d.logs.map(l=>`[${tm(l.ts)}] ${l.msg}`).join("\\n")||"Loglar yo'q.";$("#mp").scrollTop=1e9}catch(e){toast(e.message)}}
$("#mx").onclick=()=>{$("#modal").classList.remove("on");logBot=null};
$("#mr").onclick=()=>{const b=S.bots.find(x=>x.id===logBot);if(b)showLogs(b.id,b.nick)};
$("#mc").onclick=async()=>{if(!logBot)return;await api(`/api/bots/${logBot}/logs`,"DELETE");$("#mp").textContent="Loglar tozalandi.";toast("Loglar tozalandi")};
function badge(s){return h("span",{class:"badge "+s},h("i"),ST[s]||s)}
function card(b){const u=h("span",{class:"up","data-since":b.connected_since||""},b.connected_since?dur(Date.now()/1000-b.connected_since):"—");
return h("div",{class:"bot glass"},h("h3",{},"🤖 "+b.nick,badge(b.status)),
h("div",{class:"kv"},h("span",{},"Server"),h("span",{},b.host),h("span",{},"Port"),h("span",{},b.port),h("span",{},"Versiya"),h("span",{},b.version),
h("span",{},"Davomiyligi"),u,h("span",{},"Koordinata"),h("span",{},b.pos?b.pos.map(x=>x.toFixed(1)).join(", "):"—"),h("span",{},"Egasi (TG ID)"),h("span",{},b.owner_id)),
h("div",{class:"acts"},h("button",{class:"btn red sm",onclick:()=>act(b.id,"start")},"▶ Ishga tushirish"),h("button",{class:"btn sm",onclick:()=>act(b.id,"stop")},"⏹ To'xtatish"),
h("button",{class:"btn sm",onclick:()=>act(b.id,"restart")},"🔄 Qayta ulash"),h("button",{class:"btn sm",onclick:()=>showLogs(b.id,b.nick)},"📜 Loglar")),
h("div",{class:"acts",style:"margin-top:8px"},h("button",{class:"btn sm",onclick:()=>setx(b.id,{walk:!b.walk})},"🚶 Yurish "+(b.walk?"✅":"❌")),
h("button",{class:"btn sm",onclick:()=>setx(b.id,{jump:!b.jump})},"🦘 Sakrash "+(b.jump?"✅":"❌")),
h("button",{class:"btn sm",onclick:()=>act(b.id,b.paused?"resume":"pause")},b.paused?"▶ Davom":"⏸ Pauza"),
h("button",{class:"btn sm",onclick:()=>del(b.id,b.nick)},"🗑")))}
function home(){const s=S.stats,l=s.last;return h("div",{},h("h2",{},"Bosh sahifa"),h("p",{class:"sub"},"Barcha botlar umumiy ko'rinishi (Telegram bilan bir xil holat)"),
h("div",{class:"stats"},[["Jami botlar",s.total,"red"],["Ulangan botlar",s.online,""],["Ulanmagan botlar",s.offline,""],["Jami serverlar",s.servers,""]].map(x=>h("div",{class:"stat glass "+x[2]},h("div",{class:"n"},x[1]??0),h("div",{class:"l"},x[0]))),
h("div",{class:"stat glass"},h("div",{class:"l"},"Telegram bot"),h("div",{class:"t"},(S.telegram?.status||"?")+(S.telegram?.username?" (@"+S.telegram.username+")":"")+(S.telegram?.error?" — "+S.telegram.error:""))),
h("div",{class:"stat glass"},h("div",{class:"l"},"Oxirgi faoliyat"),h("div",{class:"t"},l?`${tm(l.ts)} — ${l.msg}`:"Hali faoliyat yo'q"))),
S.bots.length?h("div",{class:"grid"},S.bots.slice(0,3).map(card)):h("div",{class:"empty glass"},"Hali bot yo'q. «Yangi bot» bo'limidan yarating."))}
function bots(){return h("div",{},h("h2",{},"Mening botlarim"),h("p",{class:"sub"},"Har bir bot uchun alohida boshqaruv"),
S.bots.length?h("div",{class:"grid"},S.bots.map(card)):h("div",{class:"empty glass"},"Hali bot yo'q."))}
function form(){const f={};const mk=(k,l,v,t="text")=>{f[k]=h("input",{type:t,value:v,id:"f_"+k,autocomplete:"off"});return h("div",{},h("label",{},l),f[k])};
const sel=h("select",{id:"f_version"},[h("option",{value:"auto"},"auto (serverdan aniqlash)"),h("option",{value:DEF.version},DEF.version+" (standart)"),...VERS.map(v=>h("option",{value:v},v))]);
const hint=h("div",{class:"hint"},"");
const chk=async()=>{try{const r=await api("/api/compat?version="+encodeURIComponent(sel.value));hint.textContent=r.message;hint.className="hint "+(r.ok===false?"bad":"ok")}catch(e){}};sel.onchange=chk;setTimeout(chk,0);
const go=async()=>{const b={host:f.host.value.trim(),port:f.port.value.trim(),nick:f.nick.value.trim(),version:sel.value};
if(!/^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$/.test(b.host))return toast("Server IP/manzili noto'g'ri");
const p=+b.port;if(!(p>=1&&p<=65535))return toast("Port 1-65535 oralig'ida bo'lishi kerak");
if(!/^[A-Za-z0-9_]{3,16}$/.test(b.nick))return toast("Nik 3-16 belgi: harf, raqam, _");
try{await api("/api/bots","POST",b);toast("✅ Bot yaratildi");location.hash="bots";await load()}catch(e){toast(e.message)}};
return h("div",{},h("h2",{},"Yangi bot yaratish"),h("p",{class:"sub"},"Minecraft Java serveri ma'lumotlarini kiriting"),
h("div",{class:"form glass"},mk("host","Server IP",DEF.host),h("div",{class:"row"},mk("port","Server porti",DEF.port,"number"),mk("nick","Bot niki",DEF.nick)),
h("label",{},"Minecraft versiyasi"),sel,hint,h("button",{class:"btn red",style:"width:100%;margin-top:20px;padding:12px",onclick:go},"Botni yaratish")))}
function mon(){const box=h("div",{class:"feed glass",id:"feed"});feed.forEach(e=>box.append(evRow(e)));if(!feed.length)box.append(h("div",{class:"empty"},"Real vaqt hodisalari shu yerda ko'rinadi..."));
return h("div",{},h("h2",{},"Bot monitoringi"),h("p",{class:"sub"},"Jonli hodisalar (SSE)"),box)}
function evRow(e){return h("div",{class:"ev "+e.level},h("time",{},tm(e.ts)),h("b",{},e.nick),h("span",{},e.msg))}
function render(){document.querySelectorAll("nav a").forEach(a=>a.classList.toggle("on",a.dataset.p===page));
const m=$("#main");if(page==="new"&&m.firstChild&&m.dataset.p==="new"&&document.activeElement&&m.contains(document.activeElement))return;
m.dataset.p=page;m.replaceChildren({home,bots,new:form,mon}[page]?.()||home())}
document.querySelectorAll("nav a").forEach(a=>a.onclick=()=>{location.hash=a.dataset.p});
addEventListener("hashchange",()=>{page=location.hash.slice(1)||"home";render()});
let timer=null;const later=()=>{clearTimeout(timer);timer=setTimeout(load,400)};
function sse(){const es=new EventSource("/api/events");es.onmessage=m=>{const e=JSON.parse(m.data);
if(e.type==="log"){feed.push(e);if(feed.length>200)feed.shift();const f=$("#feed");if(f){const em=f.querySelector(".empty");em&&em.remove();f.append(evRow(e));f.scrollTop=1e9}
if(logBot===e.bot_id){$("#mp").textContent+=`\\n[${tm(e.ts)}] ${e.msg}`;$("#mp").scrollTop=1e9}}
if(e.type==="status"||(e.type==="log"&&page!=="new"))later()}}
setInterval(()=>document.querySelectorAll(".up").forEach(u=>{const s=+u.dataset.since;if(s)u.textContent=dur(Date.now()/1000-s)}),1000);
load();sse();
</script></body></html>"""


# ============================================================================
# 10. ISHGA TUSHIRISH
# ============================================================================
_BOOT_LOCK = threading.Lock()
_BOOTED = False


def bootstrap():
    """Bir marta ishga tushiradi: baza, sozlamalar, Telegram oqimi (python app.py ham, gunicorn ham)."""
    global _BOOTED
    with _BOOT_LOCK:
        if _BOOTED:
            return
        _BOOTED = True
    init_db(DB_PATH)
    configure_app()
    db.execute("UPDATE bots SET status='stopped'")  # oldingi jarayondan qolgan holatlarni tozalash
    if not DASHBOARD_PASSWORD:
        logger.warning("DASHBOARD_PASSWORD o'rnatilmagan: veb-panelga kirish o'chirilgan.")
    if not HAVE_PTB:
        TG["status"], TG["error"] = "xato", "python-telegram-bot o'rnatilmagan"
        logger.error("python-telegram-bot 21.x o'rnatilmagan yoki eski versiya: pip install -U -r requirements.txt")
    elif not TELEGRAM_BOT_TOKEN:
        TG["status"], TG["error"] = "o'chiq", "TELEGRAM_BOT_TOKEN o'rnatilmagan"
        logger.error("TELEGRAM_BOT_TOKEN o'rnatilmagan: Telegram bot ishga tushmaydi, faqat veb-panel ishlaydi.")
    else:
        threading.Thread(target=run_telegram, daemon=True, name="telegram").start()


def main():
    bootstrap()
    logger.info("Veb-panel: http://%s:%s", HOST, PORT)
    try:
        app.run(host=HOST, port=PORT, threaded=True, use_reloader=False)
    finally:
        manager.stop_all()


if __name__ == "__main__":
    main()
elif os.environ.get("MINDSTUDIO_AUTOSTART", "1") == "1":
    bootstrap()  # gunicorn app:app -w 1 --threads 8 uchun
