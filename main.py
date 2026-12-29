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

# ==========================================
# ۱. تنظیمات
# ==========================================
TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TOKEN)

MY_CHAT_ID = os.getenv("MY_CHAT_ID", "7232581146")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1005638078036")
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://my-telegram-bot-gso9.onrender.com")

TIMEFRAME = "1m"
CHECK_INTERVAL_MINUTES = 1

SIGNAL_COOLDOWN_SECONDS = 60
OPPOSITE_COOLDOWN_SECONDS = 180

SIGNAL_START_HOUR = 9
SIGNAL_END_HOUR = 21

STRUCTURE_LOOKBACK = 5
RSI_PERIOD = 14

ATR_PERIOD = 14
MIN_ATR_PIPS = 2

# فیلتر رنج
ADX_PERIOD = 14
ADX_MIN = 20
ATR_RANGE_MULTIPLIER = 0.8

PIP_VALUE = 0.1
SL_PIPS = 20
TP1_PIPS = 20
TP2_PIPS = 40
TP3_PIPS = 60
TP4_PIPS = 80

MAX_ACTIVE_SIGNALS = 3

MONITOR_INTERVAL_SECONDS = 5

# حداقل زمان برای ثبت در گزارش (۱۰ ثانیه)
MIN_SIGNAL_LIFETIME_SECONDS = 10

signal_history = []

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

def calculate_rsi(df, period=RSI_PERIOD):
    delta = df["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))

def calculate_atr(df, period=ATR_PERIOD):
    high_low = df["high"] - df["low"]
    high_close = np.abs(df["high"] - df["close"].shift())
    low_close = np.abs(df["low"] - df["close"].shift())
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.rolling(window=period).mean()

def calculate_adx(df, period=ADX_PERIOD):
    high = df["high"]
    low = df["low"]
    close = df["close"]
    plus_dm = high.diff()
    minus_dm = -low.diff()
    plus_dm = plus_dm.where((plus_dm > minus_dm) & (plus_dm > 0), 0.0)
    minus_dm = minus_dm.where((minus_dm > plus_dm) & (minus_dm > 0), 0.0)
    tr1 = high - low
    tr2 = (high - close.shift()).abs()
    tr3 = (low - close.shift()).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.rolling(window=period).mean()
    plus_di = 100 * (plus_dm.rolling(window=period).mean() / atr)
    minus_di = 100 * (minus_dm.rolling(window=period).mean() / atr)
    dx = 100 * ((plus_di - minus_di).abs() / (plus_di + minus_di))
    adx = dx.rolling(window=period).mean()
    return adx

def round_price(price):
    """گرد کردن قیمت به مضرب ۰.۱۰"""
    return round(round(price * 10) / 10, 2)

# ==========================================
# ۳. تشخیص شکست ساختار + فیلتر رنج
# ==========================================
def detect_structure_break(df):
    if len(df) < STRUCTURE_LOOKBACK + 5:
        return None
    recent = df.iloc[-STRUCTURE_LOOKBACK-1:-1]
    last = df.iloc[-1]
    resistance = recent["high"].max()
    support = recent["low"].min()
    if last["close"] > resistance:
        return "BUY"
    if last["close"] < support:
        return "SELL"
    return None

def check_strategy(df):
    if len(df) < 40:
        return None, None
    rsi_series = calculate_rsi(df)
    atr_series = calculate_atr(df)
    adx_series = calculate_adx(df)
    last_rsi = float(rsi_series.iloc[-1])
    last_atr = float(atr_series.iloc[-1]) if not pd.isna(atr_series.iloc[-1]) else 0
    last_adx = float(adx_series.iloc[-1]) if not pd.isna(adx_series.iloc[-1]) else 0
    avg_atr = float(atr_series.iloc[-20:].mean()) if not pd.isna(atr_series.iloc[-20:].mean()) else 0

    if last_atr < MIN_ATR_PIPS * PIP_VALUE:
        print(f"ATR پایین ({last_atr:.2f}) - بازار رنج.")
        return None, None

    if last_adx < ADX_MIN:
        print(f"ADX پایین ({last_adx:.1f}) - بازار رنج.")
        return None, None
    if avg_atr > 0 and last_atr < avg_atr * ATR_RANGE_MULTIPLIER:
        print(f"ATR نسبی پایین ({last_atr:.2f} < {avg_atr * ATR_RANGE_MULTIPLIER:.2f}) - بازار رنج.")
        return None, None

    breakout_dir = detect_structure_break(df)
    if breakout_dir is None:
        return None, None
    if breakout_dir == "BUY":
        rsi_ok = last_rsi > 45
    else:
        rsi_ok = last_rsi < 55
    if not rsi_ok:
        return None, None
    return breakout_dir, "متوسط"

# ==========================================
# ۴. وضعیت‌ها و پیام‌ها
# ==========================================
last_signal_direction = None
last_signal_time = None
analyze_lock = threading.Lock()
signal_lock = threading.Lock()
active_signals = {}

def record_signal_result(sig, result, close_time):
    """ثبت نتیجه سیگنال در تاریخچه با بررسی زمان"""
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
        "source": sig.get("source", "1m"),
        "ignored": ignored
    })

def send_signal_and_get_id(text):
    user_msg_id = None
    channel_msg_id = None
    try:
        sent_user = bot.send_message(MY_CHAT_ID, text, parse_mode="Markdown")
        user_msg_id = sent_user.message_id
    except Exception as e:
        print(f"خطا ارسال به کاربر: {e}")
    if CHANNEL_ID:
        try:
            sent_channel = bot.send_message(CHANNEL_ID, text, parse_mode="Markdown")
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
    text = "❌ SL"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "SL", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp1_message(sig):
    text = "✅ TP 1\n(20 pip)"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP1", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp2_message(sig):
    text = "✅ TP 2\n(40 pip)"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP2", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp3_message(sig):
    text = "✅ TP 3\n(60 pip)"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP3", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp4_message(sig):
    text = "✅ FULL TARGET\n(80 pip)"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP4", pd.Timestamp.now(tz="Asia/Tehran"))

def send_signal_message(direction, entry, sl, tp1, tp2, tp3, tp4, now, tf=TIMEFRAME):
    if direction == "BUY":
        title = "🟢🟢🟢 سیگنال خرید (Buy) 🟢🟢🟢"
    else:
        title = "🔴🔴🔴 سیگنال فروش (Sell) 🔴🔴🔴"
    text = (
        f"{title}\n\n"
        f"نماد: XAUUSD (طلا)\n\n"
        f"⚪ قیمت ورود: **{entry:.2f}**\n\n"
        f"🟢 TP1: {tp1:.2f}\n\n"
        f"🟢 TP2: {tp2:.2f}\n\n"
        f"🟢 TP3: {tp3:.2f}\n\n"
        f"🟢 TP4: {tp4:.2f}\n\n"
        f"🔴 SL: {sl:.2f}\n\n"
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
    global last_signal_direction, last_signal_time
    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        if not (SIGNAL_START_HOUR <= now.hour < SIGNAL_END_HOUR):
            print(f"خارج از بازه سیگنال ({now.strftime('%H:%M')})")
            return
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 40:
            return
        with signal_lock:
            if len(active_signals) >= MAX_ACTIVE_SIGNALS:
                return
        direction, strength = check_strategy(df)
        if direction is None:
            print(f"بررسی {now.strftime('%H:%M')} - سیگنالی نیست.")
            return
        if last_signal_time is not None:
            elapsed = (now - last_signal_time).total_seconds()
            if elapsed < SIGNAL_COOLDOWN_SECONDS:
                return
            if direction != last_signal_direction and elapsed < OPPOSITE_COOLDOWN_SECONDS:
                return
        entry = round_price(float(df["close"].iloc[-1]))
        if direction == "BUY":
            sl = round_price(entry - SL_PIPS * PIP_VALUE)
            tp1 = round_price(entry + TP1_PIPS * PIP_VALUE)
            tp2 = round_price(entry + TP2_PIPS * PIP_VALUE)
            tp3 = round_price(entry + TP3_PIPS * PIP_VALUE)
            tp4 = round_price(entry + TP4_PIPS * PIP_VALUE)
        else:
            sl = round_price(entry + SL_PIPS * PIP_VALUE)
            tp1 = round_price(entry - TP1_PIPS * PIP_VALUE)
            tp2 = round_price(entry - TP2_PIPS * PIP_VALUE)
            tp3 = round_price(entry - TP3_PIPS * PIP_VALUE)
            tp4 = round_price(entry - TP4_PIPS * PIP_VALUE)
        user_msg_id, channel_msg_id = send_signal_message(direction, entry, sl, tp1, tp2, tp3, tp4, now, tf=TIMEFRAME)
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
                "source": "1m",
                "user_msg_id": user_msg_id,
                "channel_msg_id": channel_msg_id
            }
        last_signal_direction = direction
        last_signal_time = now
    except Exception as e:
        print(f"خطا در تحلیل: {e}")
    finally:
        analyze_lock.release()

# ==========================================
# ۷. گزارشات سیگنال (با حذف سیگنال‌های کمتر از ۱۰ ثانیه)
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
# ۸. منوی اصلی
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
        "😎 و جزو آدم‌های قدرتمند توی این دنیا بشی 😎"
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
# ۹. زمان‌بند و وب‌سرور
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
# ۱۰. اجرا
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
    print("Gold Bot is running (Range Filter + New Format + Ignore <10s)... 🚀")
    run_server()