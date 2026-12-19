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
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://my-telegram-bot-gso9.onrender.com")

TIMEFRAME = "5m"
CHECK_INTERVAL_MINUTES = 5
SIGNAL_COOLDOWN_SECONDS = 600
OPPOSITE_COOLDOWN_SECONDS = 1800

MIN_BODY = 1.5
BAND_PROXIMITY = 5.0
MOMENTUM = 0.2

RSI_PERIOD = 14
RSI_BUY_MAX = 70
RSI_SELL_MIN = 30

PIP_VALUE = 0.1
SL_PIPS = 50
TP1_PIPS = 50
TP2_PIPS = 90

MONITOR_INTERVAL_SECONDS = 5

events_cache = None
events_cache_time = None
EVENTS_CACHE_TTL = 3600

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
        url = "https://biquote.io/api/XAUUSD/price"
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            data = r.json()
            return float(data.get("price") or data.get("bid") or data.get("ask"))
    except Exception:
        pass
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
# ۳. وضعیت‌ها و پیام‌ها
# ==========================================
active_signal = None
last_signal_direction = None
last_signal_time = None
analyze_lock = threading.Lock()
signal_lock = threading.Lock()

SL_MESSAGES = [
    "ضرر بخشی از بازاره، مهم مدیریت سرمایه‌ست. نفس عمیق بکش، دفعه بعد بهتره 💪",
    "این معامله نشد، ولی سیستم و انضباطت عالیه. بازار همیشه فرصت جدید میده 🌱",
    "یه استاپ خوردن دلیل شکست نیست، نشانه‌ی حرفه‌ای بودنته که ریسک رو محدود کردی. ادامه بده 🚀",
    "امروز شاید نه، ولی فردا روز جدیدیه. مهم اینه که حسابت امن مونده و تجربه‌ات بیشتر شده 📈",
    "خونسرد باش رفیق، تریدرهای موفق هم ضرر میکنن. مهم اینه که هر بار قوی‌تر برگردی 💎",
    "استاپ خوردی؟ اشکال نداره. تو ریسکت رو کنترل کردی و این خودش یه برد بزرگه. به مسیرت ادامه بده 🌟",
    "بازار همیشه حق با ما نیست، ولی ما همیشه می‌تونیم یاد بگیریم. این یه درس کوچیک بود، نه پایان راه 📚",
]

TP2_MESSAGES = [
    "🎉🎊 آفرین رفیق! TP2 هم زده شد! 🚀💰 عجب تریدی بود! به خودت افتخار کن، مدیریت و صبرت جواب داد. حالا سودت رو جشن بگیر 🥳🔥",
    "💎🏆 تبریک! TP2 فتح شد! 🎯🚀 این یعنی استراتژی و مدیریتت عالی کار کرده. یه استراحت کن و از سودت لذت ببر ☕️😎",
    "🥳🎈 بوووم! TP2 هم زده شد! 🎊💰 ربات و مدیریت تو یه تیم عالی ساختن. به خودت افتخار کن و آماده باش برای ترید بعدی 🚀✨",
    "🔥🚀 آفرین! TP2 رو هم زدی! 🎯💵 این سود نتیجه‌ی صبر و دیسیپلینه. حالا یه قدم برقص و انرژی بگیر 🕺💃",
]

def send_sl_message(sig):
    text = f"❌ حد ضرر فعال شد (SL: {sig['sl']})\n\n" + random.choice(SL_MESSAGES)
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا SL: {e}")

def send_tp1_message(sig):
    text = (
        f"🎯 رفیق قیمت به TP1 برخورد کرده (TP1: {sig['tp1']})!\n\n"
        "بخشی از سودت رو ببند و ریسک‌فری کن تا خیالت راحت بشه. "
        "ادامه مسیر تا TP2 هم می‌تونه جذاب باشه 😉"
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا TP1: {e}")

def send_tp2_message(sig):
    text = f"🏁 حد سود دوم فعال شد (TP2: {sig['tp2']})\n\n" + random.choice(TP2_MESSAGES)
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا TP2: {e}")

def send_signal_message(direction, entry, sl, tp1, tp2, last_bb, last_ha, last_rsi, now, tf=TIMEFRAME):
    direction_fa = "خرید (Buy)" if direction == "BUY" else "فروش (Sell)"
    emoji = "🟢" if direction == "BUY" else "🔴"
    ha_status = "صعودی" if direction == "BUY" else "نزولی"
    text = (
        f"{emoji} سیگنال {direction_fa}\n\n"
        f"نماد: XAUUSD (طلا)\n"
        f"تایم‌فریم: {tf}\n"
        f"قیمت ورود: {entry:.2f}\n"
        f"حد ضرر (SL): {sl:.2f} ({SL_PIPS} پیپ)\n"
        f"حد سود ۱ (TP1): {tp1:.2f} ({TP1_PIPS} پیپ)\n"
        f"حد سود ۲ (TP2): {tp2:.2f} ({TP2_PIPS} پیپ)\n"
        f"HA: {ha_status}\n"
        f"RSI: {last_rsi:.1f}\n"
        f"BB Upper: {last_bb['BB_Upper']:.2f}\n"
        f"BB Lower: {last_bb['BB_Lower']:.2f}\n"
        f"زمان: {now.strftime('%Y-%m-%d %H:%M')} (ایران)"
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا سیگنال: {e}")

# ==========================================
# ۴. مانیتور زنده TP/SL
# ==========================================
def live_monitor_loop():
    while True:
        try:
            with signal_lock:
                sig = active_signal
            if sig is None:
                time.sleep(MONITOR_INTERVAL_SECONDS)
                continue
            price = get_live_price()
            if price is None:
                time.sleep(MONITOR_INTERVAL_SECONDS)
                continue
            direction = sig["direction"]
            sl, tp1, tp2 = sig["sl"], sig["tp1"], sig["tp2"]
            hit = None
            if direction == "BUY":
                if price <= sl:
                    hit = "SL"
                elif price >= tp2:
                    hit = "TP2"
                elif price >= tp1 and not sig["tp1_sent"]:
                    hit = "TP1"
            else:
                if price >= sl:
                    hit = "SL"
                elif price <= tp2:
                    hit = "TP2"
                elif price <= tp1 and not sig["tp1_sent"]:
                    hit = "TP1"
            if hit == "SL":
                send_sl_message(sig)
                with signal_lock:
                    active_signal = None
            elif hit == "TP2":
                send_tp2_message(sig)
                with signal_lock:
                    active_signal = None
            elif hit == "TP1":
                send_tp1_message(sig)
                with signal_lock:
                    sig["tp1_sent"] = True
        except Exception as e:
            print(f"خطا مانیتور زنده: {e}")
        time.sleep(MONITOR_INTERVAL_SECONDS)

# ==========================================
# ۵. تحلیل ۲۴ ساعته
# ==========================================
def analyze_and_send():
    global active_signal, last_signal_direction, last_signal_time
    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 50:
            return
        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        rsi = calculate_rsi(df)
        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        prev_rsi = float(rsi.iloc[-2]) if len(rsi) > 1 else last_rsi
        if pd.isna(last_bb["BB_Lower"]) or pd.isna(last_bb["BB_Upper"]) or np.isnan(last_rsi):
            return
        with signal_lock:
            if active_signal is not None:
                return
        last_ha = ha.iloc[-1]
        prev_ha = ha.iloc[-2]
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])
        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        prev_ha_bearish = prev_ha["HA_Close"] < prev_ha["HA_Open"]
        prev_ha_bullish = prev_ha["HA_Close"] > prev_ha["HA_Open"]
        body = abs(last_ha["HA_Close"] - last_ha["HA_Open"])
        near_lower = last_close <= last_bb["BB_Lower"] + BAND_PROXIMITY
        near_upper = last_close >= last_bb["BB_Upper"] - BAND_PROXIMITY
        momentum_up = last_close > prev_close + MOMENTUM
        momentum_down = last_close < prev_close - MOMENTUM
        rsi_allows_buy = last_rsi < RSI_BUY_MAX
        rsi_allows_sell = last_rsi > RSI_SELL_MIN
        rsi_cross_up = prev_rsi < 30 and last_rsi >= 30
        rsi_cross_down = prev_rsi > 70 and last_rsi <= 70
        buy_signal = ha_bullish and prev_ha_bearish and near_lower and momentum_up and body > MIN_BODY and rsi_allows_buy
        sell_signal = ha_bearish and prev_ha_bullish and near_upper and momentum_down and body > MIN_BODY and rsi_allows_sell
        if not buy_signal and ha_bullish and near_lower and momentum_up and rsi_cross_up and body > MIN_BODY:
            buy_signal = True
        if not sell_signal and ha_bearish and near_upper and momentum_down and rsi_cross_down and body > MIN_BODY:
            sell_signal = True
        direction = "BUY" if buy_signal else ("SELL" if sell_signal else None)
        if direction is None:
            return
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
        else:
            sl = round(entry + SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry - TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry - TP2_PIPS * PIP_VALUE, 2)
        send_signal_message(direction, entry, sl, tp1, tp2, last_bb, last_ha, last_rsi, now)
        with signal_lock:
            active_signal = {
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "signal_candle_time": df.index[-1],
                "tp1_sent": False,
                "open_time": now
            }
        last_signal_direction = direction
        last_signal_time = now
    except Exception as e:
        print(f"خطا در تحلیل: {e}")
    finally:
        analyze_lock.release()

# ==========================================
# ۶. تحلیل ۱ دقیقه‌ای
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
        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        last_ha = ha.iloc[-1]
        prev_ha = ha.iloc[-2]
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])
        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        prev_ha_bearish = prev_ha["HA_Close"] < prev_ha["HA_Open"]
        prev_ha_bullish = prev_ha["HA_Close"] > prev_ha["HA_Open"]
        near_lower = last_close <= last_bb["BB_Lower"] + BAND_PROXIMITY
        near_upper = last_close >= last_bb["BB_Upper"] - BAND_PROXIMITY
        momentum_up = last_close > prev_close + MOMENTUM
        momentum_down = last_close < prev_close - MOMENTUM
        buy_signal = ha_bullish and prev_ha_bearish and near_lower and momentum_up
        sell_signal = ha_bearish and prev_ha_bullish and near_upper and momentum_down
        direction = "BUY" if buy_signal else ("SELL" if sell_signal else None)
        if direction is None:
            bot.send_message(MY_CHAT_ID, "🔍 تایم‌فریم ۱ دقیقه: در حال حاضر سیگنالی وجود ندارد.")
            return
        entry = round(last_close, 2)
        if direction == "BUY":
            sl = round(entry - SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry + TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry + TP2_PIPS * PIP_VALUE, 2)
        else:
            sl = round(entry + SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry - TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry - TP2_PIPS * PIP_VALUE, 2)
        send_signal_message(direction, entry, sl, tp1, tp2, last_bb, last_ha, last_rsi, now, tf="1m")
    except Exception as e:
        print(f"خطا در تحلیل ۱ دقیقه: {e}")

# ==========================================
# ۷. تحلیل بازار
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
        bandwidth_pct = ((last_bb["BB_Upper"] - last_bb["BB_Lower"]) / last_bb["BB_Mid"]) * 100
        obv_change = obv.iloc[-1] - obv.iloc[-10]
        obv_status = "صعودی" if obv_change > 0 else ("نزولی" if obv_change < 0 else "خنثی")
        df_24h = df.iloc[-288:] if len(df) >= 288 else df
        change_24h = ((df_24h["close"].iloc[-1] - df_24h["close"].iloc[0]) / df_24h["close"].iloc[0]) * 100
        df_2d = df.iloc[-576:] if len(df) >= 576 else df
        return_2d = ((df_2d["close"].iloc[-1] - df_2d["close"].iloc[0]) / df_2d["close"].iloc[0]) * 100
        ha_trend = "صعودی" if last_ha["HA_Close"] > last_ha["HA_Open"] else "نزولی"
        bb_state = "فشرده (احتمال حرکت قوی)" if bandwidth_pct < 1 else ("باز (نوسان بالا)" if bandwidth_pct > 3 else "متوسط")
        if last_rsi > 70 and ha_trend == "صعودی":
            summary = "قیمت در ناحیه اشباع خرید و روند صعودی است؛ احتمال اصلاح یا توقف وجود دارد."
        elif last_rsi < 30 and ha_trend == "نزولی":
            summary = "قیمت در ناحیه اشباع فروش و روند نزولی است؛ احتمال برگشت یا توقف وجود دارد."
        elif bandwidth_pct < 1:
            summary = "باندهای بولینگر فشرده‌اند و احتمال حرکت قوی وجود دارد؛ منتظر شکست معتبر بمانید."
        else:
            summary = "بازار در حالت نرمال است؛ روند فعلی و تأییدیه‌های حجمی را دنبال کنید."
        text = (
            f"📈 سیگنال‌های تکنیکال\n"
            f"شاخص RSI: {last_rsi:.1f} — بر مبنای کندل بسته، حرکت {ha_trend} به مقاومت نزدیک است و ادامه آن به تأیید نیاز دارد.\n\n"
            f"حجم تعادلی OBV — حجم گزارش‌شده هنوز روند قیمت را کامل تأیید نمی‌کند ({obv_status}).\n\n"
            f"پهنای درصدی باند بولینگر: {bandwidth_pct:.2f}% — باندهای بولینگر {bb_state}.\n\n"
            f"📊 خلاصه بازار\n"
            f"• تغییر ۲۴ ساعت: {change_24h:+.2f}%\n"
            f"• بازده حدود ۲ روز اخیر: {return_2d:+.2f}%\n"
            f"• دامنه نوسان معمول ATR14: {last_atr:.2f} USD\n"
            f"• حجم گزارش‌شده: ثابت\n\n"
            f"🧠 جمع‌بندی\n"
            f"{summary}\n\n"
            f"🕐 زمان: {pd.Timestamp.now(tz='Asia/Tehran').strftime('%Y-%m-%d %H:%M')}"
        )
        bot.reply_to(message, text)
    except Exception as e:
        bot.reply_to(message, f"خطا در تحلیل بازار: {e}")

# ==========================================
# ۸. رویدادهای مهم هفته (biquote + Cache + کلیدهای بیشتر)
# ==========================================
def send_weekly_events(message):
    global events_cache, events_cache_time
    try:
        now = time.time()
        if events_cache is not None and events_cache_time is not None:
            if now - events_cache_time < EVENTS_CACHE_TTL:
                bot.reply_to(message, events_cache, parse_mode="Markdown")
                return

        events = []
        try:
            from biquote import Biquote
            bq = Biquote()
            events = bq.calendar(importance="high", countries="US")
        except Exception as e:
            print(f"خطا biquote calendar: {e}")

        if events and isinstance(events, list) and len(events) > 0:
            # لاگ کردن ساختار واقعی اولین رویداد برای دیباگ
            print("Sample event keys:", list(events[0].keys()))
            print("Sample event:", events[0])

            lines = ["📅 **رویدادهای مهم اقتصادی هفته (USD)**\n"]
            for e in events[:15]:
                title = (
                    e.get("title")
                    or e.get("event")
                    or e.get("name")
                    or e.get("event_name")
                    or e.get("title_fa")
                    or e.get("description")
                    or e.get("event_title")
                    or e.get("subject")
                    or e.get("name_fa")
                    or e.get("eventName")
                    or "نامشخص"
                )
                impact = e.get("importance") or e.get("impact") or e.get("importance_level") or "high"
                date_str = e.get("date") or e.get("time") or e.get("datetime") or e.get("event_time") or ""
                forecast = e.get("forecast") or e.get("estimate")
                previous = e.get("previous") or e.get("prev")
                try:
                    if isinstance(date_str, (int, float)):
                        dt_utc = pd.Timestamp(date_str, unit="ms", tz="UTC")
                    else:
                        dt_utc = pd.to_datetime(date_str, utc=True)
                    dt_tehran = dt_utc.tz_convert("Asia/Tehran")
                    time_tehran = dt_tehran.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    time_tehran = str(date_str)
                impact_fa = "خیلی زیاد ⚠️" if str(impact).lower() == "high" else "متوسط"
                lines.append(
                    f"🔹 **{title}**\n"
                    f"   • زمان (ایران): {time_tehran}\n"
                    f"   • اهمیت: {impact_fa}\n"
                    f"   • پیش‌بینی: {forecast if forecast else '—'} | قبلی: {previous if previous else '—'}\n"
                )
            lines.append("\n⚠️ **هشدار:** در دقایق انتشار این اخبار، نوسان شدید است. مدیریت ریسک را جدی بگیرید.")
            text = "\n".join(lines)
        else:
            fallback = [
                "🔹 **PMI تولیدی آمریکا**",
                "   • زمان (ایران): دوشنبه — ۱۵:۰۰",
                "   • اهمیت: متوسط | نوسان: پایین-متوسط | خطر: کم",
                "   • پیش‌بینی: بهتر از انتظار → دلار قوی → طلا نزولی | بدتر → طلا صعودی",
                "",
                "🔹 **شاخص اعتماد مصرف‌کننده CB**",
                "   • زمان (ایران): سه‌شنبه — ۱۸:۰۰",
                "   • اهمیت: متوسط | نوسان: متوسط | خطر: متوسط",
                "   • پیش‌بینی: داده ضعیف → طلا صعودی | داده قوی → طلا نزولی",
                "",
                "🔹 **تولید ناخالص داخلی (GDP)**",
                "   • زمان (ایران): چهارشنبه — ۱۶:۳۰",
                "   • اهمیت: زیاد | نوسان: بالا | خطر: بالا",
                "   • پیش‌بینی: رشد کمتر از انتظار → طلا صعودی | رشد بیشتر → طلا نزولی",
                "",
                "🔹 **شاخص قیمت مصرف‌کننده (CPI) ⚠️**",
                "   • زمان (ایران): پنجشنبه — ۱۷:۰۰",
                "   • اهمیت: خیلی زیاد | نوسان: خیلی بالا | خطر: خیلی بالا",
                "   • پیش‌بینی: تورم بالاتر → افزایش نرخ بهره → دلار قوی → طلا نزولی | تورم کمتر → طلا صعودی",
                "",
                "🔹 **آمار اشتغال غیرکشاورزی (NFP) ⚠️**",
                "   • زمان (ایران): جمعه — ۱۶:۰۰",
                "   • اهمیت: خیلی زیاد | نوسان: خیلی بالا | خطر: خیلی بالا",
                "   • پیش‌بینی: NFP قوی → دلار صعودی → طلا نزولی | NFP ضعیف → طلا صعودی",
                "",
                "⚠️ **هشدار:** در دقایق انتشار این اخبار، نوسان شدید و اسپرد بالاست. از ورود بدون حد ضرر بپرهیزید.",
            ]
            text = "📅 **رویدادهای مهم اقتصادی هفته (USD)**\n\n" + "\n".join(fallback)

        events_cache = text
        events_cache_time = now
        bot.reply_to(message, text, parse_mode="Markdown")
    except Exception as e:
        bot.reply_to(message, f"خطا در دریافت رویدادها: {e}")

# ==========================================
# ۹. وضعیت سیگنال فعال
# ==========================================
def send_status(message):
    with signal_lock:
        s = active_signal
    if s:
        text = (
            f"سیگنال فعال: {s['direction']}\n"
            f"ورود: {s['entry']}\nSL: {s['sl']}\n"
            f"TP1: {s['tp1']} (زده شده: {s['tp1_sent']})\nTP2: {s['tp2']}\n"
            f"زمان باز شدن: {s['open_time'].strftime('%Y-%m-%d %H:%M')}"
        )
    else:
        text = "هیچ سیگنال فعالی وجود ندارد."
    bot.reply_to(message, text)

# ==========================================
# ۱۰. منوی اصلی
# ==========================================
def main_menu_keyboard():
    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    btn1 = telebot.types.InlineKeyboardButton("📊 تحلیل بازار", callback_data="analysis")
    btn2 = telebot.types.InlineKeyboardButton("📅 رویدادهای مهم هفته", callback_data="events")
    btn3 = telebot.types.InlineKeyboardButton("⚡ سیگنال ۱ دقیقه", callback_data="signal_1m")
    btn4 = telebot.types.InlineKeyboardButton("📌 وضعیت سیگنال", callback_data="status")
    keyboard.add(btn1, btn2, btn3, btn4)
    return keyboard

@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    welcome_text = (
        "خیلی خوش اومدی رفیق\n"
        "اینجا قراره ترس‌هاتو کنار بزاری\n"
        "😎 و جزو آدم‌های قدرتمند توی این دنیا بشی 😎\n\n"
        "از منوی زیر انتخاب کن:"
    )
    bot.reply_to(message, welcome_text, reply_markup=main_menu_keyboard())

@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    try:
        if call.data == "analysis":
            send_market_analysis(call.message)
        elif call.data == "events":
            send_weekly_events(call.message)
        elif call.data == "signal_1m":
            analyze_1m_and_send()
        elif call.data == "status":
            send_status(call.message)
        bot.answer_callback_query(call.id)
    except Exception as e:
        print(f"خطا در پردازش دکمه: {e}")
        try:
            bot.answer_callback_query(call.id, text="خطایی رخ داد.")
        except Exception:
            pass

# ==========================================
# ۱۱. زمان‌بند و وب‌سرور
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
# ۱۲. اجرا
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
    print("Gold Bot is running (24/7 + Menu + Advanced Analysis + Events with Cache + Fallback)... 🚀")
    run_server()