import os
import time
import random
import threading
import requests
import pandas as pd
import numpy as np
import telebot
import schedule
from http.server import HTTPServer, BaseHTTPRequestHandler

# ==========================================
# ۱. تنظیمات
# ==========================================
TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TOKEN)

MY_CHAT_ID = os.getenv("MY_CHAT_ID", "7232581146")

# آدرس عمومی سرویس برای خود-پینگ
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://my-telegram-bot-gso9.onrender.com")

# تایم‌فریم و بازه بررسی
TIMEFRAME = "5m"
CHECK_INTERVAL_MINUTES = 5

# پارامترهای استراتژی (حالت آسان برای تست)
MIN_BODY = 0.1          # حداقل بدنه خیلی کم (۱ پیپ)
BAND_MARGIN_PCT = 0.002 # فاصله ۰.۲٪ از باند بولینگر (حدود ۷۰ پیپ مثل قبل)

# پارامترهای حد ضرر و حد سود (۱ پیپ طلا = ۰.۱ دلار)
PIP_VALUE = 0.1
SL_PIPS = 50
TP1_PIPS = 50
TP2_PIPS = 90

# کول‌داون‌ها
SIGNAL_COOLDOWN_SECONDS = 600      # ۱۰ دقیقه بین سیگنال‌های هم‌جهت
OPPOSITE_COOLDOWN_SECONDS = 1800   # ۳۰ دقیقه برای سیگنال مخالف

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

# ==========================================
# ۳. متغیرهای وضعیت
# ==========================================
active_signal = None
last_signal_direction = None
last_signal_time = None
analyze_lock = threading.Lock()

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

# ==========================================
# ۴. ارسال پیام‌ها
# ==========================================
def send_sl_message(sig):
    text = f"❌ حد ضرر فعال شد (SL: {sig['sl']})\n\n" + random.choice(SL_MESSAGES)
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا در ارسال پیام SL: {e}")

def send_tp1_message(sig):
    text = (
        f"🎯 رفیق قیمت به TP1 برخورد کرده (TP1: {sig['tp1']})!\n\n"
        "بخشی از سودت رو ببند و ریسک‌فری کن تا خیالت راحت بشه. "
        "ادامه مسیر تا TP2 هم می‌تونه جذاب باشه 😉"
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا در ارسال پیام TP1: {e}")

def send_tp2_message(sig):
    text = f"🏁 حد سود دوم فعال شد (TP2: {sig['tp2']})\n\n" + random.choice(TP2_MESSAGES)
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا در ارسال پیام TP2: {e}")

def send_signal_message(direction, entry, sl, tp1, tp2, last_bb, last_ha, now):
    direction_fa = "خرید (Buy)" if direction == "BUY" else "فروش (Sell)"
    emoji = "🟢" if direction == "BUY" else "🔴"
    ha_status = "صعودی" if direction == "BUY" else "نزولی"
    text = (
        f"{emoji} سیگنال {direction_fa}\n\n"
        f"نماد: XAUUSD (طلا)\n"
        f"تایم‌فریم: {TIMEFRAME}\n"
        f"قیمت ورود: {entry:.2f}\n"
        f"حد ضرر (SL): {sl:.2f} ({SL_PIPS} پیپ)\n"
        f"حد سود ۱ (TP1): {tp1:.2f} ({TP1_PIPS} پیپ)\n"
        f"حد سود ۲ (TP2): {tp2:.2f} ({TP2_PIPS} پیپ)\n"
        f"HA: {ha_status}\n"
        f"BB Upper: {last_bb['BB_Upper']:.2f}\n"
        f"BB Lower: {last_bb['BB_Lower']:.2f}\n"
        f"زمان: {now.strftime('%Y-%m-%d %H:%M')} (ایران)"
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا در ارسال سیگنال: {e}")

# ==========================================
# ۵. مانیتورینگ سیگنال فعال
# ==========================================
def monitor_active_signal(df, now):
    global active_signal
    if active_signal is None:
        return
    sig = active_signal
    df_after = df[df.index > sig["signal_candle_time"]]
    if df_after.empty:
        return

    direction = sig["direction"]
    sl = sig["sl"]
    tp1 = sig["tp1"]
    tp2 = sig["tp2"]

    for _, row in df_after.iterrows():
        high = row["high"]
        low = row["low"]

        if direction == "BUY":
            if low <= sl:
                send_sl_message(sig)
                active_signal = None
                return
            if high >= tp2:
                send_tp2_message(sig)
                active_signal = None
                return
            if high >= tp1 and not sig["tp1_sent"]:
                send_tp1_message(sig)
                sig["tp1_sent"] = True
        else:  # SELL
            if high >= sl:
                send_sl_message(sig)
                active_signal = None
                return
            if low <= tp2:
                send_tp2_message(sig)
                active_signal = None
                return
            if low <= tp1 and not sig["tp1_sent"]:
                send_tp1_message(sig)
                sig["tp1_sent"] = True

# ==========================================
# ۶. تحلیل و تولید سیگنال (شرایط آسان)
# ==========================================
def analyze_and_send():
    global active_signal, last_signal_direction, last_signal_time

    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        current_minutes = now.hour * 60 + now.minute
        if not (8 * 60 + 30 <= current_minutes <= 19 * 60 + 30):
            return

        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 30:
            print("داده کافی دریافت نشد.")
            return

        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)

        last_bb = bb.iloc[-1]
        if pd.isna(last_bb["BB_Lower"]) or pd.isna(last_bb["BB_Upper"]):
            print("مقادیر بولینگر نامعتبر است.")
            return

        # ابتدا سیگنال فعال را بررسی کن
        monitor_active_signal(df, now)

        # اگر سیگنال فعالی باز است، سیگنال جدید نده
        if active_signal is not None:
            print(f"سیگنال فعال ({active_signal['direction']}) در جریان است.")
            return

        last_ha = ha.iloc[-1]
        last_close = float(df["close"].iloc[-1])

        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        body = abs(last_ha["HA_Close"] - last_ha["HA_Open"])

        # فاصله درصدی از باند بولینگر (مثل نسخه اول، آسان)
        near_lower = last_close <= last_bb["BB_Lower"] * (1 + BAND_MARGIN_PCT)
        near_upper = last_close >= last_bb["BB_Upper"] * (1 - BAND_MARGIN_PCT)

        buy_signal = ha_bullish and near_lower and body > MIN_BODY
        sell_signal = ha_bearish and near_upper and body > MIN_BODY

        direction = None
        if buy_signal:
            direction = "BUY"
        elif sell_signal:
            direction = "SELL"

        if direction is None:
            print(f"بررسی {now.strftime('%H:%M')} - سیگنالی وجود ندارد.")
            return

        # کول‌داون‌ها
        if last_signal_time is not None:
            elapsed = (now - last_signal_time).total_seconds()
            if elapsed < SIGNAL_COOLDOWN_SECONDS:
                print(f"کول‌داون سیگنال ({elapsed:.0f} ثانیه) فعال است.")
                return
            if direction != last_signal_direction and elapsed < OPPOSITE_COOLDOWN_SECONDS:
                print(f"کول‌داون سیگنال مخالف ({elapsed:.0f} ثانیه) فعال است.")
                return

        # محاسبه سطوح
        entry = round(last_close, 2)
        if direction == "BUY":
            sl = round(entry - SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry + TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry + TP2_PIPS * PIP_VALUE, 2)
        else:
            sl = round(entry + SL_PIPS * PIP_VALUE, 2)
            tp1 = round(entry - TP1_PIPS * PIP_VALUE, 2)
            tp2 = round(entry - TP2_PIPS * PIP_VALUE, 2)

        send_signal_message(direction, entry, sl, tp1, tp2, last_bb, last_ha, now)

        active_signal = {
            "direction": direction,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "signal_candle_time": df.index[-1],
            "tp1_sent": False,
            "tp2_sent": False,
            "open_time": now
        }
        last_signal_direction = direction
        last_signal_time = now
        print(f"سیگنال {direction} ارسال شد. ورود: {entry}، SL: {sl}، TP1: {tp1}، TP2: {tp2}")

    except Exception as e:
        print(f"خطا در تحلیل: {e}")
    finally:
        analyze_lock.release()

# ==========================================
# ۷. زمان‌بند و خود-پینگ
# ==========================================
def self_ping():
    try:
        requests.get(PUBLIC_URL, timeout=10)
        print(f"Self-ping OK at {time.strftime('%H:%M:%S')}")
    except Exception as e:
        print(f"Self-ping failed: {e}")

def run_scheduler():
    schedule.every(CHECK_INTERVAL_MINUTES).minutes.do(analyze_and_send)
    schedule.every(5).minutes.do(self_ping)
    analyze_and_send()
    self_ping()
    while True:
        schedule.run_pending()
        time.sleep(1)

# ==========================================
# ۸. سرور HTTP
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# ==========================================
# ۹. هندلرهای تلگرام
# ==========================================
@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    bot.reply_to(message, "ربات تحلیل طلا (حالت تست آسان) فعال شد. از ۸:۳۰ تا ۱۹:۳۰ هر ۵ دقیقه بررسی می‌کنم.")
    bot.reply_to(message, f"آیدی عددی شما: {message.chat.id}")

@bot.message_handler(commands=["status"])
def send_status(message):
    if active_signal:
        s = active_signal
        text = (
            f"سیگنال فعال: {s['direction']}\n"
            f"ورود: {s['entry']}\n"
            f"SL: {s['sl']}\n"
            f"TP1: {s['tp1']} (زده شده: {s['tp1_sent']})\n"
            f"TP2: {s['tp2']}\n"
            f"زمان باز شدن: {s['open_time'].strftime('%Y-%m-%d %H:%M')}"
        )
    else:
        text = "هیچ سیگنال فعالی وجود ندارد."
    bot.reply_to(message, text)

# ==========================================
# ۱۰. اجرا
# ==========================================
if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=run_scheduler, daemon=True).start()
    print("Bot is running (easy mode + self-ping)... 🚀")
    bot.infinity_polling(timeout=10, long_polling_timeout=5)