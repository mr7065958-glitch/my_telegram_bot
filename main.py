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

TIMEFRAME = "5m"
CHECK_INTERVAL_MINUTES = 5

SIGNAL_COOLDOWN_SECONDS = 1800
OPPOSITE_COOLDOWN_SECONDS = 3600

SIGNAL_START_HOUR = 9
SIGNAL_END_HOUR = 21

ORB_SESSIONS = [
    {"name": "London", "start_hour": 10, "start_minute": 30, "end_hour": 11, "end_minute": 0},
    {"name": "New York", "start_hour": 17, "start_minute": 0, "end_hour": 17, "end_minute": 30},
]

SYMBOLS = {
    "GOLD": {
        "name_fa": "طلا",
        "emoji": "🥇",
        "source": "biquote",
        "api_symbol": "XAUUSD",
        "sl_dollars": None,
        "tp_pips": [20, 40, 60, 80],
        "pip_value": 0.1,
        "max_sl_pips": 30,
        "max_signals_per_day": 3,
    },
    "BTCUSDT": {
        "name_fa": "بیت کوین",
        "emoji": "🪙",
        "source": "bybit",
        "api_symbol": "BTCUSDT",
        "sl_dollars": 150,
        "tp_dollars": [150, 300, 450, 600],
        "max_signals_per_day": 2,
    },
}

TRADING_DAYS = [0, 1, 2, 3, 4]

ATR_PERIOD = 14
ATR_RANGE_MULTIPLIER = 1.5

MONITOR_INTERVAL_SECONDS = 5
MIN_SIGNAL_LIFETIME_SECONDS = 10

signal_history = []
daily_signal_count = {}
current_day = None

DAY_NAMES_FA = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]

# ==========================================
# ۲. دریافت داده و اندیکاتورها
# ==========================================
def get_gold_ohlc(interval=TIMEFRAME, limit=200):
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

def get_btc_ohlc(interval=TIMEFRAME, limit=200):
    url = "https://api.bybit.com/v5/market/kline"
    params = {"category": "linear", "symbol": "BTCUSDT", "interval": interval.replace("m", ""), "limit": limit}
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    if data.get("retCode") != 0:
        raise ValueError(f"Bybit error: {data}")
    rows = data["result"]["list"][::-1]
    df = pd.DataFrame(rows, columns=["openTime", "open", "high", "low", "close", "volume", "turnover"])
    df["openTime"] = pd.to_datetime(df["openTime"].astype(float), unit="ms", utc=True)
    df["openTime"] = df["openTime"].dt.tz_convert("Asia/Tehran")
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    df = df.set_index("openTime").sort_index()
    if len(df) > 1:
        df = df.iloc[:-1]
    return df

def get_live_price(symbol_key):
    try:
        if symbol_key == "GOLD":
            url = "https://biquote.io/api/XAUUSD"
            r = requests.get(url, timeout=5)
            if r.status_code == 200:
                data = r.json()
                price = data.get("mid") or data.get("price") or data.get("bid") or data.get("ask")
                if price is not None:
                    return float(price)
        elif symbol_key == "BTCUSDT":
            url = "https://api.bybit.com/v5/market/tickers"
            params = {"category": "linear", "symbol": "BTCUSDT"}
            r = requests.get(url, params=params, timeout=5)
            if r.status_code == 200:
                data = r.json()
                if data.get("retCode") == 0:
                    return float(data["result"]["list"][0]["lastPrice"])
    except Exception as e:
        print(f"خطا در دریافت قیمت لحظه‌ای ({symbol_key}): {e}")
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

def is_valid_breakout_albrooks(df, orb_high, orb_low, direction):
    if len(df) < 3:
        return False
    last = df.iloc[-1]
    prev = df.iloc[-2]
    body = abs(last["close"] - last["open"])
    range_hl = last["high"] - last["low"]
    if range_hl == 0 or body < range_hl * 0.5:
        return False
    if direction == "BUY" and last["close"] <= orb_high:
        return False
    if direction == "SELL" and last["close"] >= orb_low:
        return False
    if direction == "BUY" and prev["close"] <= orb_high:
        return False
    if direction == "SELL" and prev["close"] >= orb_low:
        return False
    if "volume" in df.columns:
        avg_vol = df["volume"].iloc[-20:].mean()
        if avg_vol > 0 and last["volume"] < avg_vol:
            return False
    return True

def check_strategy(df, now, symbol_key):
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
        return None, None, None, None
    last = df.iloc[-1]
    if last["close"] > orb_high:
        direction = "BUY"
    elif last["close"] < orb_low:
        direction = "SELL"
    else:
        return None, None, None, None
    if not is_valid_breakout_albrooks(df, orb_high, orb_low, direction):
        return None, None, None, None
    ob = detect_order_block(df, direction)
    fvg = detect_fvg(df, direction)
    sweep = detect_liquidity_sweep(df, direction)
    if not (ob or fvg):
        return None, None, None, None
    if not sweep:
        return None, None, None, None
    entry = round_price(float(last["close"]))
    cfg = SYMBOLS[symbol_key]
    if cfg["source"] == "biquote":
        if ob:
            if direction == "BUY":
                sl = round_price(ob["low"] - 2 * cfg["pip_value"])
            else:
                sl = round_price(ob["high"] + 2 * cfg["pip_value"])
        else:
            if direction == "BUY":
                sl = round_price(fvg["low"] - 2 * cfg["pip_value"])
            else:
                sl = round_price(fvg["high"] + 2 * cfg["pip_value"])
        sl_distance_pips = abs(entry - sl) / cfg["pip_value"]
        if sl_distance_pips > cfg["max_sl_pips"]:
            if direction == "BUY":
                sl = round_price(entry - cfg["max_sl_pips"] * cfg["pip_value"])
            else:
                sl = round_price(entry + cfg["max_sl_pips"] * cfg["pip_value"])
    else:
        if direction == "BUY":
            sl = round_price(entry - cfg["sl_dollars"])
        else:
            sl = round_price(entry + cfg["sl_dollars"])
    return direction, entry, sl, session["name"]

# ==========================================
# ۴. وضعیت‌ها و پیام‌ها
# ==========================================
last_signal_direction = {}
last_signal_time = {}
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
        "symbol": sig["symbol"],
        "direction": sig["direction"],
        "entry": sig["entry"],
        "sl": sig["sl"],
        "tp1": sig["tp1"],
        "tp2": sig["tp2"],
        "tp3": sig["tp3"],
        "tp4": sig.get("tp4", 0),
        "result": result,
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
    send_reply_to_signal(sig, "❌ SL")
    record_signal_result(sig, "SL", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp1_message(sig):
    send_reply_to_signal(sig, "✅ TP 1")
    record_signal_result(sig, "TP1", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp2_message(sig):
    send_reply_to_signal(sig, "✅ TP 2")
    record_signal_result(sig, "TP2", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp3_message(sig):
    send_reply_to_signal(sig, "✅ TP 3")
    record_signal_result(sig, "TP3", pd.Timestamp.now(tz="Asia/Tehran"))

def send_tp4_message(sig):
    send_reply_to_signal(sig, "✅ FULL TARGET")
    record_signal_result(sig, "TP4", pd.Timestamp.now(tz="Asia/Tehran"))

def send_signal_message(symbol_key, direction, entry, sl, tp1, tp2, tp3, tp4, now, session_name):
    cfg = SYMBOLS[symbol_key]
    if direction == "BUY":
        title = "🟢🟢🟢 سیگنال خرید (Buy) 🟢🟢🟢"
    else:
        title = "🔴🔴🔴 سیگنال فروش (Sell) 🔴🔴🔴"
    text = (
        f"{title}\n\n"
        f"نماد: {cfg['name_fa']} ({symbol_key})\n\n"
        f"⚪ قیمت ورود: **{entry:.2f}**\n\n"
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
            for key, sig in signals_copy.items():
                symbol_key = sig["symbol"]
                price = get_live_price(symbol_key)
                if price is None:
                    continue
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
    global current_day, daily_signal_count
    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        if now.weekday() not in TRADING_DAYS:
            print("آخر هفته - سیگنال صادر نمی‌شود.")
            return
        if not (SIGNAL_START_HOUR <= now.hour < SIGNAL_END_HOUR):
            print(f"خارج از بازه سیگنال ({now.strftime('%H:%M')})")
            return
        today = now.strftime("%Y-%m-%d")
        if current_day != today:
            current_day = today
            daily_signal_count = {}
        for symbol_key, cfg in SYMBOLS.items():
            count_key = f"{today}_{symbol_key}"
            count = daily_signal_count.get(count_key, 0)
            if count >= cfg["max_signals_per_day"]:
                continue
            with signal_lock:
                active_for_symbol = [s for s in active_signals.values() if s["symbol"] == symbol_key]
                if len(active_for_symbol) >= 1:
                    continue
            try:
                if symbol_key == "GOLD":
                    df = get_gold_ohlc()
                else:
                    df = get_btc_ohlc()
            except Exception as e:
                print(f"خطا دریافت داده {symbol_key}: {e}")
                continue
            if df is None or len(df) < 50:
                continue
            direction, entry, sl, session_name = check_strategy(df, now, symbol_key)
            if direction is None:
                continue
            if symbol_key in last_signal_time:
                elapsed = (now - last_signal_time[symbol_key]).total_seconds()
                if elapsed < SIGNAL_COOLDOWN_SECONDS:
                    continue
                if direction != last_signal_direction.get(symbol_key) and elapsed < OPPOSITE_COOLDOWN_SECONDS:
                    continue
            if symbol_key == "GOLD":
                pv = cfg["pip_value"]
                tp1 = round_price(entry + cfg["tp_pips"][0] * pv) if direction == "BUY" else round_price(entry - cfg["tp_pips"][0] * pv)
                tp2 = round_price(entry + cfg["tp_pips"][1] * pv) if direction == "BUY" else round_price(entry - cfg["tp_pips"][1] * pv)
                tp3 = round_price(entry + cfg["tp_pips"][2] * pv) if direction == "BUY" else round_price(entry - cfg["tp_pips"][2] * pv)
                tp4 = round_price(entry + cfg["tp_pips"][3] * pv) if direction == "BUY" else round_price(entry - cfg["tp_pips"][3] * pv)
            else:
                tp1 = round_price(entry + cfg["tp_dollars"][0]) if direction == "BUY" else round_price(entry - cfg["tp_dollars"][0])
                tp2 = round_price(entry + cfg["tp_dollars"][1]) if direction == "BUY" else round_price(entry - cfg["tp_dollars"][1])
                tp3 = round_price(entry + cfg["tp_dollars"][2]) if direction == "BUY" else round_price(entry - cfg["tp_dollars"][2])
                tp4 = round_price(entry + cfg["tp_dollars"][3]) if direction == "BUY" else round_price(entry - cfg["tp_dollars"][3])
            user_msg_id, channel_msg_id = send_signal_message(symbol_key, direction, entry, sl, tp1, tp2, tp3, tp4, now, session_name)
            with signal_lock:
                sig_key = f"{symbol_key}_{now.strftime('%Y%m%d%H%M%S')}"
                active_signals[sig_key] = {
                    "symbol": symbol_key,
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
                    "user_msg_id": user_msg_id,
                    "channel_msg_id": channel_msg_id
                }
            daily_signal_count[count_key] = count + 1
            last_signal_direction[symbol_key] = direction
            last_signal_time[symbol_key] = now
    except Exception as e:
        print(f"خطا در تحلیل: {e}")
    finally:
        analyze_lock.release()

# ==========================================
# ۷. گزارشات سیگنال
# ==========================================
def build_symbol_stats(filtered, symbol_key):
    sym_signals = [s for s in filtered if s["symbol"] == symbol_key]
    grouped = {}
    for s in sym_signals:
        key = (s["direction"], s["entry"], s["time"])
        if key not in grouped:
            grouped[key] = []
        grouped[key].append(s["result"])
    total = len(grouped)
    wins = 0
    losses = 0
    tp_counts = {"TP1": 0, "TP2": 0, "TP3": 0, "TP4": 0, "SL": 0}
    for key, results in grouped.items():
        has_tp = any(r in ("TP1", "TP2", "TP3", "TP4") for r in results)
        if has_tp:
            wins += 1
        elif "SL" in results:
            losses += 1
        for r in results:
            if r in tp_counts:
                tp_counts[r] += 1
    win_rate = (wins / total * 100) if total > 0 else 0
    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "tp1": tp_counts["TP1"],
        "tp2": tp_counts["TP2"],
        "tp3": tp_counts["TP3"],
        "tp4": tp_counts["TP4"],
        "sl": tp_counts["SL"],
        "win_rate": win_rate
    }

def build_signal_report(symbol_key, period):
    now = pd.Timestamp.now(tz="Asia/Tehran")
    cfg = SYMBOLS[symbol_key]
    if period == "daily":
        if now.hour >= SIGNAL_START_HOUR:
            start = now.replace(hour=SIGNAL_START_HOUR, minute=0, second=0, microsecond=0)
        else:
            start = (now - timedelta(days=1)).replace(hour=SIGNAL_START_HOUR, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        report_date = start.strftime("%Y-%m-%d")
        day_fa = DAY_NAMES_FA[start.weekday()]
        header = f"📊 گزارش روزانه\n\n📅 تاریخ: {report_date} ({day_fa})"
        filtered = [s for s in signal_history if start <= s["time"] < end and s["symbol"] == symbol_key and not s.get("ignored", False)]
    elif period == "weekly":
        days_since_monday = now.weekday()
        monday = (now - timedelta(days=days_since_monday)).replace(hour=SIGNAL_START_HOUR, minute=0, second=0, microsecond=0)
        if now < monday:
            monday = monday - timedelta(days=7)
        sunday = monday + timedelta(days=6)
        end = sunday.replace(hour=21, minute=0, second=0, microsecond=0)
        start = monday
        date_from = start.strftime("%Y-%m-%d")
        date_to = sunday.strftime("%Y-%m-%d")
        header = f"📊 گزارش هفتگی\n\n📅 از دوشنبه {date_from} تا یکشنبه {date_to}\n📆 از دوشنبه تا یکشنبه"
        filtered = [s for s in signal_history if start <= s["time"] < end and s["symbol"] == symbol_key and not s.get("ignored", False)]
    else:
        return "بازه نامعتبر."

    stats = build_symbol_stats(filtered, symbol_key)
    text = (
        f"{header}\n\n"
        f"──────────────\n\n"
        f"{cfg['emoji']} {cfg['name_fa']}:\n"
        f"تعداد سیگنال : {stats['total']}\n"
        f"سود : {stats['wins']}\n"
        f"ضرر : {stats['losses']}\n\n"
        f"Tp 1 : {stats['tp1']}\n"
        f"Tp 2 : {stats['tp2']}\n"
        f"Tp 3 : {stats['tp3']}\n"
        f"Tp 4 : {stats['tp4']}\n"
        f"Sl : {stats['sl']}\n\n"
        f"وین ریت : {stats['win_rate']:.2f}"
    )
    return text

# ==========================================
# ۸. منوی اصلی (سه دکمه: طلا، BTC)
# ==========================================
def main_reply_keyboard():
    keyboard = telebot.types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    btn1 = telebot.types.KeyboardButton("📈 گزارشات طلا")
    btn2 = telebot.types.KeyboardButton("📈 گزارشات BTC")
    keyboard.add(btn1, btn2)
    return keyboard

@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    welcome_text = "💸 بریم بگاییم 💸"
    bot.reply_to(message, welcome_text, reply_markup=main_reply_keyboard())

@bot.message_handler(func=lambda msg: msg.text == "📈 گزارشات طلا")
def handle_gold_reports_menu(message):
    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn_daily = telebot.types.InlineKeyboardButton("📅 گزارش روزانه", callback_data="rep_gold_daily")
    btn_weekly = telebot.types.InlineKeyboardButton("🗓 گزارش هفتگی", callback_data="rep_gold_weekly")
    keyboard.add(btn_daily, btn_weekly)
    bot.reply_to(message, "نوع گزارش طلا را انتخاب کن:", reply_markup=keyboard)

@bot.message_handler(func=lambda msg: msg.text == "📈 گزارشات BTC")
def handle_btc_reports_menu(message):
    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn_daily = telebot.types.InlineKeyboardButton("📅 گزارش روزانه", callback_data="rep_btc_daily")
    btn_weekly = telebot.types.InlineKeyboardButton("🗓 گزارش هفتگی", callback_data="rep_btc_weekly")
    keyboard.add(btn_daily, btn_weekly)
    bot.reply_to(message, "نوع گزارش بیت‌کوین را انتخاب کن:", reply_markup=keyboard)

@bot.callback_query_handler(func=lambda call: call.data.startswith("rep_"))
def handle_report_callback(call):
    try:
        if call.data == "rep_gold_daily":
            text = build_signal_report("GOLD", "daily")
        elif call.data == "rep_gold_weekly":
            text = build_signal_report("GOLD", "weekly")
        elif call.data == "rep_btc_daily":
            text = build_signal_report("BTCUSDT", "daily")
        elif call.data == "rep_btc_weekly":
            text = build_signal_report("BTCUSDT", "weekly")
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
    print("Gold + BTC Bot is running (SMC + ORB + Al Brooks)... 🚀")
    run_server()