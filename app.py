# -*- coding: utf-8 -*-
"""MindStudio AFK Boshqaruv - Minecraft Java (oflayn rejim) AFK bot menejeri. Muallif: MindStudio.
Faqat bot ulanishiga ruxsat beradigan serverlar uchun. Aternos cheklovlarini aylanib o'tish YO'Q.
Qo'llab-quvvatlanadigan versiyalar: 1.8.9 (protokol 47) dan 26.3 (protokol 777) gacha."""
import atexit, functools, hashlib, hmac, ipaddress, json, math, os, random, re, secrets
import socket, struct, threading, time, urllib.request, uuid, zlib
from collections import deque
from flask import Flask, request, session, redirect, render_template_string
from flask_socketio import SocketIO, emit
from werkzeug.middleware.proxy_fix import ProxyFix

PORT = int(os.environ.get("PORT", "5000"))
DATA_FILE = os.environ.get("DATA_FILE", "bots.json")
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE_HOSTS") == "1"
SETTINGS_FILE = os.environ.get("SETTINGS_FILE", "settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f: d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError: return {}
    except (OSError, ValueError) as e: print("[OGOHLANTIRISH] settings.json o'qilmadi:", e, flush=True); return {}


SET = load_settings()
_a, _p = SET.get("auth") if isinstance(SET.get("auth"), dict) else {}, SET.get("selfPing") if isinstance(SET.get("selfPing"), dict) else {}
AUTH_PW = (os.environ.get("AUTH_PASSWORD") or str(_a.get("password") or "")) if _a.get("enabled", True) else ""   # avto /register /login paroli
PING_URL = os.environ.get("SELF_PING_URL") or str(_p.get("url") or "") or os.environ.get("RENDER_EXTERNAL_URL") or ""
PING_EVERY = max(60, int(_p.get("intervalSeconds") or 600)) if _p.get("enabled", True) else 0
# ===== SHU YERGA O'Z SERVERINGIZ MANZILINI YOZING (yoki Render'da SERVER_HOST / SERVER_PORT o'zgaruvchilarini qo'ying) =====
SERVER_HOST = os.environ.get("SERVER_HOST") or str(SET.get("host") or "") or "deko-team.aternos.me"   # server manzili
SERVER_PORT = int(os.environ.get("SERVER_PORT") or SET.get("port") or 26569)    # Aternos porti
# ==========================================================================================================
PASSWORD = os.environ.get("DASHBOARD_PASSWORD")
if not PASSWORD:
    PASSWORD = secrets.token_urlsafe(10)
    print(f"[OGOHLANTIRISH] DASHBOARD_PASSWORD o'rnatilmagan. Vaqtinchalik parol: {PASSWORD}", flush=True)

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.config.update(SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
                  SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")))
socketio = SocketIO(app, async_mode="threading")

# ----------------------------------------------------------------- Protokol (Java 1.8.9 - 26.3, protokol 47 - 777)
PROTO = 765
PK_POSROT, PK_ROT_KA = 0x18, 0x15          # serverbound (play): pos+rot, keep alive
CB_KICK, CB_KA, CB_LOGIN, CB_POS, CB_SYS, CB_CHAT = 0x1B, 0x24, 0x29, 0x3E, 0x6C, 0x37


class ProtocolError(Exception): pass
class Kicked(Exception): pass
class Fatal(Exception): pass


def vi(n):
    n &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n: out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def vs(s):
    b = s.encode()
    return vi(len(b)) + b


class Buf:
    def __init__(s, d): s.d, s.p = d, 0
    def take(s, n):
        if n < 0 or s.p + n > len(s.d): raise ProtocolError("paket kesilgan")
        r = s.d[s.p:s.p + n]; s.p += n
        return r
    def varint(s):
        r = 0
        for i in range(5):
            b = s.take(1)[0]; r |= (b & 0x7F) << (7 * i)
            if not b & 0x80: return r if r < 2 ** 31 else r - 2 ** 32
        raise ProtocolError("varint juda uzun")
    def string(s): return s.take(s.varint()).decode("utf-8", "replace")
    def unpack(s, f): return struct.unpack(">" + f, s.take(struct.calcsize(">" + f)))


def flat(c):
    if isinstance(c, str): return c
    if isinstance(c, list): return "".join(flat(x) for x in c)
    if isinstance(c, dict):
        return flat(c.get("text") or c.get("translate") or "") + "".join(flat(x) for x in c.get("extra", []))
    return str(c)


def nbt_val(b, t):
    if t == 1: return b.take(1)[0]
    if t == 2: return b.unpack("h")[0]
    if t == 3: return b.unpack("i")[0]
    if t == 4: return b.unpack("q")[0]
    if t == 5: return b.unpack("f")[0]
    if t == 6: return b.unpack("d")[0]
    if t == 7: b.take(b.unpack("i")[0]); return None
    if t == 8: return b.take(b.unpack("H")[0]).decode("utf-8", "replace")
    if t == 9:
        et = b.take(1)[0]; n = b.unpack("i")[0]
        return [nbt_val(b, et) for _ in range(max(n, 0))]
    if t == 10:
        d = {}
        while True:
            tt = b.take(1)[0]
            if tt == 0: return d
            k = b.take(b.unpack("H")[0]).decode("utf-8", "replace")
            d[k] = nbt_val(b, tt)
    if t in (11, 12): b.take((4 if t == 11 else 8) * max(b.unpack("i")[0], 0)); return None
    raise ProtocolError("noma'lum NBT turi")


def nbt_text(b): return flat(nbt_val(b, b.take(1)[0]))


def offline_uuid(n):
    h = bytearray(hashlib.md5(("OfflinePlayer:" + n).encode()).digest())
    h[6] = (h[6] & 0x0F) | 0x30; h[8] = (h[8] & 0x3F) | 0x80
    return uuid.UUID(bytes=bytes(h))


class McConn:
    def __init__(s, sock): s.sock, s.thr, s.lock = sock, -1, threading.Lock()
    def send(s, pid, payload=b""):
        d = vi(pid) + payload
        if s.thr >= 0: d = (vi(len(d)) + zlib.compress(d)) if len(d) >= s.thr else vi(0) + d
        with s.lock: s.sock.sendall(vi(len(d)) + d)
    def _read(s, n):
        b = bytearray()
        while len(b) < n:
            c = s.sock.recv(n - len(b))
            if not c: raise ConnectionError("Server ulanishni yopdi")
            b += c
        return bytes(b)
    def recv(s):
        n, r = 0, 0
        for i in range(5):
            x = s._read(1)[0]; r |= (x & 0x7F) << (7 * i)
            if not x & 0x80: break
        else: raise ProtocolError("noto'g'ri paket uzunligi")
        if r > 8 * 1024 * 1024: raise ProtocolError("paket juda katta")
        d = s._read(r)
        if s.thr >= 0:
            b = Buf(d); dl = b.varint(); d = d[b.p:]
            if dl:
                if dl > 16 * 1024 * 1024: raise ProtocolError("siqilgan paket juda katta")
                d = zlib.decompress(d)
        b = Buf(d)
        return b.varint(), b


HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def resolve(host):
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    for *_, sa in infos:
        ip = ipaddress.ip_address(sa[0])
        if not ALLOW_PRIVATE and (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                                  or ip.is_multicast or ip.is_unspecified):
            raise Fatal("Ichki yoki maxsus tarmoq manzillariga ulanish taqiqlangan")
    return infos[0][4][0]


# ----------------------------------------------------------------- Bot
def ping_info(ip, host, port):
    with socket.create_connection((ip, port), timeout=6) as sk:
        sk.settimeout(6); c = McConn(sk)
        c.send(0, vi(-1) + vs(host) + struct.pack(">H", port) + vi(1)); c.send(0)
        _, b = c.recv(); j = json.loads(b.string())
    v, pl = j.get("version", {}), j.get("players", {})
    md = re.sub("§.", "", flat(j.get("description", ""))).replace("\n", " ").strip()
    return v.get("name", "?"), v.get("protocol"), md, pl.get("online"), pl.get("max")


RAW = "https://raw.githubusercontent.com/PrismarineJS/minecraft-data/master/data/"
CACHE, PLOCK, PMEM = os.environ.get("PROTO_CACHE", "proto_cache"), threading.Lock(), {}
# Ma'lumotlar bazasida hali yo'q yangi versiyalar uchun zaxira jadval (versiya nomi -> protokol raqami)
EXTRA = {"26.3": 777, "26.2": 776, "26.1.2": 775, "26.1.1": 775, "26.1": 775}


def fetch_json(rel):
    fp, old = os.path.join(CACHE, rel.replace("/", "_")), None
    try:
        with open(fp, encoding="utf-8") as f: old = json.load(f)
        if time.time() - os.path.getmtime(fp) < 86400: return old      # kesh 24 soat yangi turadi
    except (OSError, ValueError): pass
    try:
        with urllib.request.urlopen(RAW + rel, timeout=25) as r: raw = r.read(8_000_000)
        d = json.loads(raw)
    except (OSError, ValueError):
        if old is not None: return old                                  # internet yo'q bo'lsa eski keshdan foydalanamiz
        raise
    try:
        os.makedirs(CACHE, exist_ok=True)
        with open(fp, "w", encoding="utf-8") as f: f.write(raw.decode("utf-8"))
    except OSError: pass
    return d


class Proto:
    def __init__(s, n):
        s.n, s.out, s.inn, s.approx = n, {}, {}, False
        vs_, dp = fetch_json("pc/common/protocolVersions.json"), fetch_json("dataPaths.json")["pc"]
        have = {}
        for e in vs_:
            k = e.get("minecraftVersion")
            if e.get("releaseType", "release") == "release" and k in dp and "protocol" in dp[k]: have.setdefault(e.get("version"), k)
        key = have.get(n)
        if not key:
            lower = [v for v in have if isinstance(v, int) and v < n]
            if not lower: raise Fatal(f"Protokol {n} uchun ma'lumot topilmadi (bu versiya hali bazada yo'q bo'lishi mumkin)")
            key, s.approx = have[max(lower)], True      # eng yaqin eski versiya jadvali (yangi versiya bazada yo'q)
        s.name, pj = key, fetch_json(dp[key]["protocol"] + "/protocol.json")
        for st in ("login", "configuration", "play"):
            for dr in ("toServer", "toClient"):
                try: m = pj[st][dr]["types"]["packet"][1][0]["type"][1]["mappings"]
                except (KeyError, IndexError, TypeError): continue
                if dr == "toServer": s.out[st] = {v: int(k, 16) for k, v in m.items()}
                else: s.inn[st] = {int(k, 16): v for k, v in m.items()}
        if "play" not in s.out or "play" not in s.inn: raise Fatal(f"{key} uchun paket jadvali to'liq emas")


def get_proto(n):
    with PLOCK:
        if n not in PMEM:
            try: PMEM[n] = Proto(n)
            except (OSError, ValueError, KeyError) as e:
                raise Fatal(f"Protokol ma'lumotlarini yuklab bo'lmadi ({e}). Internet kerak (GitHub: PrismarineJS/minecraft-data)")
        return PMEM[n]


def proto_of(ver):
    for e in fetch_json("pc/common/protocolVersions.json"):
        if e.get("minecraftVersion") == ver: return e["version"]
    if ver in EXTRA: return EXTRA[ver]
    raise Fatal(f"Versiya {ver} ma'lumotlar bazasida topilmadi. 'avto' ni tanlang yoki boshqa versiya yozing")


def txt(b, n): return nbt_text(b) if n >= 765 else flat(json.loads(b.string()))


def chat_text(nm, b, n):
    if nm == "player_chat":
        if n < 761: raise ValueError("qo'llanmaydi")
        b.take(16); b.varint()
        if b.take(1)[0]: b.take(256)
        return b.string()
    return flat(json.loads(b.string())) if nm == "chat" else txt(b, n)


def explain(t):
    l = t.lower()
    if any(k in l for k in ("outdated", "incompatible", "unsupported")):
        return "Server versiyasi bot bilan mos emas (bot 1.8.9 - 26.3 oralig'ini qo'llaydi). Panelda versiyani 'avto' qiling yoki serverning aniq versiyasini yozing."
    if "whitelist" in l or "white-list" in l: return "Bot oq ro'yxatda yo'q. Serverda `/whitelist add <bot_nomi>` yozing."
    if "banned" in l: return "Bot serverda bloklangan (ban)."
    return None


LOGS = deque(maxlen=500)
BOTS, BLOCK = {}, threading.Lock()
UZ = {"forward": "oldinga", "backward": "orqaga", "left": "chapga", "right": "o'ngga",
      "jump": "sakrash", "look": "atrofga qarash"}
ACTS, MODES, STEP = list(UZ), ("none", "pattern", "random", "coords", "human"), 0.2


class Bot:
    def __init__(s, bid, cfg):
        s.id, s.cfg, s.status, s.pos, s.attempt = bid, cfg, "offline", None, 0
        s.stop_ev, s.thread, s.conn, s.lock = threading.Event(), None, None, threading.Lock()
        s.gy, s.cancel, s.since, s.P = 0.0, False, None, None
        s.auth_t, s.hint_n, s.last_n = {}, None, None

    def log(s, msg, lvl="info"):
        e = {"t": time.strftime("%H:%M:%S"), "bot": s.cfg["name"], "lvl": lvl, "msg": msg}
        LOGS.append(e); socketio.emit("log", e)

    def auth(s, t):
        """Server /register yoki /login so'rasa, settings.json dagi parol bilan avtomatik javob beradi."""
        if not AUTH_PW: return
        l, now = t.lower(), time.time()
        k = "login" if "/login" in l else "register" if "/register" in l else None
        if not k or now - s.auth_t.get(k, 0) < 4: return
        s.auth_t[k] = now
        try:
            if k == "login": s.say(f"/login {AUTH_PW}", "Avtomatik kirish (/login) yuborildi")
            else: s.say(f"/register {AUTH_PW} {AUTH_PW}", "Avtomatik ro'yxatdan o'tish (/register) yuborildi")
        except ValueError: pass

    def pack(s, nm, rest, state, N):
        """Server resurs-paket yuborsa, yuklamasdan 'qabul qilindi / yuklandi' deb javob beramiz (majburiy paketda kick bo'lmasligi uchun)."""
        try:
            if nm == "add_resource_pack": pre = rest[:16]
            elif N < 107: bb = Buf(rest); bb.string(); pre = vs(bb.string())
            else: pre = b""
        except ProtocolError: return
        for r in (3, 0): s.sb("resource_pack_receive", pre + vi(r), state)

    def set_status(s, st):
        if st == "online" and s.status != "online": s.since = time.time()
        s.status = st; socketio.emit("state", snapshot())

    def start(s):
        with s.lock:
            if s.thread and s.thread.is_alive(): return False
            s.stop_ev = threading.Event(); s.attempt = 0
            s.thread = threading.Thread(target=s.run, args=(s.stop_ev,), daemon=True)
            s.thread.start(); return True

    def drop(s):
        c = s.conn
        if c:
            try: c.sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            try: c.sock.close()
            except OSError: pass

    def stop(s): s.stop_ev.set(); s.drop()

    def restart(s):
        s.stop()
        if s.thread: s.thread.join(8)
        s.start()

    def run(s, ev):
        s.log("Bot ishga tushirildi")
        while not ev.is_set():
            s.set_status("connecting" if s.attempt == 0 else "reconnecting")
            try: s.session(ev)
            except Kicked as e:
                s.log(f"Serverdan chiqarildi: {e}", "err"); h = explain(str(e))
                if h:
                    s.log(h, "err"); v = re.search(r"\b(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)\b", str(e)); pn = None
                    if v and s.cfg["version"] == "auto":
                        try: pn = proto_of(v.group(1))
                        except Exception: pn = None
                    if pn and pn != s.last_n:       # server o'z versiyasini aytdi: shu bilan darrov qayta ulanamiz
                        s.hint_n = pn; s.log(f"Server versiyasi {v.group(1)} (protokol {pn}) deb aniqlandi, shu bilan qayta uriniladi", "warn"); continue
                    break
            except Fatal as e: s.log(str(e), "err"); break
            except socket.timeout: s.log("Server javob bermadi (vaqt tugadi). Server o'chiq, manzil/port noto'g'ri yoki versiya mos emas bo'lishi mumkin", "err")
            except OSError as e:
                if not ev.is_set(): s.log(f"Ulanish xatosi: {e}", "err")
            except (ProtocolError, zlib.error, struct.error, ValueError, RecursionError) as e:
                s.log(f"Protokol xatosi: {e}", "err")
            except Exception as e:
                s.log(f"Kutilmagan xato: {e!r}", "err")
            finally:
                s.drop(); s.conn = None; s.pos = None
            if ev.is_set(): break
            r = s.cfg["reconnect"]
            if not r["enabled"]: s.log("Avtomatik qayta ulanish o'chirilgan"); break
            if s.attempt >= r["max"]: s.log(f"Qayta ulanish limiti ({r['max']}) tugadi, bot to'xtatildi", "err"); break
            s.attempt += 1; s.set_status("reconnecting")
            s.log(f"{r['delay']} soniyadan so'ng qayta ulanish ({s.attempt}/{r['max']})", "warn")
            if ev.wait(r["delay"]): break
        s.set_status("offline"); s.log("Bot to'xtadi")

    def sb(s, name, payload=b"", state="play"):
        c, P = s.conn, s.P
        i = P.out.get(state, {}).get(name) if P else None
        if c and i is not None: c.send(i, payload)

    def session(s, ev):
        host, port, name, want = s.cfg["host"], s.cfg["port"], s.cfg["name"], s.cfg["version"]
        ip = resolve(host)
        s.log(f"{host}:{port} manziliga ulanilmoqda...")
        pr, md, vn = None, "", ""
        for i in range(3):
            try:
                n, pr, md, on, mx = ping_info(ip, host, port); vn = str(n or "")
                s.log(f"Server: {n} (protokol {pr}), o'yinchilar {on}/{mx}. Xabar: {md[:70]}"); break
            except Exception as e:
                if i == 2: s.log(f"Server holatini olib bo'lmadi: {e}", "warn")
                elif ev.wait(2): return
        if host.endswith("aternos.me") and any(k in (md + " " + vn).lower() for k in ("offline", "starting", "loading", "queue", "preparing", "saving", "stopping")):
            raise ConnectionError("Aternos serveri hali tayyor emas (o'chiq yoki yonmoqda). Serverni Aternos saytidan yoqing")
        if want == "auto":
            N = s.hint_n or (pr if isinstance(pr, int) and pr >= 47 else None)
            if N is None: raise ConnectionError("Server versiyasi aniqlanmadi (server hali yonayotgan bo'lishi mumkin). Qayta uriniladi; doim chiqsa, panelda versiyani qo'lda yozing (masalan 1.20.4)")
        else: N = proto_of(want)
        if N < 47: raise Fatal("Versiya juda eski (eng past: 1.8.9)")
        s.last_n = N
        P = s.P = get_proto(N)
        s.log(f"Ulanish protokoli: Minecraft {P.name} (protokol {N})")
        if P.approx:
            s.log(f"Diqqat: protokol {N} uchun aniq jadval bazada yo'q, eng yaqin eski jadval ({P.name}) ishlatilmoqda. Paket raqamlari mos kelmasa, bot uzilishi mumkin", "warn")
        sock = socket.create_connection((ip, port), timeout=10)
        sock.settimeout(30); sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        c = McConn(sock); s.conn = c
        if ev.is_set(): return
        c.send(0, vi(N) + vs(host) + struct.pack(">H", port) + vi(2))
        u = offline_uuid(name).bytes
        c.send(0, vs(name) + (b"" if N < 759 else b"\0\1" + u if N < 761 else b"\1" + u if N < 764 else u))
        s.log("TCP ulandi, kirish so'rovi yuborildi. Server javobi kutilmoqda...")
        state, alive, loaded = "login", threading.Event(), False

        def play():
            sock.settimeout(60); s.set_status("online"); s.log("Serverga kirdi (o'yin bosqichi)", "ok")
            threading.Thread(target=s.mover, args=(c, ev, alive), daemon=True).start()
        try:
            while not ev.is_set():
                pid, b = c.recv()
                rest = b.d[b.p:]
                if state == "login":
                    if pid == 0: raise Kicked(flat(json.loads(b.string())))
                    if pid == 1: raise Fatal("Server onlayn rejimda (litsenziyali akkaunt talab qiladi). Aternos'da Cracked yoqing (bot faqat oflayn rejimni qo'llaydi).")
                    if pid == 3: c.thr = b.varint()
                    elif pid == 4: c.send(2, vi(b.varint()) + b"\x00")
                    elif pid == 2:
                        s.log("Server kirishni qabul qildi", "ok")
                        if N >= 764: c.send(3); state = "configuration"
                        else: state = "play"; play()
                    continue
                nm = P.inn.get(state, {}).get(pid)
                if state == "configuration":
                    if nm == "disconnect": raise Kicked(txt(b, N))
                    elif nm == "keep_alive": s.sb("keep_alive", rest, state)
                    elif nm == "ping": s.sb("pong", rest, state)
                    elif nm == "select_known_packs": s.sb("select_known_packs", vi(0), state)
                    elif nm == "code_of_conduct": s.sb("accept_code_of_conduct", b"", state)
                    elif nm in ("add_resource_pack", "resource_pack_send"): s.pack(nm, rest, state, N)
                    elif nm == "finish_configuration": s.sb("finish_configuration", b"", state); state = "play"; play()
                elif nm in ("kick_disconnect", "disconnect"): raise Kicked(txt(b, N))
                elif nm == "keep_alive": s.sb("keep_alive", rest)
                elif nm == "ping": s.sb("pong", rest)
                elif nm in ("add_resource_pack", "resource_pack_send"): s.pack(nm, rest, "play", N)
                elif nm == "login": s.log("O'yin dunyosiga qo'shildi", "ok")
                elif nm == "position":
                    if N >= 768:
                        tid = b.varint(); x, y, z = b.unpack("ddd"); b.take(24); yaw, pit = b.unpack("ff"); fl = b.unpack("i")[0]
                    else:
                        x, y, z, yaw, pit, fl = b.unpack("dddffB"); tid = b.varint() if N >= 107 else None
                    o = s.pos or dict(x=0.0, y=0.0, z=0.0, yaw=0.0, pitch=0.0)
                    s.pos = dict(x=x + (o["x"] if fl & 1 else 0), y=y + (o["y"] if fl & 2 else 0),
                                 z=z + (o["z"] if fl & 4 else 0), yaw=yaw + (o["yaw"] if fl & 8 else 0),
                                 pitch=pit + (o["pitch"] if fl & 16 else 0))
                    s.gy, s.cancel = s.pos["y"], True
                    if tid is not None: s.sb("teleport_confirm", vi(tid))
                    if N >= 770 and not loaded: loaded = True; s.sb("player_loaded")
                elif nm in ("system_chat", "chat", "player_chat"):
                    try: t = chat_text(nm, b, N); s.log("Chat: " + t, "chat")
                    except Exception: t = ""
                    if t: s.auth(t)
        finally:
            alive.set()

    def say(s, text, quiet=None):
        N = s.P.n if s.P else 0
        if s.status != "online" or not s.conn: raise ValueError("Bot serverda emas")
        text = re.sub(r"[\x00-\x1f\x7f§]", "", text).strip()[:100 if N < 315 else 256]
        if not text: raise ValueError("Xabar bo'sh")
        ts = int(time.time() * 1000)
        if N < 759: s.sb("chat", vs(text))
        elif N < 761:
            cmd = text.startswith("/")
            s.sb("chat_command" if cmd else "chat_message", vs(text[1:] if cmd else text) + struct.pack(">qq", ts, 0) + vi(0) + b"\0"
                 + (vi(0) + b"\0" if N >= 760 else b""))
        elif text.startswith("/"):
            s.sb("chat_command", vs(text[1:]) if N >= 766 else vs(text[1:]) + struct.pack(">qq", ts, 0) + vi(0) + vi(0) + b"\0\0\0")
        else:
            s.sb("chat_message", vs(text) + struct.pack(">qqB", ts, 0, 0) + vi(0) + b"\0\0\0" + (b"\0" if N >= 770 else b""))
        s.log(quiet or ("Yozdi: " + text), "chat")

    def mover(s, c, ev, alive):
        mv, tick, seq, nxt, walk, jv, arrived = s.cfg["move"], 0, 0, time.time() + 3, None, None, False
        ch, cnext, cseq = s.cfg["chat"], time.time() + random.uniform(8, 15), 0
        hnext, hwalk, tyaw, tpit = 0, 0, None, 0
        try:
            while not (ev.is_set() or alive.is_set()):
                time.sleep(0.05); tick += 1
                p = s.pos
                if not p: continue
                if s.cancel: walk, jv, s.cancel = None, None, False
                now, moved = time.time(), False
                if ch["enabled"] and ch["messages"] and now >= cnext and s.status == "online":
                    cnext = now + ch["interval"] * random.uniform(0.8, 1.2)
                    ms = ch["messages"]; m = random.choice(ms) if ch["random"] else ms[cseq % len(ms)]; cseq += 1
                    try: s.say(m)
                    except ValueError: pass
                if mv["mode"] == "coords" and not arrived:
                    dx, dz = mv["x"] - p["x"], mv["z"] - p["z"]; d = math.hypot(dx, dz)
                    if d < 0.5: arrived = True; s.log("Belgilangan koordinataga yetib keldi", "ok")
                    else:
                        p["yaw"] = math.degrees(math.atan2(-dx, dz))
                        walk = (dx / d, dz / d, now + 0.1)
                        if tick % 100 == 0: s.log(f"Koordinataga yurilmoqda, qoldi: {d:.1f} blok")
                elif mv["mode"] == "human":
                    if tyaw is None: tyaw, tpit = p["yaw"], p["pitch"]
                    if now >= hnext:
                        r = random.random(); tyaw = p["yaw"] + random.uniform(-120, 120); tpit = random.uniform(-20, 25)
                        if r < 0.6: hwalk = now + random.uniform(1.5, 5); hnext = hwalk + random.uniform(0.5, 3)
                        else: hnext = now + random.uniform(1, 4)
                        if r > 0.85 and jv is None: jv = 0.42
                    dy, dp = (tyaw - p["yaw"] + 180) % 360 - 180, tpit - p["pitch"]
                    if abs(dy) > 0.1 or abs(dp) > 0.1:
                        p["yaw"] += max(-5, min(5, dy)); p["pitch"] += max(-2, min(2, dp)); moved = True
                    if now < hwalk:
                        r2 = math.radians(p["yaw"]); walk = (-math.sin(r2), math.cos(r2), now + 0.1)
                        if jv is None and random.random() < 0.012: jv = 0.42
                elif mv["mode"] in ("pattern", "random") and mv["actions"] and now >= nxt:
                    nxt = now + mv["interval"]
                    act = random.choice(mv["actions"]) if mv["mode"] == "random" else mv["actions"][seq % len(mv["actions"])]
                    seq += 1
                    r = math.radians(p["yaw"]); fx, fz, rx, rz = -math.sin(r), math.cos(r), -math.cos(r), -math.sin(r)
                    D = {"forward": (fx, fz), "backward": (-fx, -fz), "left": (-rx, -rz), "right": (rx, rz)}
                    if act in D: walk = (*D[act], now + 1.0)
                    elif act == "jump" and jv is None: jv = 0.42
                    elif act == "look":
                        p["yaw"], p["pitch"], moved = random.uniform(-180, 180), random.uniform(-30, 30), True
                    s.log(f"Harakat: {UZ[act]}")
                if walk:
                    if now < walk[2]: p["x"] += walk[0] * STEP; p["z"] += walk[1] * STEP; moved = True
                    else: walk = None
                if jv is not None:
                    p["y"] += jv; jv = (jv - 0.08) * 0.98; moved = True
                    if p["y"] <= s.gy: p["y"], jv = s.gy, None
                if moved or tick % 20 == 0:
                    s.sb("position_look", struct.pack(">dddffB", p["x"], p["y"], p["z"], p["yaw"], p["pitch"], 1 if jv is None else 0))
                s.sb("tick_end")
        except OSError:
            pass


def snapshot():
    bs = [{"id": b.id, "cfg": b.cfg, "status": b.status, "attempt": b.attempt,
           "up": int(time.time() - b.since) if b.status == "online" and b.since else None,
           "pos": {k: round(v, 1) for k, v in b.pos.items()} if b.pos else None} for b in list(BOTS.values())]
    return {"bots": bs, "total": len(bs), "online": sum(b["status"] == "online" for b in bs),
            "offline": sum(b["status"] == "offline" for b in bs), "active": sum(b["status"] != "offline" for b in bs)}


def num(v, lo, hi, msg, cast=float):
    try: x = cast(v)
    except (TypeError, ValueError): raise ValueError(msg)
    if not lo <= x <= hi: raise ValueError(msg)
    return x


def clean(d):
    if not isinstance(d, dict): raise ValueError("Noto'g'ri ma'lumot")
    name = str(d.get("name", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", name): raise ValueError("Bot nomi 3-16 belgi: lotin harflari, raqamlar va _")
    host = str(d.get("host", "")).strip().lower()
    if not HOST_RE.match(host): raise ValueError("Server manzili noto'g'ri")
    if d.get("edition", "java") != "java": raise ValueError("Faqat Java nashri qo'llab-quvvatlanadi")
    ver = str(d.get("version", "auto")).strip().lower()
    ver = "auto" if ver in ("avto", "auto", "") else ver
    if not re.fullmatch(r"auto|\d{1,2}(\.\d{1,2}){1,2}", ver): raise ValueError("Versiya noto'g'ri (masalan: avto, 1.8.9, 1.21.4, 26.3)")
    if d.get("auth", "offline") != "offline": raise ValueError("Faqat oflayn autentifikatsiya qo'llab-quvvatlanadi")
    m, r, ch = d.get("move") or {}, d.get("reconnect") or {}, d.get("chat") or {}
    ms = ch.get("messages") if isinstance(ch.get("messages"), list) else []
    ms = [x for x in (re.sub(r"[\x00-\x1f\x7f§]", "", str(x)).strip()[:100] for x in ms[:20]) if x]
    acts = m.get("actions") if isinstance(m.get("actions"), list) else []
    mode = m.get("mode", "none")
    if mode not in MODES: raise ValueError("Harakat rejimi noto'g'ri")
    return {"name": name, "host": host, "port": num(d.get("port", 25565), 1, 65535, "Port 1 dan 65535 gacha bo'lishi kerak", int),
            "version": ver, "edition": "java", "auth": "offline",
            "move": {"mode": mode, "actions": [a for a in ACTS if a in acts],
                     "interval": num(m.get("interval", 5), 1, 3600, "Harakat oralig'i 1-3600 soniya", float),
                     "x": num(m.get("x", 0), -3e7, 3e7, "X koordinata noto'g'ri"),
                     "y": num(m.get("y", 64), -64, 320, "Y koordinata noto'g'ri"),
                     "z": num(m.get("z", 0), -3e7, 3e7, "Z koordinata noto'g'ri")},
            "chat": {"enabled": bool(ch.get("enabled", False)), "messages": ms, "random": bool(ch.get("random", True)),
                     "interval": num(ch.get("interval", 60), 5, 3600, "Chat oralig'i 5-3600 soniya", float)},
            "reconnect": {"enabled": bool(r.get("enabled", True)),
                          "max": num(r.get("max", 5), 0, 20, "Urinishlar soni 0-20 oralig'ida", int),
                          "delay": num(r.get("delay", 30), 5, 600, "Kutish vaqti 5-600 soniya", int)}}


def persist():
    with BLOCK:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([{"id": b.id, "cfg": b.cfg} for b in BOTS.values()], f, ensure_ascii=False)
        os.replace(tmp, DATA_FILE)


def load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            for e in json.load(f): BOTS[e["id"]] = Bot(e["id"], clean(e["cfg"]))
    except FileNotFoundError: pass
    except (ValueError, KeyError, OSError) as e: print("[OGOHLANTIRISH] bots.json o'qilmadi:", e, flush=True)


# ----------------------------------------------------------------- Socket.IO
def authed(): return session.get("ok") is True


def guard(f):
    @functools.wraps(f)
    def w(*a):
        if not authed(): return {"ok": False, "msg": "Ruxsat yo'q. Qayta kiring."}
        try: return f(*a)
        except ValueError as e: return {"ok": False, "msg": str(e)}
    return w


@socketio.on("connect")
def on_connect():
    if not authed(): return False
    emit("state", snapshot()); emit("logs", list(LOGS))


@socketio.on("save_bot")
@guard
def save_bot(d):
    cfg, bid = clean(d), (d or {}).get("id")
    for o in BOTS.values():
        if o.id != bid and (o.cfg["name"], o.cfg["host"], o.cfg["port"]) == (cfg["name"], cfg["host"], cfg["port"]):
            raise ValueError("Bunday bot allaqachon mavjud")
    if bid in BOTS:
        BOTS[bid].cfg = cfg; msg = "Saqlandi. Ishlayotgan bot keyingi ishga tushirishda yangi sozlamani oladi"
    else:
        if len(BOTS) >= 20: raise ValueError("Botlar soni 20 dan oshmasligi kerak")
        bid = uuid.uuid4().hex[:8]; BOTS[bid] = Bot(bid, cfg); msg = "Bot qo'shildi"
    persist(); socketio.emit("state", snapshot()); return {"ok": True, "msg": msg}


@socketio.on("delete_bot")
@guard
def delete_bot(bid):
    b = BOTS.pop(bid, None)
    if not b: raise ValueError("Bot topilmadi")
    b.stop(); persist(); socketio.emit("state", snapshot()); return {"ok": True, "msg": "Bot o'chirildi"}


@socketio.on("cmd")
@guard
def cmd(d):
    b, c = BOTS.get((d or {}).get("id")), (d or {}).get("cmd")
    if not b: raise ValueError("Bot topilmadi")
    if c == "say": b.say(str(d.get("text", ""))); return {"ok": True, "msg": "Xabar yuborildi"}
    if c == "start":
        return {"ok": b.start(), "msg": "Bot ishga tushirildi" if b.status == "offline" else "Bot allaqachon ishlayapti"}
    if b.status == "offline" and c != "reconnect": raise ValueError("Bot ulanmagan")
    if c == "stop": b.stop(); return {"ok": True, "msg": "To'xtatilmoqda"}
    if c == "disconnect": b.drop(); return {"ok": True, "msg": "Ulanish uzildi (qayta ulanish qoidasi amal qiladi)"}
    if c == "reconnect": socketio.start_background_task(b.restart); return {"ok": True, "msg": "Qayta ulanmoqda"}
    raise ValueError("Noma'lum buyruq")


def ticker():
    while True:
        socketio.sleep(2); socketio.emit("state", snapshot())


def self_ping():
    """Render bepul rejimida 15 daqiqa so'rovsiz qolsa uxlab qoladi, shuning uchun o'z manzilimizga vaqti-vaqti bilan so'rov yuboramiz."""
    url = PING_URL.rstrip("/") + "/healthz"
    if not url.startswith(("http://", "https://")): return
    print(f"[SELF-PING] Har {PING_EVERY} soniyada: {url}", flush=True)
    while True:
        time.sleep(PING_EVERY)
        try: urllib.request.urlopen(url, timeout=15).read(64)
        except Exception as e: print("[SELF-PING] xato:", e, flush=True)


def shutdown():
    for b in list(BOTS.values()): b.stop()


# ----------------------------------------------------------------- HTTP
FAILS = {}
LOGIN = """<!doctype html><html lang="uz"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MindStudio AFK Boshqaruv - Kirish</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(circle at 20% 10%,#4a0610 0,#050505 55%);font-family:system-ui,Segoe UI,sans-serif;color:#eee}
form{width:min(380px,92vw);padding:34px;border-radius:20px;background:rgba(28,28,32,.65);backdrop-filter:blur(18px);border:1px solid rgba(255,255,255,.08);box-shadow:0 20px 60px #000a;animation:up .6s}
@keyframes up{from{opacity:0;transform:translateY(20px)}}h1{margin:0 0 4px;font-size:22px}h1 b{color:#ef2b3d}p{margin:0 0 22px;color:#999;font-size:14px}
input,button{width:100%;padding:13px;border-radius:12px;border:1px solid #333;background:#111;color:#fff;font-size:15px;margin-bottom:12px}
button{background:linear-gradient(135deg,#e11d2e,#8f0f1c);border:0;font-weight:700;cursor:pointer}.e{color:#ff6b78;font-size:13px;margin-bottom:10px}</style></head>
<body><form method="post"><h1>MindStudio <b>AFK</b> Boshqaruv</h1><p>Boshqaruv paneliga kirish uchun parolni kiriting</p>
{% if err %}<div class="e">{{err}}</div>{% endif %}<input type="hidden" name="csrf" value="{{csrf}}">
<input type="password" name="password" placeholder="Parol" autofocus required><button>KIRISH</button></form></body></html>"""


@app.after_request
def headers(r):
    r.headers["X-Frame-Options"] = "DENY"; r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
                                            "style-src 'self' 'unsafe-inline'; connect-src 'self' ws: wss:")
    return r


@app.route("/login", methods=["GET", "POST"])
def login():
    ip, err = request.remote_addr or "?", None
    if request.method == "POST":
        n, t = FAILS.get(ip, (0, 0))
        if n >= 5 and time.time() - t < 600: err = "Juda ko'p urinish. 10 daqiqadan so'ng qayta urinib ko'ring."
        elif not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")): err = "Sessiya eskirgan. Qayta urinib ko'ring."
        elif hmac.compare_digest(hashlib.sha256(request.form.get("password", "").encode()).digest(),
                                 hashlib.sha256(PASSWORD.encode()).digest()):
            FAILS.pop(ip, None); session.clear(); session["ok"] = True
            return redirect("/")
        else: FAILS[ip] = (n + 1, time.time()); err = "Parol noto'g'ri"
    session["csrf"] = secrets.token_hex(16)
    return render_template_string(LOGIN, err=err, csrf=session["csrf"])


@app.route("/healthz")
def healthz():
    return "ok", 200, {"Content-Type": "text/plain"}


@app.route("/logout")
def logout(): session.clear(); return redirect("/login")


@app.route("/")
def index():
    return DASH.replace("__HOST__", SERVER_HOST).replace("__PORT__", str(SERVER_PORT)) if authed() else redirect("/login")


DASH = r"""<!doctype html><html lang="uz"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MindStudio AFK Boshqaruv</title><style>
:root{--red:#e11d2e;--card:rgba(28,28,32,.62);--b:rgba(255,255,255,.08)}*{box-sizing:border-box}
html{min-height:100%;background:radial-gradient(circle at 15% 0,#3d050d 0,transparent 45%),radial-gradient(circle at 90% 40%,#2a0509 0,transparent 40%),#050505;background-attachment:fixed}body{margin:0;color:#eee;font-family:system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;justify-content:space-between;align-items:center;padding:16px 28px;border-bottom:1px solid var(--b);backdrop-filter:blur(14px);position:sticky;top:0;z-index:5;background:#050505cc}
h1{font-size:20px;margin:0}h1 b{color:#ef2b3d}h2{font-size:15px;margin:0 0 14px;text-transform:uppercase;letter-spacing:.08em;color:#ff6b78}a{color:#aaa;text-decoration:none;font-size:14px}a:hover{color:#fff}
main{max-width:1200px;margin:auto;padding:24px;display:grid;gap:20px}.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--b);border-radius:18px;padding:20px;backdrop-filter:blur(16px);animation:up .5s both;transition:.25s}.card:hover{border-color:#e11d2e66}
@keyframes up{from{opacity:0;transform:translateY(14px)}}.stat span{color:#999;font-size:13px}.stat b{display:block;font-size:34px;margin-top:6px}.stat:nth-child(2) b{color:#4ade80}.stat:nth-child(3) b{color:#f87171}
.cols{display:grid;grid-template-columns:1.2fr 1fr;gap:20px}@media(max-width:900px){.cols{grid-template-columns:1fr}}
.bot{border:1px solid var(--b);border-radius:14px;padding:14px;margin-bottom:12px;background:#0006;animation:up .4s both}.bot h3{margin:0;font-size:16px}.muted{color:#888;font-size:13px}
.row{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}.badge{padding:3px 11px;border-radius:99px;font-size:12px;font-weight:700;background:#333}
.online .badge{background:#14532d;color:#86efac;animation:pulse 2s infinite}.connecting .badge,.reconnecting .badge{background:#78350f;color:#fcd34d}.offline .badge{background:#3f1218;color:#fca5a5}
@keyframes pulse{50%{box-shadow:0 0 0 6px #4ade8022}}.btns{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
button{padding:8px 12px;border-radius:10px;border:1px solid #333;background:#16161a;color:#eee;font-weight:600;font-size:12px;cursor:pointer;transition:.2s}button:hover:not(:disabled){border-color:var(--red);transform:translateY(-1px)}button:disabled{opacity:.35;cursor:not-allowed}
.pri{background:linear-gradient(135deg,#e11d2e,#8f0f1c);border:0}label{display:block;font-size:12px;color:#aaa;margin:10px 0 4px}
input,select{width:100%;padding:10px;border-radius:10px;border:1px solid #333;background:#0c0c0e;color:#fff;font-size:14px}input:focus,select:focus{outline:0;border-color:var(--red)}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.g3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}.chk{display:flex;flex-wrap:wrap;gap:6px}.chk label{display:flex;gap:6px;align-items:center;margin:0;padding:6px 10px;border:1px solid #333;border-radius:99px;color:#ddd;font-size:12px}.chk input{width:auto}
#con{height:260px;overflow:auto;background:#000a;border-radius:12px;padding:12px;font:12.5px/1.6 ui-monospace,Consolas,monospace}.err{color:#ff6b78}.warn{color:#fcd34d}.ok{color:#4ade80}.chat{color:#7dd3fc}
#toast{position:fixed;right:20px;bottom:20px;padding:12px 18px;border-radius:12px;background:#16161a;border:1px solid var(--red);opacity:0;transform:translateY(10px);transition:.3s;z-index:9}#toast.s{opacity:1;transform:none}
textarea{width:100%;padding:10px;border-radius:10px;border:1px solid #333;background:#0c0c0e;color:#fff;font:14px system-ui;resize:vertical}
#bg{position:fixed;inset:0;z-index:-1;width:100%;height:100%}h1 b{background:linear-gradient(90deg,#ef2b3d,#ff8a94,#ef2b3d);background-size:200%;-webkit-background-clip:text;color:transparent;animation:sh 4s linear infinite}
@keyframes sh{to{background-position:200%}}.card{box-shadow:0 8px 30px #0008,inset 0 1px 0 #ffffff10}.stat b{text-shadow:0 0 22px currentColor}.bot{animation:none}.pri{box-shadow:0 0 18px #e11d2e55}
.pill{display:flex;gap:8px;align-items:center;font-size:13px;color:#aaa}.dot{width:9px;height:9px;border-radius:50%;background:#f87171;box-shadow:0 0 10px #f87171;transition:.3s}.dot.on{background:#4ade80;box-shadow:0 0 10px #4ade80}
.tabs{display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap}.tabs button.a{background:var(--red);border-color:var(--red)}#map{width:100%;height:230px;border-radius:12px;background:#000a;display:block}
.card{position:relative;overflow:hidden}.card::after{content:"";position:absolute;inset:0;pointer-events:none;background:radial-gradient(280px circle at var(--mx,50%) var(--my,-60%),#e11d2e24,transparent 60%)}
::-webkit-scrollbar{width:8px}::-webkit-scrollbar-thumb{background:#4a0b13;border-radius:9px}.stat b{font-variant-numeric:tabular-nums}.bot:hover{border-color:#e11d2e55;background:#1a0709aa}
#con[data-f=chat] div:not(.chat),#con[data-f=err] div:not(.err),#con[data-f=ok] div:not(.ok){display:none}
</style></head><body><canvas id="bg"></canvas>
<header><h1>MindStudio <b>AFK</b> Boshqaruv</h1><div class="row" style="gap:18px"><span class="pill"><i class="dot" id="cd"></i><span id="ct">Ulanmoqda</span></span><a href="/logout">Chiqish</a></div></header>
<main>
<section><h2>Umumiy ko'rinish</h2><div class="stats">
<div class="card stat"><span>Jami botlar</span><b id="s1">0</b></div><div class="card stat"><span>Onlayn botlar</span><b id="s2">0</b></div>
<div class="card stat"><span>Oflayn botlar</span><b id="s3">0</b></div><div class="card stat"><span>Faol seanslar</span><b id="s4">0</b></div></div></section>
<div class="cols">
<section class="card"><h2>Botlar va boshqaruv</h2><div id="list"></div></section>
<section class="card"><h2>Bot sozlamalari</h2><input type="hidden" id="id">
<label>Bot nomi (nik)</label><input id="name" maxlength="16" placeholder="MindBot01">
<div class="g2"><div><label>Server manzili</label><input id="host" value="__HOST__" placeholder="play.misol.uz"></div><div><label>Server porti</label><input id="port" type="number" value="__PORT__"></div></div>
<div class="g3"><div><label>Nashr</label><select id="edition"><option value="java">Java</option></select></div><div><label>Minecraft versiyasi</label><input id="version" value="avto" list="vl" placeholder="avto"><datalist id="vl"><option value="avto"><option value="1.8.9"><option value="1.12.2"><option value="1.16.5"><option value="1.18.2"><option value="1.19.4"><option value="1.20.4"><option value="1.21.1"><option value="1.21.4"><option value="1.21.11"><option value="26.1"><option value="26.2"><option value="26.3"></datalist></div><div><label>Autentifikatsiya</label><select id="auth"><option value="offline">Oflayn (parolsiz)</option></select></div></div>
<p class="muted">Versiya "avto" bo'lsa, bot server versiyasini o'zi aniqlaydi. Bedrock va litsenziyali (onlayn) akkaunt qo'llab-quvvatlanmaydi.</p>
<h2 style="margin-top:16px">Harakat tizimi</h2>
<label>Harakat rejimi</label><select id="mode"><option value="none">Harakatsiz</option><option value="pattern">Ketma-ket (tanlangan harakatlar)</option><option value="random">Tasodifiy</option><option value="coords">Koordinataga borish</option><option value="human">Oddiy o'yinchi (tabiiy harakat)</option></select>
<label>Harakatlar</label><div class="chk" id="acts"></div>
<label>Harakat oralig'i (soniya)</label><input id="interval" type="number" value="5" min="1">
<div class="g3"><div><label>X</label><input id="x" type="number" value="0"></div><div><label>Y</label><input id="y" type="number" value="64"></div><div><label>Z</label><input id="z" type="number" value="0"></div></div>
<p class="muted">Bot to'g'ri chiziqda yuradi, yo'l qidirmaydi (X va Z ishlatiladi).</p>
<h2 style="margin-top:16px">Avtomatik chat</h2>
<div class="chk"><label><input type="checkbox" id="ce"> Chatga yozsin</label><label><input type="checkbox" id="cr" checked> Tasodifiy tartib</label></div>
<label>Xabarlar (har qatorda bittadan, /buyruq ham mumkin)</label><textarea id="cm" rows="4" placeholder="Salom!&#10;Hammaga yaxshi o'yin!"></textarea>
<label>Xabarlar oralig'i (soniya)</label><input id="ci" type="number" value="60" min="5">
<p class="muted">Diqqat: bu yerga parol yozmang, xabarlar fayl ichida saqlanadi.</p>
<h2 style="margin-top:16px">Qayta ulanish</h2>
<div class="chk"><label><input type="checkbox" id="rc" checked> Avtomatik qayta ulanish</label></div>
<div class="g2"><div><label>Maksimal urinishlar (0-20)</label><input id="rmax" type="number" value="5" min="0" max="20"></div><div><label>Kutish (soniya)</label><input id="rdel" type="number" value="30" min="5"></div></div>
<div class="btns"><button class="pri" id="save">SAQLASH</button><button id="clr">YANGI BOT</button></div></section></div>
<section class="card"><h2>Bot izi xaritasi</h2><div class="tabs"><select id="mb" style="width:auto"></select><span class="muted" style="align-self:center">Bot yurgan yo'l (X - gorizontal, Z - vertikal)</span></div><canvas id="map"></canvas></section>
<section class="card"><h2>Jonli konsol</h2><div class="tabs" id="flt"><button class="a" data-f="">Hammasi</button><button data-f="chat">Chat</button><button data-f="err">Xatolar</button><button data-f="ok">Muvaffaqiyat</button><button id="cc">Tozalash</button></div><div id="con"></div>
<div class="btns"><select id="sb" style="width:auto"></select><input id="sm" placeholder="Bot nomidan chatga yozing yoki /buyruq yuboring" maxlength="256" style="flex:1;min-width:180px"><button class="pri" id="ss">YUBORISH</button></div></section>
</main><div id="toast"></div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.7.5/socket.io.min.js"></script><script>
const $=s=>document.querySelector(s),esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ST={offline:'Oflayn',connecting:'Ulanmoqda',online:'Onlayn',reconnecting:'Qayta ulanmoqda'};
const AC={forward:'Oldinga',backward:'Orqaga',left:'Chapga',right:"O'ngga",jump:'Sakrash',look:'Atrofga qarash'};
const MD={none:'Harakatsiz',pattern:'Ketma-ket',random:'Tasodifiy',coords:'Koordinata',human:"Oddiy o'yinchi"};
function cnt(q,v){const e=$(q);if(e.textContent==v)return;e.textContent=v;e.animate([{transform:'scale(1.45)'},{transform:'scale(1)'}],{duration:450})}
let lh='';function setList(h){if(h!==lh){lh=h;$('#list').innerHTML=h}}
function fillSel(){const s=$('#sb'),v=s.value,o=bots.filter(b=>b.status=='online').map(b=>`<option value="${b.id}">${esc(b.cfg.name)}</option>`).join('')||'<option value="">Onlayn bot yo\'q</option>';if(s.dataset.h!==o){s.dataset.h=o;s.innerHTML=o;s.value=v}}
$('#ss').onclick=()=>so.emit('cmd',{id:$('#sb').value,cmd:'say',text:$('#sm').value},r=>{ack(r);if(r&&r.ok)$('#sm').value=''});
$('#sm').onkeydown=e=>{if(e.key=='Enter')$('#ss').click()};
(()=>{const c=$('#bg'),x=c.getContext('2d');let P=[];const rs=()=>{c.width=innerWidth;c.height=innerHeight;P=Array.from({length:Math.min(70,innerWidth/18|0)},()=>({x:Math.random()*c.width,y:Math.random()*c.height,r:Math.random()*2+.6,v:Math.random()*.3+.1}))};rs();addEventListener('resize',rs);
(function f(){x.clearRect(0,0,c.width,c.height);for(const p of P){p.y-=p.v;if(p.y<-5){p.y=c.height+5;p.x=Math.random()*c.width}x.fillStyle='rgba(239,43,61,.35)';x.beginPath();x.arc(p.x,p.y,p.r,0,7);x.fill()}requestAnimationFrame(f)})()})();
const DH="__HOST__",DP="__PORT__";
const so=io(),TR={};
so.on('connect',()=>{$('#cd').className='dot on';$('#ct').textContent='Jonli aloqa'});
so.on('disconnect',()=>{$('#cd').className='dot';$('#ct').textContent='Aloqa uzildi'});
function fmt(s){const h=s/3600|0,m=s%3600/60|0;return(h?h+' soat ':'')+(m?m+' daq ':'')+s%60+' s'}
function upd(d){d.bots.forEach(b=>{const p=document.querySelector(`.ps[data-id="${b.id}"]`),u=document.querySelector(`.up[data-id="${b.id}"]`);
if(p)p.textContent=b.pos?`Joylashuv: X ${b.pos.x} Y ${b.pos.y} Z ${b.pos.z}`:"Joylashuv: noma'lum";
if(u)u.textContent=b.up!=null?' · Onlayn: '+fmt(b.up):'';
if(b.pos){const t=TR[b.id]=TR[b.id]||[],l=t[t.length-1];if(!l||l.x!=b.pos.x||l.z!=b.pos.z){t.push({x:b.pos.x,z:b.pos.z});if(t.length>300)t.shift()}}});
const s=$('#mb'),v=s.value,o=d.bots.map(b=>`<option value="${b.id}">${esc(b.cfg.name)}</option>`).join('');if(s.dataset.h!==o){s.dataset.h=o;s.innerHTML=o;if(v)s.value=v}draw()}
function draw(){const cv=$('#map'),k=devicePixelRatio,w=cv.width=cv.clientWidth*k,h=cv.height=cv.clientHeight*k,x=cv.getContext('2d'),t=TR[$('#mb').value]||[];
x.strokeStyle='#ffffff10';x.lineWidth=1;for(let i=0;i<=10;i++){x.beginPath();x.moveTo(i*w/10,0);x.lineTo(i*w/10,h);x.stroke();x.beginPath();x.moveTo(0,i*h/10);x.lineTo(w,i*h/10);x.stroke()}
x.fillStyle='#888';x.font=`${12*k}px system-ui`;if(!t.length){x.fillText("Joylashuv ma'lumoti kutilmoqda...",14,24);return}
const xs=t.map(p=>p.x),zs=t.map(p=>p.z),cx=(Math.min(...xs)+Math.max(...xs))/2,cz=(Math.min(...zs)+Math.max(...zs))/2,sp=Math.max(20,Math.max(...xs)-Math.min(...xs),Math.max(...zs)-Math.min(...zs))*1.3,sc=Math.min(w,h)/sp,P=p=>[w/2+(p.x-cx)*sc,h/2+(p.z-cz)*sc];
x.strokeStyle='#e11d2e';x.lineWidth=2*k;x.beginPath();t.forEach((p,i)=>{const[a,b]=P(p);i?x.lineTo(a,b):x.moveTo(a,b)});x.stroke();
const e=t[t.length-1],[a,b]=P(e);x.fillStyle='#ef2b3d';x.shadowColor='#ef2b3d';x.shadowBlur=18;x.beginPath();x.arc(a,b,6*k,0,7);x.fill();x.shadowBlur=0;x.fillStyle='#bbb';x.fillText(`X ${e.x}   Z ${e.z}`,14,h-12)}
$('#mb').onchange=draw;addEventListener('resize',draw);
$('#flt').onclick=e=>{const b=e.target;if(b.id=='cc'){$('#con').innerHTML='';return}if(b.dataset.f===undefined)return;$('#con').dataset.f=b.dataset.f;[...$('#flt').children].forEach(x=>x.classList.toggle('a',x==b))};
document.addEventListener('mousemove',e=>{const c=e.target.closest&&e.target.closest('.card');if(c){const r=c.getBoundingClientRect();c.style.setProperty('--mx',e.clientX-r.left+'px');c.style.setProperty('--my',e.clientY-r.top+'px')}});let bots=[],tt;
function toast(m){const t=$('#toast');t.textContent=m;t.className='s';clearTimeout(tt);tt=setTimeout(()=>t.className='',3200)}
const ack=r=>toast(r&&r.msg?r.msg:'Bajarildi');
$('#acts').innerHTML=Object.entries(AC).map(([k,v])=>`<label><input type="checkbox" value="${k}" ${k=='forward'||k=='jump'||k=='look'?'checked':''}> ${v}</label>`).join('');
so.on('connect_error',()=>toast("Ulanish rad etildi. Qayta kiring."));
so.on('state',d=>{bots=d.bots;cnt('#s1',d.total);cnt('#s2',d.online);cnt('#s3',d.offline);cnt('#s4',d.active);
setList(bots.length?bots.map(b=>{const off=b.status=='offline';return `<div class="bot ${b.status}"><div class="row"><h3>${esc(b.cfg.name)}</h3><span class="badge">${ST[b.status]}</span></div>
<div class="muted">${esc(b.cfg.host)}:${b.cfg.port} · Java ${b.cfg.version=='auto'?'avto':b.cfg.version} · ${MD[b.cfg.move.mode]}</div>
<div class="muted"><span class="ps" data-id="${b.id}"></span> · Qayta ulanish: ${b.attempt}/${b.cfg.reconnect.max}<span class="up" data-id="${b.id}"></span></div>
<div class="btns" data-id="${b.id}"><button class="pri" data-c="start" ${off?'':'disabled'}>ISHGA TUSHIRISH</button><button data-c="stop" ${off?'disabled':''}>TO'XTATISH</button>
<button data-c="reconnect">QAYTA ULASH</button><button data-c="disconnect" ${off?'disabled':''}>UZISH</button><button data-c="edit">TAHRIRLASH</button><button data-c="del">O'CHIRISH</button></div></div>`}).join(''):'<p class="muted">Hozircha botlar yo\'q. O\'ngdagi shakl orqali bot qo\'shing.</p>');fillSel();upd(d)});
function line(e){const c=$('#con'),d=document.createElement('div');d.className=e.lvl;d.textContent=`[${e.t}] [${e.bot}] ${e.msg}`;c.appendChild(d);while(c.children.length>500)c.firstChild.remove();c.scrollTop=c.scrollHeight}
so.on('log',line);so.on('logs',l=>{$('#con').innerHTML='';l.forEach(line)});
$('#list').onclick=e=>{const c=e.target.dataset.c,id=e.target.parentNode.dataset.id;if(!c)return;
if(c=='edit')return fill(bots.find(b=>b.id==id));if(c=='del'){if(confirm("Bot o'chirilsinmi?"))so.emit('delete_bot',id,ack);return}so.emit('cmd',{id,cmd:c},ack)};
function fill(b){const c=b.cfg;$('#id').value=b.id;for(const k of['name','host','port'])$('#'+k).value=c[k];$('#version').value=c.version=='auto'?'avto':c.version;$('#mode').value=c.move.mode;$('#interval').value=c.move.interval;
['x','y','z'].forEach(k=>$('#'+k).value=c.move[k]);document.querySelectorAll('#acts input').forEach(i=>i.checked=c.move.actions.includes(i.value));
$('#ce').checked=c.chat.enabled;$('#cr').checked=c.chat.random;$('#cm').value=c.chat.messages.join('\n');$('#ci').value=c.chat.interval;$('#rc').checked=c.reconnect.enabled;$('#rmax').value=c.reconnect.max;$('#rdel').value=c.reconnect.delay}
$('#clr').onclick=()=>{$('#id').value='';$('#name').value='';$('#host').value=DH;$('#port').value=DP};
$('#save').onclick=()=>so.emit('save_bot',{id:$('#id').value||null,name:$('#name').value,host:$('#host').value,port:$('#port').value,edition:$('#edition').value,version:$('#version').value,auth:$('#auth').value,
move:{mode:$('#mode').value,interval:$('#interval').value,x:$('#x').value,y:$('#y').value,z:$('#z').value,actions:[...document.querySelectorAll('#acts input:checked')].map(i=>i.value)},
chat:{enabled:$('#ce').checked,random:$('#cr').checked,interval:$('#ci').value,messages:$('#cm').value.split('\n')},reconnect:{enabled:$('#rc').checked,max:$('#rmax').value,delay:$('#rdel').value}},r=>{ack(r);if(r&&r.ok&&!$('#id').value){$('#name').value=''}});
</script></body></html>"""

load()
if not (HOST_RE.match(SERVER_HOST.lower()) and 1 <= SERVER_PORT <= 65535):
    SERVER_HOST, SERVER_PORT = "", 25565
elif not BOTS:
    try:
        _m, _c, _r = (SET.get(k) if isinstance(SET.get(k), dict) else {} for k in ("move", "chat", "reconnect"))
        _b = clean({"name": os.environ.get("BOT_NAME") or str(SET.get("name") or "") or "MindBot01", "host": SERVER_HOST, "port": SERVER_PORT,
                    "version": SET.get("version", "auto"), "move": {"mode": "human", **_m}, "chat": _c, "reconnect": _r})
        BOTS["asosiy"] = Bot("asosiy", _b); persist()
    except ValueError as e: print("[OGOHLANTIRISH] standart bot yaratilmadi:", e, flush=True)
SERVER_HOST = SERVER_HOST.lower()
atexit.register(shutdown)
socketio.start_background_task(ticker)
if PING_URL and PING_EVERY: threading.Thread(target=self_ping, daemon=True).start()

if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=PORT, allow_unsafe_werkzeug=True)
