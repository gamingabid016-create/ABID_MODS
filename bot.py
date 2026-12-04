"""
ABID MODS - License Shop Bot (requests + Telegram long polling + Firebase)
------------------------------------------------------------
Deploy target: Python bot hosting (direct Python process, Telegram long polling).
No webhook, Flask server, public URL, PORT variable, or python-telegram-bot library.
Only dependency: requests  (see requirements.txt)

Features
========
1. /start -> checks that the user joined the official group.
2. Verify button -> main menu.
3. Buy License Key -> choose plan -> choose payment method (bKash / Nagad).
4. User sends the TrxID -> order goes to the admin with Approve / Reject.
5. Approve -> license key is created, SAVED TO FIREBASE (DPMods_Security/Keys/{key})
   and sent to the user automatically.
6. My Keys shows the user's own keys. Payment Methods shows the price list.
7. Orders are saved in a local JSON file (abid_db.json); license keys are
   saved both locally and in Firebase.

Firebase structure (same as the License Generator bot):

    DPMods_Security/
        Keys/{keyId}
            -> {Username, DeviceLimit, ExpiryDate,
                ExpiresAt, Devices, Banned}
"""

import html
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

# Show logs on Render immediately (stdout is otherwise buffered and logs look empty).
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass


# --------------------------------------------------------------------------
# Configuration — EDIT THESE VALUES DIRECTLY IN THIS FILE
# --------------------------------------------------------------------------

BOT_TOKEN = "9223706092:AAGS5HqE29X1L-eQS12NzO5FySvz-f2lhhI"          # token from @BotFather
GROUP_ID = -1004309019568           # numeric ID of the official group (bot must be admin there)
GROUP_LINK = "https://t.me/carrom_beast_official"
ADMIN_ID = 6292615879                # your own Telegram user ID
BKASH_NUMBER = "01300846704"
NAGAD_NUMBER = "01704027570"
BRAND = "ABID MODS"
LINE = "✦━━━━━━━━━━━━━━✦"
DB_FILE = "abid_db.json"

# Firebase settings (same project as the License Generator bot).
FIREBASE_DB_URL = "https://rfxaim-default-rtdb.firebaseio.com"
FIREBASE_API_KEY = "AIzaSyAZDle1IozrEpOdVE9nggFB_j1ZnEzrdxE"
FIREBASE_ADMIN_EMAIL = "ufbfahimyt250@gmail.com"
FIREBASE_ADMIN_PASSWORD = "fahim@2507713"
ROOT = "DPMods_Security"

# Every purchased license key can be used on this many devices.
DEVICE_LIMIT = 1

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# Telegram long-polling settings.
POLLING_TIMEOUT = 50       # Telegram server-side long-poll timeout (seconds)
REQUEST_TIMEOUT = 65       # Must be longer than POLLING_TIMEOUT
RETRY_DELAY = 5            # Reconnect delay after network/API errors

# plan id -> (label, days, price)
PLANS = {
    "d1": ("১ দিন", 1, 50),
    "d7": ("৭ দিন", 7, 120),
    "d15": ("১৫ দিন", 15, 160),
    "d30": ("৩০ দিন", 30, 250),
}

# payment id -> (label, number)
PAY = {
    "bkash": ("বিকাশ", BKASH_NUMBER),
    "nagad": ("নগদ", NAGAD_NUMBER),
}


# --------------------------------------------------------------------------
# Firebase Auth
# --------------------------------------------------------------------------

_token_cache = {
    "id_token": "",
    "refresh_token": "",
    "expires_at": 0,
}


def _firebase_sign_in():
    r = requests.post(
        "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
        params={"key": FIREBASE_API_KEY},
        json={
            "email": FIREBASE_ADMIN_EMAIL,
            "password": FIREBASE_ADMIN_PASSWORD,
            "returnSecureToken": True,
        },
        timeout=10,
    )

    r.raise_for_status()

    data = r.json()

    _token_cache["id_token"] = data["idToken"]
    _token_cache["refresh_token"] = data["refreshToken"]
    _token_cache["expires_at"] = (
        time.time() + int(data["expiresIn"]) - 60
    )

    return _token_cache["id_token"]


def _firebase_refresh():
    r = requests.post(
        "https://securetoken.googleapis.com/v1/token",
        params={"key": FIREBASE_API_KEY},
        data={
            "grant_type": "refresh_token",
            "refresh_token": _token_cache["refresh_token"],
        },
        timeout=10,
    )

    r.raise_for_status()

    data = r.json()

    _token_cache["id_token"] = data["id_token"]
    _token_cache["refresh_token"] = data["refresh_token"]
    _token_cache["expires_at"] = (
        time.time() + int(data["expires_in"]) - 60
    )

    return _token_cache["id_token"]


def _get_id_token():
    if not _token_cache["id_token"]:
        return _firebase_sign_in()

    if time.time() >= _token_cache["expires_at"]:
        try:
            return _firebase_refresh()
        except requests.RequestException:
            return _firebase_sign_in()

    return _token_cache["id_token"]


# --------------------------------------------------------------------------
# Firebase REST helpers
# --------------------------------------------------------------------------

def fb_get(path):
    r = requests.get(
        f"{FIREBASE_DB_URL}/{path}.json",
        params={"auth": _get_id_token()},
        timeout=10,
    )

    r.raise_for_status()
    return r.json()


def fb_set(path, data):
    r = requests.put(
        f"{FIREBASE_DB_URL}/{path}.json",
        params={"auth": _get_id_token()},
        json=data,
        timeout=10,
    )

    r.raise_for_status()
    return r.json()


def fb_delete(path):
    r = requests.delete(
        f"{FIREBASE_DB_URL}/{path}.json",
        params={"auth": _get_id_token()},
        timeout=10,
    )

    r.raise_for_status()
    return r.json()


def fb_patch(path, data):
    r = requests.patch(
        f"{FIREBASE_DB_URL}/{path}.json",
        params={"auth": _get_id_token()},
        json=data,
        timeout=10,
    )

    r.raise_for_status()
    return r.json()


# --------------------------------------------------------------------------
# Local JSON database
# --------------------------------------------------------------------------

def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("orders", {})
            data.setdefault("keys", {})
            data.setdefault("trx", [])
            return data
        except (OSError, ValueError) as exc:
            print(f"[db] Could not read {DB_FILE}: {exc}. Starting with an empty database.")
    return {"orders": {}, "keys": {}, "trx": []}


def save_db():
    # Write to a temp file first so a crash cannot corrupt the database.
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False)
    os.replace(tmp, DB_FILE)


db = load_db()

# In-memory per-user state (replaces context.user_data): {user_id: {...}}
user_state = {}


def make_key():
    def part():
        return secrets.token_hex(2).upper()
    return f"ABID-{part()}-{part()}-{part()}"


# --------------------------------------------------------------------------
# License key -> Firebase
# --------------------------------------------------------------------------

def save_license_to_firebase(key, order, days):
    """
    Save the license key in Firebase using the DPMods_Security/Keys schema:
    {Username, DeviceLimit, ExpiryDate, ExpiresAt, Devices, Banned}
    """
    expires_at = datetime.now(timezone.utc) + timedelta(days=days)

    tg_username = order.get("username")
    if tg_username:
        username = f"@{tg_username}"
    else:
        username = order.get("name") or f"tg_{order['user']}"

    payload = {
        "Username": username,
        "DeviceLimit": DEVICE_LIMIT,
        "ExpiryDate": expires_at.strftime("%Y-%m-%d"),
        "ExpiresAt": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Devices": {},
        "Banned": False,
    }

    fb_set(f"{ROOT}/Keys/{key}", payload)
    return payload


def create_unique_key():
    """Generate a key that does not exist yet in Firebase."""
    key = make_key()
    for _ in range(10):
        if not fb_get(f"{ROOT}/Keys/{key}"):
            break
        key = make_key()
    return key


# --------------------------------------------------------------------------
# Telegram helpers
# --------------------------------------------------------------------------

def tg_call(method, payload):
    """Call a Telegram Bot API method and return its JSON response."""
    try:
        response = requests.post(
            f"{TELEGRAM_API}/{method}",
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        result = response.json()
        if not result.get("ok"):
            print(f"[telegram] {method} API error: {result.get('description', 'Unknown error')}")
        return result

    except (requests.RequestException, ValueError) as exc:
        print(f"[telegram] {method} request failed: {exc}")
        return {}


def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
    }

    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    return tg_call("sendMessage", payload)


def edit_message(chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": parse_mode,
    }

    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    return tg_call("editMessageText", payload)


def delete_telegram_message(chat_id, message_id):
    return tg_call(
        "deleteMessage",
        {
            "chat_id": chat_id,
            "message_id": message_id,
        },
    )


def answer_callback(callback_id, text=None, show_alert=False):
    payload = {
        "callback_query_id": callback_id,
    }

    if text:
        payload["text"] = text
        payload["show_alert"] = show_alert

    return tg_call("answerCallbackQuery", payload)


def is_member(user_id):
    result = tg_call(
        "getChatMember",
        {
            "chat_id": GROUP_ID,
            "user_id": user_id,
        },
    )

    if not result.get("ok"):
        return False

    status = result.get("result", {}).get("status")
    return status in ("member", "administrator", "creator")


# --------------------------------------------------------------------------
# Keyboards
# --------------------------------------------------------------------------

REMOVE_KB = {
    "remove_keyboard": True,
}


def join_kb():
    return {
        "inline_keyboard": [
            [{"text": "🚀 গ্রুপে জয়েন করুন", "url": GROUP_LINK}],
            [{"text": "✅ আমি জয়েন করেছি", "callback_data": "verify"}],
        ]
    }


def menu_kb():
    return {
        "inline_keyboard": [
            [{"text": "🔑 লাইসেন্স কি কিনুন", "callback_data": "buy"}],
            [{"text": "🗝 আমার কি", "callback_data": "mykeys"}],
            [{"text": "💳 পেমেন্ট মেথড", "callback_data": "pay"}],
            [{"text": "🆘 সাপোর্ট", "url": GROUP_LINK}],
        ]
    }


def back_kb(target="menu"):
    return {
        "inline_keyboard": [
            [{"text": "⬅️ পিছনে", "callback_data": target}],
        ]
    }


def plans_kb():
    rows = [
        [{"text": f"🔑 {name} — ৳{price}", "callback_data": f"plan:{key}"}]
        for key, (name, _days, price) in PLANS.items()
    ]
    rows.append([{"text": "⬅️ পিছনে", "callback_data": "menu"}])
    return {"inline_keyboard": rows}


def methods_kb():
    rows = [
        [{"text": f"💳 {label}", "callback_data": f"method:{key}"}]
        for key, (label, _number) in PAY.items()
    ]
    rows.append([{"text": "⬅️ পিছনে", "callback_data": "buy"}])
    return {"inline_keyboard": rows}


def admin_kb(oid):
    return {
        "inline_keyboard": [[
            {"text": "✅ অ্যাপ্রুভ", "callback_data": f"ok:{oid}"},
            {"text": "❌ রিজেক্ট", "callback_data": f"no:{oid}"},
        ]]
    }


# --------------------------------------------------------------------------
# Message texts
# --------------------------------------------------------------------------

def esc(value):
    return html.escape(str(value or ""))


def join_text(name):
    return (
        f"👑 <b>{BRAND}</b>\n{LINE}\n"
        f"হ্যালো <b>{esc(name)}</b>! 👋\n\n"
        "চালিয়ে যেতে আগে আমাদের <b>অফিশিয়াল গ্রুপে</b> জয়েন করুন,\n"
        "তারপর নিচের <b>ভেরিফাই</b> বাটনে চাপুন।\n"
        f"{LINE}"
    )


def menu_text(name):
    return (
        f"✅ <b>ভেরিফাইড!</b>\n{LINE}\n"
        f"স্বাগতম, <b>{esc(name)}</b> 🎉\n\n"
        "নিচের মেনু থেকে বেছে নিন 👇\n"
        f"{LINE}\n<i>Powered by {BRAND}</i>"
    )


def order_text(oid, status):
    o = db["orders"][oid]
    name, _days, price = PLANS[o["plan"]]
    return (
        f"🧾 <b>নতুন অর্ডার</b> #{oid}\n{LINE}\n"
        f"ইউজার: {esc(o['name'])} (<code>{o['user']}</code>)\n"
        f"প্ল্যান: {name} — ৳{price}\n"
        f"মেথড: {PAY[o['method']][0]}\n"
        f"TrxID: <code>{o['trx']}</code>\n"
        f"স্ট্যাটাস: {status}"
    )


def show_menu(chat_id, message_id, first_name):
    edit_message(chat_id, message_id, menu_text(first_name), menu_kb())


# --------------------------------------------------------------------------
# Message handler
# --------------------------------------------------------------------------

def handle_message(message):
    chat_id = message["chat"]["id"]
    from_user = message.get("from") or {}
    user_id = from_user.get("id", chat_id)
    first_name = from_user.get("first_name", "")
    tg_username = from_user.get("username", "")

    text = (message.get("text") or "").strip()

    # Only private chats are served.
    if message["chat"].get("type") != "private":
        return

    command = (
        text.split(maxsplit=1)[0].split("@", 1)[0].lower()
        if text.startswith("/")
        else ""
    )

    # ------------------------------------------------------
    # /start
    # ------------------------------------------------------

    if command == "/start":
        user_state.pop(user_id, None)

        # Remove any old stuck reply keyboard.
        tmp = send_message(chat_id, "⏳", REMOVE_KB)
        tmp_id = tmp.get("result", {}).get("message_id")
        if tmp_id:
            delete_telegram_message(chat_id, tmp_id)

        if is_member(user_id):
            send_message(chat_id, menu_text(first_name), menu_kb())
        else:
            send_message(chat_id, join_text(first_name), join_kb())
        return

    # Other commands are ignored.
    if command:
        return

    # ------------------------------------------------------
    # Not waiting for a TrxID
    # ------------------------------------------------------

    state = user_state.get(user_id) or {}

    if not state.get("awaiting"):
        send_message(chat_id, "মেনু দেখতে /start চাপুন।")
        return

    # ------------------------------------------------------
    # TrxID received
    # ------------------------------------------------------

    trx = text.upper()

    if not (6 <= len(trx) <= 20 and trx.isalnum()):
        send_message(chat_id, "❌ ট্রানজেকশন আইডি ঠিক মনে হচ্ছে না। আবার পাঠান।")
        return

    if trx in db["trx"]:
        send_message(chat_id, "❌ এই ট্রানজেকশন আইডি আগেই ব্যবহার হয়েছে।")
        return

    pid = state.get("plan")
    mid = state.get("method")

    if pid not in PLANS or mid not in PAY:
        user_state.pop(user_id, None)
        send_message(chat_id, "আবার শুরু করুন: /start")
        return

    oid = secrets.token_hex(3)

    db["orders"][oid] = {
        "user": user_id,
        "name": first_name,
        "username": tg_username,
        "plan": pid,
        "method": mid,
        "trx": trx,
        "status": "pending",
    }
    db["trx"].append(trx)
    save_db()

    user_state.pop(user_id, None)

    send_message(ADMIN_ID, order_text(oid, "⏳ অপেক্ষমাণ"), admin_kb(oid))

    send_message(
        chat_id,
        "✅ আপনার অর্ডার জমা হয়েছে।\n"
        "পেমেন্ট যাচাই হলেই লাইসেন্স কি এখানে পাঠানো হবে। একটু অপেক্ষা করুন।",
    )


# --------------------------------------------------------------------------
# Callback handler
# --------------------------------------------------------------------------

def handle_callback(callback):
    chat_id = callback["message"]["chat"]["id"]
    message_id = callback["message"]["message_id"]
    callback_id = callback["id"]
    data = callback.get("data", "")

    from_user = callback.get("from") or {}
    user_id = from_user.get("id")
    first_name = from_user.get("first_name", "")

    # ------------------------------------------------------
    # Verify group membership
    # ------------------------------------------------------

    if data == "verify":

        if is_member(user_id):
            answer_callback(callback_id, "ভেরিফিকেশন সফল ✅")
            show_menu(chat_id, message_id, first_name)
        else:
            answer_callback(callback_id, "❌ আপনি এখনো গ্রুপে জয়েন করেননি!", True)

        return

    # ------------------------------------------------------
    # Back to main menu
    # ------------------------------------------------------

    if data == "menu":

        answer_callback(callback_id)
        user_state.pop(user_id, None)
        show_menu(chat_id, message_id, first_name)

        return

    # ------------------------------------------------------
    # Buy -> plan list
    # ------------------------------------------------------

    if data == "buy":

        if not is_member(user_id):
            answer_callback(callback_id, "❌ আগে গ্রুপে জয়েন করুন!", True)
            return

        answer_callback(callback_id)

        # Going back here cancels any waiting TrxID step.
        user_state.pop(user_id, None)

        edit_message(
            chat_id,
            message_id,
            f"🔑 <b>প্ল্যান বেছে নিন</b>\n{LINE}",
            plans_kb(),
        )

        return

    # ------------------------------------------------------
    # Plan chosen
    # ------------------------------------------------------

    if data.startswith("plan:"):

        answer_callback(callback_id)

        pid = data.split(":", 1)[1]

        if pid not in PLANS:
            return

        user_state[user_id] = {"plan": pid}

        name, _days, price = PLANS[pid]

        edit_message(
            chat_id,
            message_id,
            f"✅ প্ল্যান: <b>{name}</b> — ৳{price}\n{LINE}\n"
            "এবার পেমেন্ট মেথড বেছে নিন 👇",
            methods_kb(),
        )

        return

    # ------------------------------------------------------
    # Payment method chosen
    # ------------------------------------------------------

    if data.startswith("method:"):

        answer_callback(callback_id)

        mid = data.split(":", 1)[1]
        state = user_state.get(user_id) or {}
        pid = state.get("plan")

        if mid not in PAY or pid not in PLANS:
            edit_message(chat_id, message_id, "আবার শুরু করুন: /start")
            return

        user_state[user_id] = {
            "plan": pid,
            "method": mid,
            "awaiting": True,
        }

        name, _days, price = PLANS[pid]
        mname, number = PAY[mid]

        edit_message(
            chat_id,
            message_id,
            f"💳 <b>{mname} পেমেন্ট</b>\n{LINE}\n"
            f"প্ল্যান: <b>{name}</b>\n"
            f"পরিমাণ: <b>৳{price}</b>\n"
            f"নাম্বার: <code>{number}</code> (Personal)\n\n"
            f"১) {mname} অ্যাপ থেকে <b>Send Money</b> করুন\n"
            "২) টাকা পাঠানো হলে <b>ট্রানজেকশন আইডি (TrxID)</b> এখানে লিখে পাঠান\n"
            f"{LINE}",
            back_kb("buy"),
        )

        return

    # ------------------------------------------------------
    # Admin: Approve / Reject
    # ------------------------------------------------------

    if data.startswith("ok:") or data.startswith("no:"):

        if user_id != ADMIN_ID:
            answer_callback(callback_id, "শুধু অ্যাডমিন পারবে।", True)
            return

        action, oid = data.split(":", 1)
        o = db["orders"].get(oid)

        if not o or o["status"] != "pending":
            answer_callback(callback_id, "এটা আগেই প্রসেস হয়েছে।", True)
            return

        name, days, _price = PLANS[o["plan"]]

        if action == "ok":

            # 1) Create the key and save it to Firebase FIRST.
            #    If Firebase fails, the order stays pending so admin can retry.
            try:
                key = create_unique_key()
                save_license_to_firebase(key, o, days)
            except Exception as exc:
                print(f"[firebase] Could not save key for order {oid}: {type(exc).__name__}: {exc}")
                answer_callback(
                    callback_id,
                    "❌ Firebase-এ key সেভ হয়নি। আবার Approve চাপুন অথবা Firebase সেটিং চেক করুন।",
                    True,
                )
                return

            # 2) Save locally (for "My Keys") and mark the order approved.
            db["keys"][key] = {
                "user": o["user"],
                "days": days,
                "created": int(time.time()),
                "order": oid,
            }
            o["status"] = "approved"
            save_db()

            # 3) Send the key to the buyer.
            send_message(
                o["user"],
                f"🎉 <b>পেমেন্ট সফল!</b>\n{LINE}\n"
                f"আপনার লাইসেন্স কি ({name}):\n\n<code>{key}</code>\n\n"
                f"{LINE}\n<i>Powered by {BRAND}</i>",
            )

            answer_callback(callback_id, "অ্যাপ্রুভ হয়েছে")
            edit_message(chat_id, message_id, order_text(oid, "✅ অ্যাপ্রুভড"))

        else:

            o["status"] = "rejected"
            save_db()

            send_message(
                o["user"],
                "❌ আপনার পেমেন্ট যাচাই করা যায়নি।\n"
                "সমস্যা হলে সাপোর্টে যোগাযোগ করুন।",
            )

            answer_callback(callback_id, "রিজেক্ট হয়েছে")
            edit_message(chat_id, message_id, order_text(oid, "❌ রিজেক্টেড"))

        return

    # ------------------------------------------------------
    # My keys
    # ------------------------------------------------------

    if data == "mykeys":

        answer_callback(callback_id)

        mine = [
            (k, v)
            for k, v in db["keys"].items()
            if v["user"] == user_id
        ]

        if not mine:
            text = "আপনার এখনো কোনো কি নেই।"
        else:
            text = "🗝 <b>আপনার কি-গুলো</b>\n" + LINE + "\n"
            for k, v in mine:
                text += f"<code>{k}</code> — {v['days']} দিন\n"

        edit_message(chat_id, message_id, text, back_kb())

        return

    # ------------------------------------------------------
    # Payment info
    # ------------------------------------------------------

    if data == "pay":

        answer_callback(callback_id)

        text = f"💳 <b>পেমেন্ট মেথড</b>\n{LINE}\n"

        for _k, (n, _d, p) in PLANS.items():
            text += f"• {n} — ৳{p}\n"

        text += f"\nবিকাশ (Personal)\nনগদ (Personal)\n{LINE}\n"
        text += "কিনতে মেনু থেকে <b>লাইসেন্স কি কিনুন</b> চাপুন।"

        edit_message(chat_id, message_id, text, back_kb())

        return

    # ------------------------------------------------------
    # Unknown callback
    # ------------------------------------------------------

    answer_callback(callback_id)


# --------------------------------------------------------------------------
# Telegram Long Polling — Webhook / Flask / python-telegram-bot not used
# --------------------------------------------------------------------------

def telegram_get_updates(offset=None):
    """Fetch pending Telegram updates using the official getUpdates method."""
    params = {
        "timeout": POLLING_TIMEOUT,
        "allowed_updates": json.dumps(["message", "callback_query"]),
    }
    if offset is not None:
        params["offset"] = offset

    response = requests.get(
        f"{TELEGRAM_API}/getUpdates",
        params=params,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram getUpdates failed"))

    return payload.get("result", [])


class _HealthHandler(BaseHTTPRequestHandler):
    """Tiny HTTP responder so Render Web Services detect an open port."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot is running.")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass  # keep the logs clean


def start_health_server():
    """Bind to Render's PORT in a background thread (the bot itself still uses polling)."""
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[startup] Health server listening on port {port}.")


def start_self_ping():
    """
    Render free Web Services sleep after ~15 minutes without inbound traffic.
    Pinging our own public URL keeps the bot awake. RENDER_EXTERNAL_URL is set by Render.
    """
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return

    def loop():
        while True:
            time.sleep(600)  # every 10 minutes
            try:
                requests.get(url, timeout=15)
            except requests.RequestException as exc:
                print(f"[selfping] failed: {exc}")

    threading.Thread(target=loop, daemon=True).start()
    print(f"[startup] Self-ping enabled for {url}.")


def start_polling():
    """Start the bot directly; the hosting platform only needs to run this file."""
    start_health_server()
    start_self_ping()

    if not BOT_TOKEN or BOT_TOKEN in ("টোকেন_এখানে", "PASTE_YOUR_TELEGRAM_BOT_TOKEN_HERE"):
        raise RuntimeError(
            "BOT_TOKEN is not set. Open bot_polling.py and replace the BOT_TOKEN value "
            "with the token from @BotFather."
        )

    # Validate the token before entering the infinite polling loop.
    me = tg_call("getMe", {})
    if not me.get("ok"):
        raise RuntimeError(
            "Telegram bot authentication failed. Check BOT_TOKEN in the Configuration section."
        )

    bot_user = me.get("result", {}).get("username", "unknown")
    print(f"[startup] @{bot_user} connected successfully.")
    print("[startup] Firebase configuration loaded; Firebase is used when a license key is approved.")

    # Polling and webhooks cannot be used at the same time. Remove any old webhook.
    deleted = tg_call("deleteWebhook", {"drop_pending_updates": False})
    if not deleted.get("ok"):
        raise RuntimeError(
            "Could not disable the previous webhook: "
            + str(deleted.get("description", "Telegram API error"))
        )

    print("[startup] Webhook disabled. Long polling is now active.")
    print("[startup] Waiting for Telegram messages…")

    offset = None

    while True:
        try:
            updates = telegram_get_updates(offset)

            for update in updates:
                update_id = update.get("update_id")

                try:
                    if "message" in update:
                        handle_message(update["message"])
                    elif "callback_query" in update:
                        handle_callback(update["callback_query"])
                except Exception as exc:
                    # Never fail silently: log the reason and notify the affected chat.
                    print(f"[update] Error processing update {update_id}: {type(exc).__name__}: {exc}")
                    try:
                        if "message" in update:
                            failed_chat_id = update["message"].get("chat", {}).get("id")
                            if failed_chat_id is not None:
                                send_message(
                                    failed_chat_id,
                                    "⚠️ <b>সার্ভার এরর</b>\n\n"
                                    "এই কাজটি সম্পন্ন করা যায়নি। একটু পরে আবার চেষ্টা করুন।",
                                )
                        elif "callback_query" in update:
                            answer_callback(
                                update["callback_query"].get("id", ""),
                                "Server error. Please try again.",
                                True,
                            )
                    except Exception as notify_exc:
                        print(f"[notify] Could not send error notice: {notify_exc}")

                # Acknowledge this update on the next getUpdates request.
                if update_id is not None:
                    offset = update_id + 1

        except KeyboardInterrupt:
            print("[shutdown] Polling stopped by the hosting process.")
            break
        except requests.RequestException as exc:
            print(f"[polling] Network error: {exc}. Reconnecting in {RETRY_DELAY}s…")
            time.sleep(RETRY_DELAY)
        except Exception as exc:
            print(f"[polling] Unexpected error: {exc}. Retrying in {RETRY_DELAY}s…")
            time.sleep(RETRY_DELAY)


# --------------------------------------------------------------------------
# Start bot process
# --------------------------------------------------------------------------

if __name__ == "__main__":
    start_polling()
