import os, hmac, hashlib, json, time, secrets
from urllib.parse import parse_qsl, urlsplit, parse_qs
from urllib.request import Request, urlopen
from http.server import BaseHTTPRequestHandler
import psycopg2, psycopg2.extras
from _page import PAGE

E = os.environ
TOKEN = E.get("BOT_TOKEN", ""); ADMIN = int(E.get("ADMIN_ID", "0")); PUBLIC = E.get("PUBLIC_URL", "").rstrip("/")
PPA = int(E.get("POINTS_PER_AD", 10)); PPU = int(E.get("POINTS_PER_USD", 20000))
MINW = float(E.get("MIN_WITHDRAW_USD", 2)); CAP = int(E.get("DAILY_AD_CAP", 40))
CD = int(E.get("AD_COOLDOWN_SEC", 45)); REF = int(E.get("REF_PERCENT", 10))
SECRET = E.get("WEBHOOK_SECRET", "x")

SCHEMA = """
create table if not exists users(id bigint primary key, points bigint default 0, ref_by bigint,
 ads_today int default 0, day date default current_date, last_ad double precision default 0, total_ads int default 0);
create table if not exists withdrawals(id serial primary key, uid bigint, usd numeric, points bigint,
 address text, network text, status text default 'pending', ts timestamptz default now());
create table if not exists ad_tokens(uid bigint primary key, token text, ts double precision);
"""
_ready = False

def db():
    global _ready
    c = psycopg2.connect(E["DATABASE_URL"]); c.autocommit = True
    if not _ready:
        c.cursor().execute(SCHEMA); _ready = True
    return c

def q(c, sql, *a, one=False, all=False):
    cur = c.cursor(cursor_factory=psycopg2.extras.RealDictCursor); cur.execute(sql, a)
    if one: return cur.fetchone()
    if all: return cur.fetchall()

def tg(method, **p):
    r = Request(f"https://api.telegram.org/bot{TOKEN}/{method}", json.dumps(p).encode(), {"Content-Type": "application/json"})
    try: return json.load(urlopen(r, timeout=10))
    except Exception as e: return {"ok": False, "err": str(e)}

def check_init(init):
    d = dict(parse_qsl(init, keep_blank_values=True)); h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h): return None
    if time.time() - int(d.get("auth_date", 0)) > 86400: return None
    return json.loads(d["user"])["id"]

def user(c, uid):
    q(c, "insert into users(id) values(%s) on conflict do nothing", uid)
    q(c, "update users set ads_today=0, day=current_date where id=%s and day<current_date", uid)
    return q(c, "select * from users where id=%s", uid, one=True)

def view(u): return {"points": u["points"], "usd": round(u["points"] / PPU, 3)}

def api(c, route, init, body):
    uid = check_init(init)
    if not uid: return 401, {"error": "auth"}
    u = user(c, uid)
    if route == "api/me": return 200, view(u)
    if route == "api/start":
        if u["ads_today"] >= CAP: return 200, {"error": "وصلت الحد اليومي / Daily limit reached"}
        if time.time() - u["last_ad"] < CD: return 200, {"error": "تمهل شوية / Wait a bit"}
        t = secrets.token_hex(8)
        q(c, "insert into ad_tokens(uid,token,ts) values(%s,%s,%s) on conflict(uid) do update set token=excluded.token, ts=excluded.ts", uid, t, time.time())
        return 200, {"token": t}
    if route == "api/reward":
        tk = q(c, "delete from ad_tokens where uid=%s returning *", uid, one=True)
        if not tk or tk["token"] != body.get("t") or time.time() - tk["ts"] < 8: return 200, {"error": "invalid"}
        if u["ads_today"] >= CAP: return 200, {"error": "limit"}
        q(c, "update users set points=points+%s, ads_today=ads_today+1, total_ads=total_ads+1, last_ad=%s where id=%s", PPA, time.time(), uid)
        if u["ref_by"]: q(c, "update users set points=points+%s where id=%s", PPA * REF // 100, u["ref_by"])
        d = view(user(c, uid)); d["added"] = PPA
        return 200, d
    return 404, {"error": "nf"}

def kb():
    return {"inline_keyboard": [[{"text": "▶️ شاهد الإعلانات واربح", "web_app": {"url": PUBLIC + "/app"}}]]}

def on_message(c, m):
    uid = m["from"]["id"]; chat = m["chat"]["id"]; txt = (m.get("text") or "").strip()
    if not txt: return
    cmd = txt.split()[0].split("@")[0].lower()
    if cmd == "/start":
        ex = q(c, "select 1 x from users where id=%s", uid, one=True); user(c, uid)
        parts = txt.split()
        if not ex and len(parts) > 1 and parts[1].isdigit() and int(parts[1]) != uid:
            q(c, "update users set ref_by=%s where id=%s", int(parts[1]), uid)
        me = tg("getMe")["result"]["username"]
        tg("sendMessage", chat_id=chat, reply_markup=kb(), text=
           "مرحبا! شاهد إعلانات واجمع نقاط، وبدلها بـ USDT.\n"
           f"رابط الدعوة ديالك (10% من أرباح اللي تدعو):\nhttps://t.me/{me}?start={uid}\n/balance الرصيد | /withdraw السحب")
    elif cmd == "/balance":
        v = view(user(c, uid))
        tg("sendMessage", chat_id=chat, reply_markup=kb(), text=f"النقاط: {v['points']} ≈ {v['usd']} USDT\nأقل سحب: {MINW} USDT")
    elif cmd == "/withdraw":
        p = txt.split()
        if len(p) != 3 or p[1].upper() not in ("TRC20", "BEP20"):
            return tg("sendMessage", chat_id=chat, text="الاستعمال: /withdraw TRC20 عنوان_المحفظة\nأو: /withdraw BEP20 عنوان_المحفظة\n(عنوان USDT من Binance، تأكد من الشبكة)")
        u = user(c, uid); usd = u["points"] / PPU
        if usd < MINW: return tg("sendMessage", chat_id=chat, text=f"الرصيد ناقص. أقل سحب {MINW} USDT، عندك {usd:.3f}")
        if q(c, "select 1 x from withdrawals where uid=%s and status='pending'", uid, one=True):
            return tg("sendMessage", chat_id=chat, text="عندك طلب سحب قيد المعالجة.")
        r = q(c, "update users set points=0 where id=%s and points>=%s returning 1 x", uid, u["points"], one=True)
        if not r: return
        w = q(c, "insert into withdrawals(uid,usd,points,address,network) values(%s,%s,%s,%s,%s) returning id", uid, round(usd, 3), u["points"], p[2], p[1].upper(), one=True)["id"]
        tg("sendMessage", chat_id=chat, text="تسجل طلب السحب. غادي يتخلص يدويا قريبا.")
        tg("sendMessage", chat_id=ADMIN, text=f"طلب سحب #{w}\nUser {uid}\n{usd:.3f} USDT\n{p[1].upper()}\n{p[2]}",
           reply_markup={"inline_keyboard": [[{"text": "✅ تخلص", "callback_data": f"paid:{w}"}, {"text": "❌ رفض (رجع النقاط)", "callback_data": f"rej:{w}"}]]})
    elif cmd == "/stats" and uid == ADMIN:
        r = q(c, "select count(*) n, coalesce(sum(total_ads),0) a, coalesce(sum(points),0) p from users", one=True)
        tg("sendMessage", chat_id=chat, text=f"users {r['n']} | ads watched {r['a']} | unpaid points {r['p']} (~{float(r['p'])/PPU:.2f} USDT)")

def on_callback(c, cb):
    if cb["from"]["id"] != ADMIN: return tg("answerCallbackQuery", callback_query_id=cb["id"])
    act, wid = cb["data"].split(":")
    w = q(c, "update withdrawals set status=%s where id=%s and status='pending' returning *", "paid" if act == "paid" else "rejected", int(wid), one=True)
    if not w: return tg("answerCallbackQuery", callback_query_id=cb["id"], text="done already")
    if act == "paid": tg("sendMessage", chat_id=w["uid"], text=f"تخلصتي {w['usd']} USDT ✅")
    else:
        q(c, "update users set points=points+%s where id=%s", w["points"], w["uid"])
        tg("sendMessage", chat_id=w["uid"], text="تم رفض السحب، رجعت النقاط.")
    tg("answerCallbackQuery", callback_query_id=cb["id"], text=act)
    m = cb["message"]; tg("editMessageText", chat_id=m["chat"]["id"], message_id=m["message_id"], text=m["text"] + f"\n=> {act}")

class handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code); self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)

    def route(self):
        qs = parse_qs(urlsplit(self.path).query)
        return (qs.get("route", [""])[0]).strip("/"), qs

    def do_GET(self):
        r, qs = self.route()
        if r == "app":
            return self._send(200, PAGE.replace("__AD_SCRIPT_TAG__", E.get("AD_SCRIPT_TAG", "")).replace("__AD_SHOW_JS__", E.get("AD_SHOW_JS", "Promise.reject()")), "text/html")
        if r == "setup" and hmac.compare_digest(qs.get("s", [""])[0], SECRET):
            res = tg("setWebhook", url=PUBLIC + "/wh", secret_token=SECRET, drop_pending_updates=True)
            tg("setChatMenuButton", menu_button={"type": "web_app", "text": "Watch ads", "web_app": {"url": PUBLIC + "/app"}})
            return self._send(200, {"ok": res.get("ok")})
        if r.startswith("api/"):
            c = db(); code, d = api(c, r, self.headers.get("X-Init", ""), {}); return self._send(code, d)
        self._send(200, "ok", "text/plain")

    def do_POST(self):
        r, _ = self.route()
        n = int(self.headers.get("Content-Length") or 0); raw = self.rfile.read(n) if n else b"{}"
        try: body = json.loads(raw or b"{}")
        except Exception: body = {}
        c = db()
        if r == "wh":
            if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET: return self._send(403, {"error": "no"})
            try:
                if "message" in body: on_message(c, body["message"])
                elif "callback_query" in body: on_callback(c, body["callback_query"])
            except Exception as e: print("err", repr(e))
            return self._send(200, {"ok": True})
        if r.startswith("api/"):
            code, d = api(c, r, self.headers.get("X-Init", ""), body); return self._send(code, d)
        self._send(404, {"error": "nf"})
