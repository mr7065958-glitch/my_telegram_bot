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
import psycopg2
from psycopg2.extras import RealDictCursor

# ==========================================
# ۱. تنظیمات
# ==========================================
TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TOKEN)

MY_CHAT_ID = os.getenv("MY_CHAT_ID", "7232581146")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1005638078036")
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://my-telegram-bot-gso9.onrender.com")
DATABASE_URL = os.getenv("DATABASE_URL")

TIMEFRAME = "5m"
CHECK_INTERVAL_MINUTES = 5
SIGNAL_COOLDOWN_SECONDS = 600
OPPOSITE_COOLDOWN_SECONDS = 1800

SIGNAL_5M_START_HOUR = 9
SIGNAL_5M_END_HOUR = 21

MIN_BODY = 1.5
BAND_PROXIMITY = 5.0
MOMENTUM = 0.2

RSI_PERIOD = 14
RSI_BUY_MAX = 70
RSI_SELL_MIN = 30

OBV_LOOKBACK = 10
MIN_ATR = 0.8

PIP_VALUE = 0.1
SL_PIPS = 30
TP1_PIPS = 30
TP2_PIPS = 60
TP3_PIPS = 90

GUARANTEED_SL_PIPS = 50
GUARANTEED_TP1_PIPS = 50
GUARANTEED_TP2_PIPS = 100

MONITOR_INTERVAL_SECONDS = 5

# ==========================================
# ۲. اتصال به دیتابیس Supabase
# ==========================================
def get_db_connection():
    return psycopg2.connect(DATABASE_URL, sslmode="require")

def init_db():
    """ساخت جدول تاریخچه سیگنال‌ها در صورت وجود نداشتن"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS signal_history (
                id SERIAL PRIMARY KEY,
                time TIMESTAMPTZ,
                direction TEXT,
                entry REAL,
                sl REAL,
                tp1 REAL,
                tp2 REAL,
                tp3 REAL,
                result TEXT,
                source TEXT
            );
        """)
        conn.commit()
        cur.close()
        conn.close()
        print("جدول signal_history آماده است.")
    except Exception as e:
        print(f"خطا در ساخت جدول: {e}")

def save_signal_result_to_db(sig, result):
    """ذخیره نتیجه سیگنال در دیتابیس"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO signal_history (time, direction, entry, sl, tp1, tp2, tp3, result, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
        """, (
            sig.get("open_time", pd.Timestamp.now(tz="Asia/Tehran")),
            sig["direction"],
            sig["entry"],
            sig["sl"],
            sig["tp1"],
            sig["tp2"],
            sig.get("tp3", 0),
            result,
            sig.get("source", "5m")
        ))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"خطا در ذخیره سیگنال در دیتابیس: {e}")

def fetch_signal_history_from_db(start_time):
    """دریافت سیگنال‌های ۵ دقیقه‌ای از دیتابیس از زمان مشخص"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT * FROM signal_history
            WHERE time >= %s AND source = '5m'
            ORDER BY time ASC;
        """, (start_time,))
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return rows
    except Exception as e:
        print(f"خطا در خواندن تاریخچه از دیتابیس: {e}")
        return []

# ==========================================
# ۳. دریافت داده و اندیکاتورها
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

def calculate_heikin_ashi(df):
    ha_close = (df["open"] + df["high"] + df["low"] + df["close"]) / 4
    ha_open = np.zeros(len(df))
    ha_open[0] = (df["open"].iloc[0] + df["close"].iloc[0]) / 2
    for i in range(1, len(df)):
        ha_open[i] = (ha_open[i-1] + ha_close.iloc[i-1]) / 2
    ha_open = pd.Series(ha_open, index=df.index)
    ha_high = pd.concat([df["high"], ha_open, ha_close], axis=1).max(axis=1)
    ha_low = pd.concat([df["low"], ha_open, ha_close], axis=1).min(axis=1)
    return pd.DataFrame({
        "HA_Open": ha_open, "HA_High": ha_high,
        "HA_Low": ha_low, "HA_Close": ha_close
    })

def calculate_bollinger(df, period=20, std=2.0):
    sma = df["close"].rolling(window=period).mean()
    rolling_std = df["close"].rolling(window=period).std()
    upper = sma + (rolling_std * std)
    lower = sma - (rolling_std * std)
    return pd.DataFrame({"BB_Upper": upper, "BB_Lower": lower, "BB_Mid": sma})

def calculate_rsi(df, period=RSI_PERIOD):
    delta = df["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))

def calculate_obv(df):
    obv = [0]
    for i in range(1, len(df)):
        if df["close"].iloc[i] > df["close"].iloc[i-1]:
            obv.append(obv[-1] + df["volume"].iloc[i])
        elif df["close"].iloc[i] < df["close"].iloc[i-1]:
            obv.append(obv[-1] - df["volume"].iloc[i])
        else:
            obv.append(obv[-1])
    return pd.Series(obv, index=df.index)

def calculate_atr(df, period=14):
    high_low = df["high"] - df["low"]
    high_close = np.abs(df["high"] - df["close"].shift())
    low_close = np.abs(df["low"] - df["close"].shift())
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.rolling(window=period).mean()

# ==========================================
# ۴. وضعیت‌ها و پیام‌ها
# ==========================================
last_signal_direction = None
last_signal_time = None
analyze_lock = threading.Lock()
signal_lock = threading.Lock()
active_signals = {}

SL_MESSAGES = [
    "ضرر بخشی از بازاره، مهم مدیریت سرمایه‌ست. نفس عمیق بکش، دفعه بعد بهتره 💪",
    "این معامله نشد، ولی سیستم و انضباطت عالیه. بازار همیشه فرصت جدید میده 🌱",
    "یه استاپ خوردن دلیل شکست نیست، نشانه‌ی حرفه‌ای بودنته که ریسک رو محدود کردی. ادامه بده 🚀",
    "امروز شاید نه، ولی فردا روز جدیدیه. مهم اینه که حسابت امن مونده و تجربه‌ات بیشتر شده 📈",
    "خونسرد باش رفیق، تریدرهای موفق هم ضرر میکنن. مهم اینه که هر بار قوی‌تر برگردی 💎",
    "استاپ خوردی؟ اشکال نداره. تو ریسکت رو کنترل کردی و این خودش یه برد بزرگه. به مسیرت ادامه بده 🌟",
    "بازار همیشه حق با ما نیست، ولی ما همیشه می‌تونیم یاد بگیریم. این یه درس کوچیک بود، نه پایان راه 📚",
]

TP3_MESSAGES = [
    "🎉🎊 آفرین رفیق! TP3 هم زده شد! 🚀💰 عجب تریدی بود! به خودت افتخار کن، مدیریت و صبرت جواب داد. حالا سودت رو جشن بگیر 🥳🔥",
    "💎🏆 تبریک! TP3 فتح شد! 🎯🚀 این یعنی استراتژی و مدیریتت عالی کار کرده. یه استراحت کن و از سودت لذت ببر ☕️😎",
    "🥳🎈 بوووم! TP3 هم زده شد! 🎊💰 ربات و مدیریت تو یه تیم عالی ساختن. به خودت افتخار کن و آماده باش برای ترید بعدی 🚀✨",
    "🔥🚀 آفرین! TP3 رو هم زدی! 🎯💵 این سود نتیجه‌ی صبر و دیسیپلینه. حالا یه قدم برقص و انرژی بگیر 🕺💃",
]

def send_to_user_and_channel(text):
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا ارسال به کاربر: {e}")
    if CHANNEL_ID:
        try:
            bot.send_message(CHANNEL_ID, text)
        except Exception as e:
            print(f"خطا ارسال به کانال: {e}")

def send_sl_message(sig):
    text = f"❌ حد ضرر فعال شد\n\n" + random.choice(SL_MESSAGES)
    send_to_user_and_channel(text)
    save_signal_result_to_db(sig, "SL")

def send_tp1_message(sig):
    text = (
        f"🎯 رفیق قیمت به TP1 برخورد کرده!\n\n"
        "پله اول زده شد؛ بخشی از سودت رو ببند و پوزیشن رو سبک کن. "
        "ادامه مسیر تا TP2 هم جذابه 😉"
    )
    send_to_user_and_channel(text)
    save_signal_result_to_db(sig, "TP1")

def send_tp2_message(sig):
    text = (
        f"🔒 رفیق قیمت به TP2 رسید!\n\n"
        "عالی بود! حالا حتماً **بخشی از سودت رو ببند** و **حد ضرر باقی‌مونده رو بیار روی نقطه ورود (ریسک‌فری کامل)** تا خیالت راحت بشه."
    )
    send_to_user_and_channel(text)
    save_signal_result_to_db(sig, "TP2")

def send_tp3_message(sig):
    text = f"🏁 حد سود سوم فعال شد!\n\n" + random.choice(TP3_MESSAGES)
    send_to_user_and_channel(text)
    save_signal_result_to_db(sig, "TP3")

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
    send_to_user_and_channel(text)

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
                already_profitable = sig.get("tp1_sent", False) or sig.get("tp2_sent", False)
                hit = None
                if direction == "BUY":
                    if price <= sl and not already_profitable:
                        hit = "SL"
                    elif tp3 and price >= tp3:
                        hit = "TP3"
                    elif price >= tp2 and not sig.get("tp2_sent", False):
                        hit = "TP2"
                    elif price >= tp1 and not sig.get("tp1_sent", False):
                        hit = "TP1"
                else:
                    if price >= sl and not already_profitable:
                        hit = "SL"
                    elif tp3 and price <= tp3:
                        hit = "TP3"
                    elif price <= tp2 and not sig.get("tp2_sent", False):
                        hit = "TP2"
                    elif price <= tp1 and not sig.get("tp1_sent", False):
                        hit = "TP1"
                if hit == "SL":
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
# ۶. تحلیل ۵ دقیقه‌ای
# ==========================================
def analyze_and_send():
    global last_signal_direction, last_signal_time
    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        if not (SIGNAL_5M_START_HOUR <= now.hour < SIGNAL_5M_END_HOUR):
            print(f"خارج از بازه سیگنال ۵ دقیقه ({now.strftime('%H:%M')})")
            return
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 50:
            return
        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        rsi = calculate_rsi(df)
        obv = calculate_obv(df)
        atr = calculate_atr(df)
        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        last_atr = float(atr.iloc[-1]) if not pd.isna(atr.iloc[-1]) else 0
        if pd.isna(last_bb["BB_Lower"]) or pd.isna(last_bb["BB_Upper"]) or np.isnan(last_rsi):
            return
        with signal_lock:
            if "5m" in active_signals:
                return
        if last_atr < MIN_ATR:
            print(f"ATR پایین ({last_atr:.2f}) - سیگنال ۵ دقیقه صادر نمی‌شود.")
            return
        last_ha = ha.iloc[-1]
        prev_ha = ha.iloc[-2]
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])
        obv_change = obv.iloc[-1] - obv.iloc[-OBV_LOOKBACK]
        obv_bullish = obv_change > 0
        obv_bearish = obv_change < 0
        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        prev_ha_bearish = prev_ha["HA_Close"] < prev_ha["HA_Open"]
        prev_ha_bullish = prev_ha["HA_Close"] > prev_ha["HA_Open"]
        near_lower = last_close <= last_bb["BB_Lower"] + BAND_PROXIMITY
        near_upper = last_close >= last_bb["BB_Upper"] - BAND_PROXIMITY
        momentum_up = last_close > prev_close + MOMENTUM
        momentum_down = last_close < prev_close - MOMENTUM
        body = abs(last_ha["HA_Close"] - last_ha["HA_Open"])

        buy_confirmations = 0
        if ha_bullish: buy_confirmations += 1
        if prev_ha_bearish and ha_bullish: buy_confirmations += 1
        if near_lower: buy_confirmations += 1
        if momentum_up: buy_confirmations += 1
        if obv_bullish: buy_confirmations += 1
        if body > MIN_BODY: buy_confirmations += 1
        if last_rsi < RSI_BUY_MAX: buy_confirmations += 1

        sell_confirmations = 0
        if ha_bearish: sell_confirmations += 1
        if prev_ha_bullish and ha_bearish: sell_confirmations += 1
        if near_upper: sell_confirmations += 1
        if momentum_down: sell_confirmations += 1
        if obv_bearish: sell_confirmations += 1
        if body > MIN_BODY: sell_confirmations += 1
        if last_rsi > RSI_SELL_MIN: sell_confirmations += 1

        if buy_confirmations < 3 and sell_confirmations < 3:
            return
        if buy_confirmations >= sell_confirmations:
            direction = "BUY"
            confirmations = buy_confirmations
        else:
            direction = "SELL"
            confirmations = sell_confirmations

        if confirmations >= 5:
            strength = "قوی"
        elif confirmations >= 4:
            strength = "متوسط"
        else:
            strength = "ضعیف"

        if last_signal_time is not None:
            elapsed = (now - last_signal_time).total_seconds()
            if elapsed < SIGNAL_COOLDOWN_SECONDS:
                return
            if direction != last_signal_direction and elapsed < OPPOSITE_COOLDOWN_SECONDS:
                return
        entry = round(last_close, 2)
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
        send_signal_message(direction, entry, sl, tp1, tp2, tp3, now, tf=TIMEFRAME, strength=strength)
        with signal_lock:
            active_signals["5m"] = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "tp1_sent": False,
                "tp2_sent": False,
                "open_time": now,
                "source": "5m"
            }
        last_signal_direction = direction
        last_signal_time = now
    except Exception as e:
        print(f"خطا در تحلیل ۵ دقیقه: {e}")
    finally:
        analyze_lock.release()

# ==========================================
# ۷. سیگنال ۱ دقیقه‌ای
# ==========================================
def analyze_1m_and_send():
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        df = get_xauusd_ohlc(interval="1m", limit=200)
        if df is None or len(df) < 50:
            bot.send_message(MY_CHAT_ID, "داده کافی برای تایم‌فریم ۱ دقیقه وجود ندارد.")
            return
        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        rsi = calculate_rsi(df)
        obv = calculate_obv(df)
        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        last_ha = ha.iloc[-1]
        prev_ha = ha.iloc[-2]
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])
        obv_change = obv.iloc[-1] - obv.iloc[-OBV_LOOKBACK]
        obv_bullish = obv_change > 0
        obv_bearish = obv_change < 0
        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        prev_ha_bearish = prev_ha["HA_Close"] < prev_ha["HA_Open"]
        prev_ha_bullish = prev_ha["HA_Close"] > prev_ha["HA_Open"]
        near_lower = last_close <= last_bb["BB_Lower"] + BAND_PROXIMITY
        near_upper = last_close >= last_bb["BB_Upper"] - BAND_PROXIMITY
        momentum_up = last_close > prev_close + MOMENTUM
        momentum_down = last_close < prev_close - MOMENTUM
        body = abs(last_ha["HA_Close"] - last_ha["HA_Open"])

        buy_confirmations = 0
        sell_confirmations = 0
        if ha_bullish: buy_confirmations += 1
        if ha_bearish: sell_confirmations += 1
        if prev_ha_bearish and ha_bullish: buy_confirmations += 1
        if prev_ha_bullish and ha_bearish: sell_confirmations += 1
        if near_lower: buy_confirmations += 1
        if near_upper: sell_confirmations += 1
        if momentum_up: buy_confirmations += 1
        if momentum_down: sell_confirmations += 1
        if obv_bullish: buy_confirmations += 1
        if obv_bearish: sell_confirmations += 1
        if body > MIN_BODY: buy_confirmations += 1; sell_confirmations += 1
        if last_rsi < RSI_BUY_MAX: buy_confirmations += 1
        if last_rsi > RSI_SELL_MIN: sell_confirmations += 1

        if buy_confirmations >= sell_confirmations:
            direction = "BUY"
            confirmations = buy_confirmations
        else:
            direction = "SELL"
            confirmations = sell_confirmations

        if confirmations >= 5:
            strength = "قوی"
        elif confirmations >= 3:
            strength = "متوسط"
        else:
            strength = "ضعیف"

        entry = round(last_close, 2)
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
        send_signal_message(direction, entry, sl, tp1, tp2, tp3, now, tf="1m", strength=strength)
        with signal_lock:
            active_signals["1m"] = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "tp1_sent": False,
                "tp2_sent": False,
                "open_time": now,
                "source": "1m"
            }
    except Exception as e:
        print(f"خطا در تحلیل ۱ دقیقه: {e}")

# ==========================================
# ۸. سیگنال تضمینی
# ==========================================
def analyze_guaranteed_and_send(message):
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 50:
            bot.reply_to(message, "داده کافی برای تحلیل وجود ندارد.")
            return
        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        rsi = calculate_rsi(df)
        obv = calculate_obv(df)
        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        last_ha = ha.iloc[-1]
        prev_ha = ha.iloc[-2]
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])
        obv_change = obv.iloc[-1] - obv.iloc[-OBV_LOOKBACK]
        obv_bullish = obv_change > 0
        obv_bearish = obv_change < 0
        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        prev_ha_bearish = prev_ha["HA_Close"] < prev_ha["HA_Open"]
        prev_ha_bullish = prev_ha["HA_Close"] > prev_ha["HA_Open"]
        near_lower = last_close <= last_bb["BB_Lower"] + BAND_PROXIMITY
        near_upper = last_close >= last_bb["BB_Upper"] - BAND_PROXIMITY
        momentum_up = last_close > prev_close + MOMENTUM
        momentum_down = last_close < prev_close - MOMENTUM
        body = abs(last_ha["HA_Close"] - last_ha["HA_Open"])

        buy_confirmations = 0
        sell_confirmations = 0
        if ha_bullish: buy_confirmations += 1
        if ha_bearish: sell_confirmations += 1
        if prev_ha_bearish and ha_bullish: buy_confirmations += 1
        if prev_ha_bullish and ha_bearish: sell_confirmations += 1
        if near_lower: buy_confirmations += 1
        if near_upper: sell_confirmations += 1
        if momentum_up: buy_confirmations += 1
        if momentum_down: sell_confirmations += 1
        if obv_bullish: buy_confirmations += 1
        if obv_bearish: sell_confirmations += 1
        if body > MIN_BODY: buy_confirmations += 1; sell_confirmations += 1
        if last_rsi < RSI_BUY_MAX: buy_confirmations += 1
        if last_rsi > RSI_SELL_MIN: sell_confirmations += 1

        if buy_confirmations >= 7:
            direction = "BUY"
        elif sell_confirmations >= 7:
            direction = "SELL"
        else:
            bot.reply_to(
                message,
                "😉 رفیق جان\n"
                "تأییدیه‌های لازم برای ارسال سیگنال وجود نداره\n"
                "هر موقع شرایط اوکی بود، برات می‌فرستم"
            )
            return

        entry = round(last_close, 2)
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
        send_to_user_and_channel(text)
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
                "source": "guaranteed"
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
        if df is None or len(df) < 50:
            bot.reply_to(message, "داده کافی برای تحلیل وجود ندارد.")
            return
        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        rsi = calculate_rsi(df)
        obv = calculate_obv(df)
        atr = calculate_atr(df)
        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        last_ha = ha.iloc[-1]
        last_close = float(df["close"].iloc[-1])
        last_atr = float(atr.iloc[-1])

        sma20 = df["close"].rolling(20).mean()
        slope = sma20.iloc[-1] - sma20.iloc[-5]
        ha_bull = last_ha["HA_Close"] > last_ha["HA_Open"]
        if abs(slope) < last_atr * 0.3:
            trend = "رنج / بدون روند مشخص"
        elif slope > 0 and ha_bull:
            trend = "صعودی"
        elif slope < 0 and not ha_bull:
            trend = "نزولی"
        else:
            trend = "رنج / در حال تصمیم‌گیری"

        score = 0
        if last_rsi > 60: score += 2
        elif last_rsi < 40: score -= 2
        obv_change = obv.iloc[-1] - obv.iloc[-10]
        if obv_change > 0: score += 1
        elif obv_change < 0: score -= 1
        if last_close > sma20.iloc[-1]: score += 1
        else: score -= 1
        if score >= 3:
            prediction = "احتمال بالای حرکت صعودی در ۳ تا ۶ ساعت آینده"
        elif score <= -3:
            prediction = "احتمال بالای حرکت نزولی در ۳ تا ۶ ساعت آینده"
        else:
            prediction = "احتمال حرکت دوطرفه یا رنج در ۳ تا ۶ ساعت آینده"

        recent = df.iloc[-50:]
        support = float(recent["low"].min())
        resistance = float(recent["high"].max())

        if trend.startswith("رنج"):
            break_direction = "احتمال شکست از بالا (با توجه به نزدیکی به مقاومت)" if last_close > (support + resistance) / 2 else "احتمال شکست از پایین (با توجه به نزدیکی به حمایت)"
            reversal = break_direction
        else:
            if trend == "صعودی" and last_rsi > 70:
                reversal = "احتمال برگشت نزولی از مقاومت فعلی"
            elif trend == "نزولی" and last_rsi < 30:
                reversal = "احتمال برگشت صعودی از حمایت فعلی"
            else:
                reversal = "ادامه روند فعلی محتمل‌تر است"

        text = (
            f"📊 تحلیل جامع بازار طلا\n\n"
            f"💰 قیمت فعلی: {last_close:.2f}\n"
            f"📈 روند فعلی: {trend}\n"
            f"🔮 پیش‌بینی ۳-۶ ساعت آینده: {prediction}\n"
            f"🛡 حمایت مهم: {support:.2f}\n"
            f"⚔️ مقاومت مهم: {resistance:.2f}\n"
            f"🔄 احتمال برگشت یا شکست: {reversal}\n\n"
            f"🕐 زمان: {pd.Timestamp.now(tz='Asia/Tehran').strftime('%Y-%m-%d %H:%M')}"
        )
        bot.reply_to(message, text)
    except Exception as e:
        bot.reply_to(message, f"خطا در تحلیل بازار: {e}")

# ==========================================
# ۱۰. گزارشات سیگنال
# ==========================================
def build_signal_report(period):
    now = pd.Timestamp.now(tz="Asia/Tehran")
    if period == "daily":
        if now.hour >= 21:
            start = now.replace(hour=21, minute=0, second=0, microsecond=0)
        elif now.hour < 9:
            start = (now - timedelta(days=1)).replace(hour=21, minute=0, second=0, microsecond=0)
        else:
            return "⏳ هنوز زمان گزارش روزانه نرسیده (بعد از ساعت ۹ شب امتحان کن)."
        label = "روزانه"
    elif period == "weekly":
        days_since_monday = now.weekday()
        monday = now - timedelta(days=days_since_monday)
        monday = monday.replace(hour=0, minute=0, second=0, microsecond=0)
        start = monday
        label = "هفتگی"
        if not (now.weekday() == 4 and now.hour >= 21) and now.weekday() < 4:
            return "⏳ هنوز زمان گزارش هفتگی نرسیده (بعد از ۹ شب جمعه امتحان کن)."
        if now.weekday() in (5, 6):
            start = monday - timedelta(days=7)
    else:
        return "بازه نامعتبر."

    filtered = fetch_signal_history_from_db(start)
    if not filtered:
        return f"📊 گزارش {label}: هیچ سیگنالی در این بازه ثبت نشده است."

    total = len(filtered)
    sl_count = sum(1 for s in filtered if s["result"] == "SL")
    tp1_count = sum(1 for s in filtered if s["result"] == "TP1")
    tp2_count = sum(1 for s in filtered if s["result"] == "TP2")
    tp3_count = sum(1 for s in filtered if s["result"] == "TP3")

    text = (
        f"📊 گزارش {label} سیگنال‌ها\n\n"
        f"✅️ TARGET : {tp1_count + tp2_count + tp3_count}\n"
        f"❌️ SL : {sl_count}\n"
        f"✅️ Tp 1 : {tp1_count}\n"
        f"✅️ TP 2 : {tp2_count}\n"
        f"✅️ TP 3 : {tp3_count}"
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
    init_db()

    try:
        bot.remove_webhook()
        bot.set_webhook(url=f"{PUBLIC_URL}/webhook", allowed_updates=["message", "callback_query"])
        print(f"Webhook set to: {PUBLIC_URL}/webhook")
    except Exception as e:
        print(f"خطا وب‌هوک: {e}")

    threading.Thread(target=run_scheduler, daemon=True).start()
    threading.Thread(target=live_monitor_loop, daemon=True).start()
    print("Gold Bot is running (Supabase Persistent History + 24/7 + Channel)... 🚀")
    run_server()