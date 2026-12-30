import os
import time
import random
import threading
import requests
import pandas as pd
import numpy as np
import telebot
import telebot.types
import schedule
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timedelta
from openai import OpenAI

# ==========================================
# ۱. تنظیمات
# ==========================================
TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TOKEN)

MY_CHAT_ID = os.getenv("MY_CHAT_ID", "7232581146")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1005638078036")
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://my-telegram-bot-gso9.onrender.com")

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
groq_client = OpenAI(
    base_url="https://api.groq.com/openai/v1",
    api_key=GROQ_API_KEY
)
GROQ_MODEL = "openai/gpt-oss-20b"

TIMEFRAME = "5m"
CHECK_INTERVAL_MINUTES = 5

SIGNAL_COOLDOWN_SECONDS = 1800
OPPOSITE_COOLDOWN_SECONDS = 3600

ORB_SESSIONS = [
    {"name": "London", "start_hour": 10, "start_minute": 30, "end_hour": 11, "end_minute": 0},
    {"name": "New York", "start_hour": 17, "start_minute": 0, "end_hour": 17, "end_minute": 30},
]

MAX_SIGNALS_PER_DAY = 4

PIP_VALUE = 0.1
MAX_SL_PIPS = 30
TP1_PIPS = 20
TP2_PIPS = 40
TP3_PIPS = 60
TP4_PIPS = 80

ATR_PERIOD = 14
ATR_RANGE_MULTIPLIER = 1.5

MONITOR_INTERVAL_SECONDS = 5
MIN_SIGNAL_LIFETIME_SECONDS = 10

signal_history = []
daily_signal_count = {}
current_day = None

# ==========================================
# ۲. دریافت داده و اندیکاتورها
# ==========================================
def get_xauusd_ohlc(interval=TIMEFRAME, limit=200):
    url = "https://biquote.io/api/XAUUSD/ohlc"
    params = {"interval": interval, "limit": limit}
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    df = pd.DataFrame(data["bars"])
    df["openTime"] = pd.to_datetime(df["openTime"])
    df = df.set_index("openTime").sort_index()
    if "isOpen" in df.columns:
        df = df[df["isOpen"] == False]
    return df

def get_live_price():
    try:
        url = "https://biquote.io/api/XAUUSD"
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            data = r.json()
            price = data.get("mid") or data.get("price") or data.get("bid") or data.get("ask")
            if price is not None:
                return float(price)
    except Exception as e:
        print(f"خطا در دریافت قیمت لحظه‌ای: {e}")
    return None

def calculate_atr(df, period=ATR_PERIOD):
    high_low = df["high"] - df["low"]
    high_close = np.abs(df["high"] - df["close"].shift())
    low_close = np.abs(df["low"] - df["close"].shift())
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.rolling(window=period).mean()

def round_price(price):
    return round(round(price * 10) / 10, 2)

# ==========================================
# ۳. تشخیص ORB و SMC
# ==========================================
def get_active_orb_session(now):
    for session in ORB_SESSIONS:
        start = now.replace(hour=session["start_hour"], minute=session["start_minute"], second=0, microsecond=0)
        end = now.replace(hour=session["end_hour"], minute=session["end_minute"], second=0, microsecond=0)
        if start <= now <= end:
            return session
    return None

def get_orb_range(df, session, now):
    start = now.replace(hour=session["start_hour"], minute=session["start_minute"], second=0, microsecond=0)
    end = now.replace(hour=session["end_hour"], minute=session["end_minute"], second=0, microsecond=0)
    orb_data = df[(df.index >= start) & (df.index <= end)]
    if orb_data.empty:
        return None, None
    return float(orb_data["high"].max()), float(orb_data["low"].min())

def detect_order_block(df, direction):
    if len(df) < 10:
        return None
    for i in range(len(df) - 3, -1, -1):
        candle = df.iloc[i]
        next_candle = df.iloc[i + 1]
        body = abs(candle["close"] - candle["open"])
        next_body = abs(next_candle["close"] - next_candle["open"])
        if direction == "BUY":
            if candle["close"] < candle["open"] and next_candle["close"] > next_candle["open"] and next_body > body * 1.5:
                return {"high": float(candle["high"]), "low": float(candle["low"])}
        else:
            if candle["close"] > candle["open"] and next_candle["close"] < next_candle["open"] and next_body > body * 1.5:
                return {"high": float(candle["high"]), "low": float(candle["low"])}
    return None

def detect_fvg(df, direction):
    if len(df) < 5:
        return None
    for i in range(len(df) - 3, len(df) - 1):
        if i < 1:
            continue
        c1 = df.iloc[i - 1]
        c3 = df.iloc[i + 1]
        if direction == "BUY":
            if c3["low"] > c1["high"]:
                return {"high": float(c3["low"]), "low": float(c1["high"])}
        else:
            if c3["high"] < c1["low"]:
                return {"high": float(c1["low"]), "low": float(c3["high"])}
    return None

def detect_liquidity_sweep(df, direction):
    if len(df) < 10:
        return False
    recent = df.iloc[-10:]
    last = df.iloc[-1]
    if direction == "BUY":
        prev_low = recent["low"].iloc[:-1].min()
        return last["low"] < prev_low and last["close"] > prev_low
    else:
        prev_high = recent["high"].iloc[:-1].max()
        return last["high"] > prev_high and last["close"] < prev_high

def check_strategy(df, now):
    if len(df) < 50:
        return None, None, None, None
    session = get_active_orb_session(now)
    if session is None:
        return None, None, None, None
    orb_high, orb_low = get_orb_range(df, session, now)
    if orb_high is None or orb_low is None:
        return None, None, None, None
    atr_series = calculate_atr(df)
    last_atr = float(atr_series.iloc[-1]) if not pd.isna(atr_series.iloc[-1]) else 0
    if last_atr == 0:
        return None, None, None, None
    orb_range = orb_high - orb_low
    if orb_range < last_atr * ATR_RANGE_MULTIPLIER:
        print(f"ORB range خیلی کوچیک ({orb_range:.2f})")
        return None, None, None, None
    last = df.iloc[-1]
    if last["close"] > orb_high:
        direction = "BUY"
    elif last["close"] < orb_low:
        direction = "SELL"
    else:
        return None, None, None, None
    ob = detect_order_block(df, direction)
    fvg = detect_fvg(df, direction)
    sweep = detect_liquidity_sweep(df, direction)
    if not (ob or fvg):
        return None, None, None, None
    if not sweep:
        return None, None, None, None
    if ob:
        if direction == "BUY":
            sl = round_price(ob["low"] - 2 * PIP_VALUE)
        else:
            sl = round_price(ob["high"] + 2 * PIP_VALUE)
    else:
        if direction == "BUY":
            sl = round_price(fvg["low"] - 2 * PIP_VALUE)
        else:
            sl = round_price(fvg["high"] + 2 * PIP_VALUE)
    entry = round_price(float(last["close"]))
    sl_distance_pips = abs(entry - sl) / PIP_VALUE
    if sl_distance_pips > MAX_SL_PIPS:
        if direction == "BUY":
            sl = round_price(entry - MAX_SL_PIPS * PIP_VALUE)
        else:
            sl = round_price(entry + MAX_SL_PIPS * PIP_VALUE)
    return direction, entry, sl, session["name"]

# ==========================================
# ۴. وضعیت‌ها و پیام‌ها
# ==========================================
last_signal_direction = None
last_signal_time = None
analyze_lock = threading.Lock()
signal_lock = threading.Lock()
active_signals = {}

def record_signal_result(sig, result, close_time):
    open_time = sig.get("open_time", pd.Timestamp.now(tz="Asia/Tehran"))
    lifetime = (close_time - open_time).total_seconds()
    ignored = lifetime < MIN_SIGNAL_LIFETIME_SECONDS
    signal_history.append({
        "time": open_time,
        "close_time": close_time,
        "lifetime": lifetime,
        "direction": sig["direction"],
        "entry": sig["entry"],
        "sl": sig["sl"],
        "tp1": sig["tp1"],
        "tp2": sig["tp2"],
        "tp3": sig["tp3"],
        "tp4": sig.get("tp4", 0),
        "result": result,
        "source": "5m",
        "ignored": ignored
    })

def send_signal_and_get_id(text):
    user_msg_id = None
    channel_msg_id = None
    try:
        sent_user = bot.send_message(MY_CHAT_ID, text)
        user_msg_id = sent_user.message_id
    except Exception as e:
        print(f"خطا ارسال به کاربر: {e}")
    if CHANNEL_ID:
        try:
            sent_channel = bot.send_message(CHANNEL_ID, text)
            channel_msg_id = sent_channel.message_id
        except Exception as e:
            print(f"خطا ارسال به کانال: {e}")
    return user_msg_id, channel_msg_id

def send_reply_to_signal(sig, text):
    user_msg_id = sig.get("user_msg_id")
    channel_msg_id = sig.get("channel_msg_id")
    try:
        if user_msg_id:
            bot.send_message(MY_CHAT_ID, text, reply_to_message_id=user_msg_id)
        else:
            bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا ارسال ریپلای به کاربر: {e}")
    if CHANNEL_ID:
        try:
            if channel_msg_id:
                bot.send_message(CHANNEL_ID, text, reply_to_message_id=channel_msg_id)
            else:
                bot.send_message(CHANNEL_ID, text)
        except Exception as e:
            print(f"خطا ارسال ریپلای به کانال: {e}")

def send_sl_message(sig):
    send_reply_to_signal(sig, "❌ SL")
    record_signal_result(sig, "SL", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp1_message(sig):
    send_reply_to_signal(sig, "✅ TP 1\n(20 pip)")
    record_signal_result(sig, "TP1", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp2_message(sig):
    send_reply_to_signal(sig, "✅ TP 2\n(40 pip)")
    record_signal_result(sig, "TP2", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp3_message(sig):
    send_reply_to_signal(sig, "✅ TP 3\n(60 pip)")
    record_signal_result(sig, "TP3", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp4_message(sig):
    send_reply_to_signal(sig, "✅ FULL TARGET\n(80 pip)")
    record_signal_result(sig, "TP4", pd.Timestamp.now(tz="Asia/Tehran"))

def send_signal_message(direction, entry, sl, tp1, tp2, tp3, tp4, now, session_name):
    if direction == "BUY":
        title = "🟢🟢🟢 سیگنال خرید (Buy) 🟢🟢🟢"
    else:
        title = "🔴🔴🔴 سیگنال فروش (Sell) 🔴🔴🔴"
    text = (
        f"{title}\n\n"
        f"نماد: XAUUSD (طلا)\n\n"
        f"⚪ قیمت ورود: {entry:.2f}\n\n"
        f"🟢 TP1: {tp1:.2f}\n\n"
        f"🟢 TP2: {tp2:.2f}\n\n"
        f"🟢 TP3: {tp3:.2f}\n\n"
        f"🟢 TP4: {tp4:.2f}\n\n"
        f"🔴 SL: {sl:.2f}\n\n"
        f"سشن: {session_name}\n\n"
        f"زمان: {now.strftime('%Y-%m-%d %H:%M')} (ایران)"
    )
    return send_signal_and_get_id(text)

# ==========================================
# ۵. مانیتور زنده TP/SL
# ==========================================
def live_monitor_loop():
    while True:
        try:
            with signal_lock:
                signals_copy = dict(active_signals)
            if not signals_copy:
                time.sleep(MONITOR_INTERVAL_SECONDS)
                continue
            price = get_live_price()
            if price is None:
                time.sleep(MONITOR_INTERVAL_SECONDS)
                continue
            for key, sig in signals_copy.items():
                direction = sig["direction"]
                sl = sig["sl"]
                tp1, tp2, tp3, tp4 = sig["tp1"], sig["tp2"], sig["tp3"], sig.get("tp4", 0)
                hit = None
                if direction == "BUY":
                    if price <= sl:
                        hit = "SL"
                    elif tp4 and price >= tp4:
                        hit = "TP4"
                    elif price >= tp3 and not sig.get("tp3_sent", False):
                        hit = "TP3"
                    elif price >= tp2 and not sig.get("tp2_sent", False):
                        hit = "TP2"
                    elif price >= tp1 and not sig.get("tp1_sent", False):
                        hit = "TP1"
                else:
                    if price >= sl:
                        hit = "SL"
                    elif tp4 and price <= tp4:
                        hit = "TP4"
                    elif price <= tp3 and not sig.get("tp3_sent", False):
                        hit = "TP3"
                    elif price <= tp2 and not sig.get("tp2_sent", False):
                        hit = "TP2"
                    elif price <= tp1 and not sig.get("tp1_sent", False):
                        hit = "TP1"
                if hit == "SL":
                    if sig.get("tp1_sent", False) or sig.get("tp2_sent", False) or sig.get("tp3_sent", False):
                        pass
                    else:
                        send_sl_message(sig)
                    with signal_lock:
                        active_signals.pop(key, None)
                elif hit == "TP4":
                    send_tp4_message(sig)
                    with signal_lock:
                        active_signals.pop(key, None)
                elif hit == "TP3":
                    send_tp3_message(sig)
                    with signal_lock:
                        if key in active_signals:
                            active_signals[key]["tp3_sent"] = True
                elif hit == "TP2":
                    send_tp2_message(sig)
                    with signal_lock:
                        if key in active_signals:
                            active_signals[key]["tp2_sent"] = True
                elif hit == "TP1":
                    send_tp1_message(sig)
                    with signal_lock:
                        if key in active_signals:
                            active_signals[key]["tp1_sent"] = True
        except Exception as e:
            print(f"خطا مانیتور زنده: {e}")
        time.sleep(MONITOR_INTERVAL_SECONDS)

# ==========================================
# ۶. تحلیل اصلی
# ==========================================
def analyze_and_send():
    global last_signal_direction, last_signal_time, current_day, daily_signal_count
    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        today = now.strftime("%Y-%m-%d")
        if current_day != today:
            current_day = today
            daily_signal_count = {}
        count = daily_signal_count.get(today, 0)
        if count >= MAX_SIGNALS_PER_DAY:
            print(f"حداکثر سیگنال روزانه ({MAX_SIGNALS_PER_DAY}) رسیده.")
            return
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 50:
            return
        with signal_lock:
            if len(active_signals) >= 1:
                return
        direction, entry, sl, session_name = check_strategy(df, now)
        if direction is None:
            print(f"بررسی {now.strftime('%H:%M')} - سیگنالی نیست.")
            return
        if last_signal_time is not None:
            elapsed = (now - last_signal_time).total_seconds()
            if elapsed < SIGNAL_COOLDOWN_SECONDS:
                return
            if direction != last_signal_direction and elapsed < OPPOSITE_COOLDOWN_SECONDS:
                return
        if direction == "BUY":
            tp1 = round_price(entry + TP1_PIPS * PIP_VALUE)
            tp2 = round_price(entry + TP2_PIPS * PIP_VALUE)
            tp3 = round_price(entry + TP3_PIPS * PIP_VALUE)
            tp4 = round_price(entry + TP4_PIPS * PIP_VALUE)
        else:
            tp1 = round_price(entry - TP1_PIPS * PIP_VALUE)
            tp2 = round_price(entry - TP2_PIPS * PIP_VALUE)
            tp3 = round_price(entry - TP3_PIPS * PIP_VALUE)
            tp4 = round_price(entry - TP4_PIPS * PIP_VALUE)
        user_msg_id, channel_msg_id = send_signal_message(direction, entry, sl, tp1, tp2, tp3, tp4, now, session_name)
        with signal_lock:
            sig_key = f"main_{now.strftime('%Y%m%d%H%M%S')}"
            active_signals[sig_key] = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "tp4": tp4,
                "tp1_sent": False,
                "tp2_sent": False,
                "tp3_sent": False,
                "open_time": now,
                "source": "5m",
                "user_msg_id": user_msg_id,
                "channel_msg_id": channel_msg_id
            }
        daily_signal_count[today] = count + 1
        last_signal_direction = direction
        last_signal_time = now
    except Exception as e:
        print(f"خطا در تحلیل: {e}")
    finally:
        analyze_lock.release()

# ==========================================
# ۷. گزارشات سیگنال
# ==========================================
def build_signal_report(period):
    now = pd.Timestamp.now(tz="Asia/Tehran")
    if period == "daily":
        if now.hour < 21:
            return "⏳ هنوز زمان گزارش روزانه نرسیده (بعد از ساعت ۹ شب امتحان کن)."
        start = now.replace(hour=9, minute=0, second=0, microsecond=0)
        end = now.replace(hour=21, minute=0, second=0, microsecond=0)
        label = "روزانه"
        filtered = [s for s in signal_history if start <= s["time"] < end and not s.get("ignored", False)]
    elif period == "weekly":
        days_since_monday = now.weekday()
        monday = now - timedelta(days=days_since_monday)
        monday = monday.replace(hour=9, minute=0, second=0, microsecond=0)
        if not (now.weekday() == 4 and now.hour >= 21) and now.weekday() < 4:
            return "⏳ هنوز زمان گزارش هفتگی نرسیده (بعد از ۹ شب جمعه امتحان کن)."
        if now.weekday() in (5, 6):
            monday = monday - timedelta(days=7)
        friday = monday + timedelta(days=4)
        end = friday.replace(hour=21, minute=0, second=0, microsecond=0)
        start = monday
        label = "هفتگی"
        filtered = [s for s in signal_history if start <= s["time"] < end and not s.get("ignored", False)]
    else:
        return "بازه نامعتبر."

    if not filtered:
        return f"📊 گزارش {label}: هیچ سیگنالی در این بازه ثبت نشده است."

    grouped = {}
    for s in filtered:
        key = (s["direction"], s["entry"], s["time"])
        if key not in grouped:
            grouped[key] = []
        grouped[key].append(s["result"])

    total = len(grouped)
    wins = 0
    losses = 0
    tp1_count = 0
    tp2_count = 0
    tp3_count = 0
    tp4_count = 0
    sl_count = 0
    for key, results in grouped.items():
        has_tp = any(r in ("TP1", "TP2", "TP3", "TP4") for r in results)
        if has_tp:
            wins += 1
        elif "SL" in results:
            losses += 1
        tp1_count += results.count("TP1")
        tp2_count += results.count("TP2")
        tp3_count += results.count("TP3")
        tp4_count += results.count("TP4")
        sl_count += results.count("SL")
    win_rate = (wins / total * 100) if total > 0 else 0

    text = (
        f"تعداد سیگنال : {total}\n"
        f"سود : {wins}\n"
        f"ضرر : {losses}\n\n"
        f"Tp 1 : {tp1_count}\n\n"
        f"Tp 2 : {tp2_count}\n\n"
        f"Tp 3 : {tp3_count}\n\n"
        f"Tp 4 : {tp4_count}\n\n"
        f"Sl : {sl_count}\n\n"
        f"وین ریت : {win_rate:.2f}"
    )
    return text

# ==========================================
# ۸. دستیار هوش مصنوعی Groq (با جستجوی وب)
# ==========================================
@bot.message_handler(func=lambda msg: msg.text and not msg.text.startswith('/') and msg.text != "📈 گزارشات سیگنال‌ها")
def handle_ai_chat(message):
    try:
        bot.send_chat_action(message.chat.id, 'typing')
        response = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[
                {"role": "system", "content": "تو یک دستیار هوشمند فارسی‌زبان هستی که به سوالات کاربران درباره بازار طلا، ارز دیجیتال و ترید پاسخ می‌دهی. پاسخ‌هایت کوتاه، دقیق و مفید باشند. اگه ازت درباره اخبار لحظه‌ای پرسیده شد، از قابلیت جستجوی وب استفاده کن. هرگز از فرمت Markdown استفاده نکن. فقط متن ساده بنویس. از ** و | و # استفاده نکن. لیست‌ها رو فقط با خط تیره - بنویس. جدول نکش."},
                {"role": "user", "content": message.text}
            ],
            tools=[{"type": "browser_search"}],
            max_tokens=1024,
            temperature=0.7
        )
        reply_text = response.choices[0].message.content
        bot.reply_to(message, reply_text)
    except Exception as e:
        print(f"خطا Groq: {e}")
        bot.reply_to(message, f"❌ خطا در پردازش: {e}")

# ==========================================
# ۹. منوی اصلی
# ==========================================
def main_reply_keyboard():
    keyboard = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    btn1 = telebot.types.KeyboardButton("📈 گزارشات سیگنال‌ها")
    keyboard.add(btn1)
    return keyboard

@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    welcome_text = (
        "خیلی خوش اومدی رفیق\n"
        "اینجا قراره ترس‌هاتو کنار بزاری\n"
        "😎 و جزو آدم‌های قدرتمند توی این دنیا بشی 😎\n\n"
        "هر سوالی درباره ترید و بازار داری بپرس، جواب می‌دم."
    )
    bot.reply_to(message, welcome_text, reply_markup=main_reply_keyboard())

@bot.message_handler(func=lambda msg: msg.text == "📈 گزارشات سیگنال‌ها")
def handle_reports_menu(message):
    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn_daily = telebot.types.InlineKeyboardButton("📅 گزارش روزانه", callback_data="rep_daily")
    btn_weekly = telebot.types.InlineKeyboardButton("🗓 گزارش هفتگی", callback_data="rep_weekly")
    keyboard.add(btn_daily, btn_weekly)
    bot.reply_to(message, "نوع گزارش را انتخاب کن:", reply_markup=keyboard)

@bot.callback_query_handler(func=lambda call: call.data.startswith("rep_"))
def handle_report_callback(call):
    try:
        if call.data == "rep_daily":
            text = build_signal_report("daily")
        elif call.data == "rep_weekly":
            text = build_signal_report("weekly")
        else:
            text = "بازه نامعتبر."
        bot.answer_callback_query(call.id)
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا در پردازش گزارش: {e}")
        try:
            bot.answer_callback_query(call.id, text="خطایی رخ داد.")
        except Exception:
            pass

# ==========================================
# ۱۰. زمان‌بند و وب‌سرور
# ==========================================
def run_scheduler():
    schedule.every(CHECK_INTERVAL_MINUTES).minutes.do(analyze_and_send)
    analyze_and_send()
    while True:
        schedule.run_pending()
        time.sleep(1)

class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            update = telebot.types.Update.de_json(body)
            bot.process_new_updates([update])
        except Exception as e:
            print(f"خطا وب‌هوک: {e}")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass

def run_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), WebhookHandler)
    server.serve_forever()

# ==========================================
# ۱۱. اجرا
# ==========================================
if __name__ == "__main__":
    try:
        bot.remove_webhook()
        bot.set_webhook(url=f"{PUBLIC_URL}/webhook", allowed_updates=["message", "callback_query"])
        print(f"Webhook set to: {PUBLIC_URL}/webhook")
    except Exception as e:
        print(f"خطا وب‌هوک: {e}")

    threading.Thread(target=run_scheduler, daemon=True).start()
    threading.Thread(target=live_monitor_loop, daemon=True).start()
    print("Gold Bot is running (SMC + ORB + AI Chat with Web Search)... 🚀")
    run_server()