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

SIGNAL_COOLDOWN_SECONDS = 300      # ۵ دقیقه هم‌جهت
OPPOSITE_COOLDOWN_SECONDS = 900    # ۱۵ دقیقه مخالف

SIGNAL_START_HOUR = 9
SIGNAL_END_HOUR = 21

# استراتژی جدید: شکست ساختار + واگرایی RSI + VWAP + حجم
STRUCTURE_LOOKBACK = 20      # تعداد کندل برای تشخیص سقف/کف
RSI_PERIOD = 14
RSI_DIVERGENCE_LOOKBACK = 30  # تعداد کندل برای بررسی واگرایی
VOLUME_MULTIPLIER = 2.0       # حجم باید ۲ برابر میانگین باشه
VWAP_PERIOD = 20              # دوره VWAP

PIP_VALUE = 0.1
SL_PIPS = 30
TP1_PIPS = 30
TP2_PIPS = 60
TP3_PIPS = 90

GUARANTEED_SL_PIPS = 50
GUARANTEED_TP1_PIPS = 50
GUARANTEED_TP2_PIPS = 100

MONITOR_INTERVAL_SECONDS = 5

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

def calculate_vwap(df, period=VWAP_PERIOD):
    typical_price = (df["high"] + df["low"] + df["close"]) / 3
    vwap = (typical_price * df["volume"]).rolling(window=period).sum() / df["volume"].rolling(window=period).sum()
    return vwap

# ==========================================
# ۳. تشخیص شکست ساختار و واگرایی
# ==========================================
def detect_structure_break(df):
    """تشخیص شکست سقف یا کف ۲۰ کندل اخیر با حجم بالا"""
    if len(df) < STRUCTURE_LOOKBACK + 5:
        return None
    recent = df.iloc[-STRUCTURE_LOOKBACK-1:-1]
    last = df.iloc[-1]
    resistance = recent["high"].max()
    support = recent["low"].min()
    avg_volume = df["volume"].iloc[-STRUCTURE_LOOKBACK-1:-1].mean()
    volume_ok = last["volume"] >= avg_volume * VOLUME_MULTIPLIER
    if last["close"] > resistance and volume_ok:
        return "BUY"
    if last["close"] < support and volume_ok:
        return "SELL"
    return None

def detect_rsi_divergence(df, rsi_series, direction):
    """تشخیص واگرایی RSI"""
    if len(df) < RSI_DIVERGENCE_LOOKBACK + 5:
        return False
    # پیدا کردن دو کف/سقف اخیر در قیمت
    recent = df.iloc[-RSI_DIVERGENCE_LOOKBACK:]
    recent_rsi = rsi_series.iloc[-RSI_DIVERGENCE_LOOKBACK:]
    if direction == "BUY":
        # واگرایی صعودی: قیمت کف پایین‌تر، RSI کف بالاتر
        min_price_idx = recent["low"].idxmin()
        rsi_at_min = recent_rsi.loc[min_price_idx]
        # کف قبلی
        prior = recent[recent.index < min_price_idx]
        if len(prior) < 5:
            return False
        prior_min_idx = prior["low"].idxmin()
        rsi_at_prior_min = recent_rsi.loc[prior_min_idx]
        return recent.loc[min_price_idx, "low"] < prior.loc[prior_min_idx, "low"] and rsi_at_min > rsi_at_prior_min
    else:
        # واگرایی نزولی: قیمت سقف بالاتر، RSI سقف پایین‌تر
        max_price_idx = recent["high"].idxmax()
        rsi_at_max = recent_rsi.loc[max_price_idx]
        prior = recent[recent.index < max_price_idx]
        if len(prior) < 5:
            return False
        prior_max_idx = prior["high"].idxmax()
        rsi_at_prior_max = recent_rsi.loc[prior_max_idx]
        return recent.loc[max_price_idx, "high"] > prior.loc[prior_max_idx, "high"] and rsi_at_max < rsi_at_prior_max

def check_strategy(df, strength_required=None):
    """
    بررسی کامل استراتژی.
    خروجی: (direction, strength) یا (None, None)
    """
    if len(df) < 60:
        return None, None
    rsi_series = calculate_rsi(df)
    vwap_series = calculate_vwap(df)
    last_rsi = float(rsi_series.iloc[-1])
    last_vwap = float(vwap_series.iloc[-1])
    last_close = float(df["close"].iloc[-1])

    # ۱. شکست ساختار
    breakout_dir = detect_structure_break(df)
    if breakout_dir is None:
        return None, None

    # ۲. واگرایی RSI یا اشباع
    if breakout_dir == "BUY":
        rsi_divergence = detect_rsi_divergence(df, rsi_series, "BUY")
        rsi_oversold = last_rsi < 30 or (last_rsi > 30 and rsi_series.iloc[-2] < 30)
        rsi_ok = rsi_divergence or rsi_oversold
        vwap_ok = last_close > last_vwap
    else:
        rsi_divergence = detect_rsi_divergence(df, rsi_series, "SELL")
        rsi_overbought = last_rsi > 70 or (last_rsi < 70 and rsi_series.iloc[-2] > 70)
        rsi_ok = rsi_divergence or rsi_overbought
        vwap_ok = last_close < last_vwap

    if not (rsi_ok and vwap_ok):
        return None, None

    # تعیین قدرت
    strength = "متوسط"
    if rsi_divergence:
        strength = "قوی"
    return breakout_dir, strength

# ==========================================
# ۴. وضعیت‌ها و پیام‌ها
# ==========================================
last_signal_direction = None
last_signal_time = None
analyze_lock = threading.Lock()
signal_lock = threading.Lock()
active_signals = {}

def record_signal_result(sig, result):
    signal_history.append({
        "time": sig.get("open_time", pd.Timestamp.now(tz="Asia/Tehran")),
        "direction": sig["direction"],
        "entry": sig["entry"],
        "sl": sig["sl"],
        "tp1": sig["tp1"],
        "tp2": sig["tp2"],
        "tp3": sig.get("tp3", 0),
        "result": result,
        "source": sig.get("source", "1m")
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
    text = "❌ قیمت به حد ضرر برخورد کرد"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "SL")

def send_tp1_message(sig):
    text = "✅ TP 1 تاچ شد"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP1")

def send_tp2_message(sig):
    text = "✅ TP 2 تاچ شد"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP2")

def send_tp3_message(sig):
    text = "✅ FULL TARGET"
    send_reply_to_signal(sig, text)
    record_signal_result(sig, "TP3")

def send_signal_message(direction, entry, sl, tp1, tp2, tp3, now, tf=TIMEFRAME, strength="متوسط"):
    direction_fa = "خرید (Buy)" if direction == "BUY" else "فروش (Sell)"
    emoji = "🟢" if direction == "BUY" else "🔴"
    strength_emoji = {"ضعیف": "🟡", "متوسط": "🟠", "قوی": "🔵"}.get(strength, "🟠")
    text = (
        f"{emoji} سیگنال {direction_fa}\n\n"
        f"نماد: XAUUSD (طلا)\n"
        f"قدرت سیگنال: {strength_emoji} {strength}\n"
        f"⚪ قیمت ورود: {entry:.2f}\n\n"
        f"🔴 SL: {sl:.2f}\n\n"
        f"🟢 TP1: {tp1:.2f}\n\n"
        f"🟢 TP2: {tp2:.2f}\n\n"
        f"🟢 TP3: {tp3:.2f}\n\n"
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
                sl, tp1, tp2, tp3 = sig["sl"], sig["tp1"], sig["tp2"], sig.get("tp3", 0)
                hit = None
                if direction == "BUY":
                    if price <= sl:
                        hit = "SL"
                    elif tp3 and price >= tp3:
                        hit = "TP3"
                    elif price >= tp2 and not sig.get("tp2_sent", False):
                        hit = "TP2"
                    elif price >= tp1 and not sig.get("tp1_sent", False):
                        hit = "TP1"
                else:
                    if price >= sl:
                        hit = "SL"
                    elif tp3 and price <= tp3:
                        hit = "TP3"
                    elif price <= tp2 and not sig.get("tp2_sent", False):
                        hit = "TP2"
                    elif price <= tp1 and not sig.get("tp1_sent", False):
                        hit = "TP1"
                if hit == "SL":
                    if sig.get("tp1_sent", False) or sig.get("tp2_sent", False):
                        if sig.get("tp2_sent", False):
                            record_signal_result(sig, "TP2")
                        else:
                            record_signal_result(sig, "TP1")
                    else:
                        send_sl_message(sig)
                    with signal_lock:
                        active_signals.pop(key, None)
                elif hit == "TP3":
                    send_tp3_message(sig)
                    with signal_lock:
                        active_signals.pop(key, None)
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
# ۶. تحلیل اصلی (تایم‌فریم ۱ دقیقه)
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
        if df is None or len(df) < 60:
            return
        with signal_lock:
            if "main" in active_signals:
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
        entry = round(float(df["close"].iloc[-1]), 2)
        if direction == "BUY":
            sl = round(entry - SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry + TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry + TP2_PIPS * PIP_VALUE, 2)
            tp3 = round(entry + TP3_PIPS * PIP_VALUE, 2)
        else:
            sl = round(entry + SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry - TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry - TP2_PIPS * PIP_VALUE, 2)
            tp3 = round(entry - TP3_PIPS * PIP_VALUE, 2)
        user_msg_id, channel_msg_id = send_signal_message(direction, entry, sl, tp1, tp2, tp3, now, tf=TIMEFRAME, strength=strength)
        with signal_lock:
            active_signals["main"] = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "tp1_sent": False,
                "tp2_sent": False,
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
# ۷. سیگنال ۱ دقیقه‌ای (دستی)
# ==========================================
def analyze_1m_and_send():
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        df = get_xauusd_ohlc(interval="1m", limit=200)
        if df is None or len(df) < 60:
            bot.send_message(MY_CHAT_ID, "داده کافی وجود ندارد.")
            return
        direction, strength = check_strategy(df)
        if direction is None:
            bot.send_message(MY_CHAT_ID, "🔍 در حال حاضر سیگنالی وجود ندارد.")
            return
        entry = round(float(df["close"].iloc[-1]), 2)
        if direction == "BUY":
            sl = round(entry - SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry + TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry + TP2_PIPS * PIP_VALUE, 2)
            tp3 = round(entry + TP3_PIPS * PIP_VALUE, 2)
        else:
            sl = round(entry + SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry - TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry - TP2_PIPS * PIP_VALUE, 2)
            tp3 = round(entry - TP3_PIPS * PIP_VALUE, 2)
        user_msg_id, channel_msg_id = send_signal_message(direction, entry, sl, tp1, tp2, tp3, now, tf="1m", strength=strength)
        with signal_lock:
            active_signals["manual"] = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "tp1_sent": False,
                "tp2_sent": False,
                "open_time": now,
                "source": "1m",
                "user_msg_id": user_msg_id,
                "channel_msg_id": channel_msg_id
            }
    except Exception as e:
        print(f"خطا در سیگنال ۱ دقیقه: {e}")

# ==========================================
# ۸. سیگنال تضمینی
# ==========================================
def analyze_guaranteed_and_send(message):
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        df = get_xauusd_ohlc(interval="1m", limit=200)
        if df is None or len(df) < 60:
            bot.reply_to(message, "داده کافی وجود ندارد.")
            return
        direction, strength = check_strategy(df)
        if direction is None or strength != "قوی":
            bot.reply_to(
                message,
                "😉 رفیق جان\n"
                "تأییدیه‌های لازم برای ارسال سیگنال وجود نداره\n"
                "هر موقع شرایط اوکی بود، برات می‌فرستم"
            )
            return
        entry = round(float(df["close"].iloc[-1]), 2)
        if direction == "BUY":
            sl = round(entry - GUARANTEED_SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry + GUARANTEED_TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry + GUARANTEED_TP2_PIPS * PIP_VALUE, 2)
        else:
            sl = round(entry + GUARANTEED_SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry - GUARANTEED_TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry - GUARANTEED_TP2_PIPS * PIP_VALUE, 2)
        direction_fa = "خرید (Buy)" if direction == "BUY" else "فروش (Sell)"
        emoji = "🟢" if direction == "BUY" else "🔴"
        text = (
            f"{emoji} سیگنال تضمینی {direction_fa}\n\n"
            f"نماد: XAUUSD (طلا)\n"
            f"قدرت سیگنال: 🔵 قوی\n"
            f"⚪ قیمت ورود: {entry:.2f}\n\n"
            f"🔴 SL: {sl:.2f}\n\n"
            f"🟢 TP1: {tp1:.2f}\n\n"
            f"🟢 TP2: {tp2:.2f}\n\n"
            f"زمان: {now.strftime('%Y-%m-%d %H:%M')} (ایران)"
        )
        user_msg_id, channel_msg_id = send_signal_and_get_id(text)
        with signal_lock:
            active_signals["guaranteed"] = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": 0,
                "tp1_sent": False,
                "tp2_sent": False,
                "open_time": now,
                "source": "guaranteed",
                "user_msg_id": user_msg_id,
                "channel_msg_id": channel_msg_id
            }
    except Exception as e:
        print(f"خطا در سیگنال تضمینی: {e}")
        try:
            bot.reply_to(message, f"خطا در سیگنال تضمینی: {e}")
        except Exception:
            pass

# ==========================================
# ۹. تحلیل بازار
# ==========================================
def send_market_analysis(message):
    try:
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 60:
            bot.reply_to(message, "داده کافی وجود ندارد.")
            return
        rsi_series = calculate_rsi(df)
        vwap_series = calculate_vwap(df)
        last_rsi = float(rsi_series.iloc[-1])
        last_vwap = float(vwap_series.iloc[-1])
        last_close = float(df["close"].iloc[-1])
        recent = df.iloc[-50:]
        support = float(recent["low"].min())
        resistance = float(recent["high"].max())
        avg_volume = df["volume"].iloc[-20:].mean()
        last_volume = float(df["volume"].iloc[-1])
        volume_ratio = last_volume / avg_volume if avg_volume > 0 else 0
        if last_close > resistance:
            trend = "شکست سقف (صعودی)"
        elif last_close < support:
            trend = "شکست کف (نزولی)"
        elif last_close > last_vwap:
            trend = "بالای VWAP (تمایل صعودی)"
        else:
            trend = "زیر VWAP (تمایل نزولی)"
        text = (
            f"📊 تحلیل جامع بازار طلا\n\n"
            f"💰 قیمت فعلی: {last_close:.2f}\n"
            f"📈 وضعیت: {trend}\n"
            f"💪 RSI: {last_rsi:.1f}\n"
            f"⚖️ VWAP: {last_vwap:.2f}\n"
            f"📊 حجم فعلی: {volume_ratio:.2f}x میانگین\n"
            f"🛡 حمایت: {support:.2f}\n"
            f"⚔️ مقاومت: {resistance:.2f}\n\n"
            f"🕐 زمان: {pd.Timestamp.now(tz='Asia/Tehran').strftime('%Y-%m-%d %H:%M')}"
        )
        bot.reply_to(message, text)
    except Exception as e:
        bot.reply_to(message, f"خطا در تحلیل بازار: {e}")

# ==========================================
# ۱۰. گزارشات سیگنال (فرمت جدید)
# ==========================================
def build_signal_report(period):
    now = pd.Timestamp.now(tz="Asia/Tehran")
    if period == "daily":
        if now.hour < 21:
            return "⏳ هنوز زمان گزارش روزانه نرسیده (بعد از ساعت ۹ شب امتحان کن)."
        start = now.replace(hour=9, minute=0, second=0, microsecond=0)
        end = now.replace(hour=21, minute=0, second=0, microsecond=0)
        label = "روزانه"
        filtered = [s for s in signal_history if start <= s["time"] < end]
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
        filtered = [s for s in signal_history if start <= s["time"] < end]
    else:
        return "بازه نامعتبر."

    if not filtered:
        return f"📊 گزارش {label}: هیچ سیگنالی در این بازه ثبت نشده است."

    total = len(filtered)
    sl_count = sum(1 for s in filtered if s["result"] == "SL")
    tp1_count = sum(1 for s in filtered if s["result"] == "TP1")
    tp2_count = sum(1 for s in filtered if s["result"] == "TP2")
    tp3_count = sum(1 for s in filtered if s["result"] == "TP3")
    wins = tp1_count + tp2_count + tp3_count
    losses = sl_count
    win_rate = (wins / total * 100) if total > 0 else 0

    text = (
        f"تعداد سیگنال : {total}\n"
        f"سود : {wins}\n"
        f"ضرر : {losses}\n\n"
        f"Tp 1 : {tp1_count}\n\n"
        f"Tp 2 : {tp2_count}\n\n"
        f"Tp 3 : {tp3_count}\n\n"
        f"Sl : {sl_count}\n\n"
        f"وین ریت : {win_rate:.2f}"
    )
    return text

# ==========================================
# ۱۱. منوی اصلی
# ==========================================
def main_reply_keyboard():
    keyboard = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    btn1 = telebot.types.KeyboardButton("📊 تحلیل بازار")
    btn2 = telebot.types.KeyboardButton("📈 گزارشات سیگنال‌ها")
    btn3 = telebot.types.KeyboardButton("⚡ سیگنال ۱ دقیقه")
    btn4 = telebot.types.KeyboardButton("🎯 سیگنال تضمینی")
    keyboard.add(btn1, btn2, btn3, btn4)
    return keyboard

@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    welcome_text = (
        "خیلی خوش اومدی رفیق\n"
        "اینجا قراره ترس‌هاتو کنار بزاری\n"
        "😎 و جزو آدم‌های قدرتمند توی این دنیا بشی 😎"
    )
    bot.reply_to(message, welcome_text, reply_markup=main_reply_keyboard())

@bot.message_handler(func=lambda msg: msg.text == "📊 تحلیل بازار")
def handle_analysis(message):
    send_market_analysis(message)

@bot.message_handler(func=lambda msg: msg.text == "📈 گزارشات سیگنال‌ها")
def handle_reports_menu(message):
    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn_daily = telebot.types.InlineKeyboardButton("📅 گزارش روزانه", callback_data="rep_daily")
    btn_weekly = telebot.types.InlineKeyboardButton("🗓 گزارش هفتگی", callback_data="rep_weekly")
    keyboard.add(btn_daily, btn_weekly)
    bot.reply_to(message, "نوع گزارش را انتخاب کن:", reply_markup=keyboard)

@bot.message_handler(func=lambda msg: msg.text == "⚡ سیگنال ۱ دقیقه")
def handle_signal_1m(message):
    analyze_1m_and_send()

@bot.message_handler(func=lambda msg: msg.text == "🎯 سیگنال تضمینی")
def handle_guaranteed(message):
    analyze_guaranteed_and_send(message)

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
# ۱۲. زمان‌بند و وب‌سرور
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
# ۱۳. اجرا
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
    print("Gold Bot is running (Structure Break + RSI Divergence + VWAP + Volume)... 🚀")
    run_server()