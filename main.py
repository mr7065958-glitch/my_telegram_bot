import os
import time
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

# آیدی عددی تلگرام خودت (همون که ربات بهت داد)
MY_CHAT_ID = "7232581146"

# تایم‌فریم و بازه بررسی (۵ دقیقه‌ای)
TIMEFRAME = "5m"
CHECK_INTERVAL_MINUTES = 5
COOLDOWN_SECONDS = 900  # ۱۵ دقیقه

# ==========================================
# ۲. دریافت داده و محاسبه اندیکاتورها
# ==========================================
def get_xauusd_ohlc(interval=TIMEFRAME, limit=200):
    """دریافت کندل‌های XAUUSD از biquote"""
    url = f"https://biquote.io/api/XAUUSD/ohlc"
    params = {"interval": interval, "limit": limit}
    r = requests.get(url, params=params, timeout=15)
    data = r.json()
    df = pd.DataFrame(data["bars"])
    df["openTime"] = pd.to_datetime(df["openTime"])
    df = df.set_index("openTime").sort_index()
    # فقط کندل‌های بسته شده
    df = df[df["isOpen"] == False]
    return df

def calculate_heikin_ashi(df):
    """محاسبه Heikin Ashi"""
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
    """محاسبه Bollinger Bands روی قیمت Close خام"""
    sma = df["close"].rolling(window=period).mean()
    rolling_std = df["close"].rolling(window=period).std()
    upper = sma + (rolling_std * std)
    lower = sma - (rolling_std * std)
    return pd.DataFrame({"BB_Upper": upper, "BB_Lower": lower, "BB_Mid": sma})

# ==========================================
# ۳. تحلیل و ارسال سیگنال
# ==========================================
last_signal_time = None

def analyze_and_send():
    global last_signal_time
    
    # بررسی بازه زمانی (۸:۳۰ تا ۱۹:۳۰ به وقت ایران)
    now = pd.Timestamp.now(tz="Asia/Tehran")
    hour = now.hour
    minute = now.minute
    current_minutes = hour * 60 + minute
    if not (8 * 60 + 30 <= current_minutes <= 19 * 60 + 30):
        return  # خارج از بازه، کاری نکن
    
    try:
        df = get_xauusd_ohlc(interval=TIMEFRAME, limit=200)
        if len(df) < 30:
            return
        
        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        
        # آخرین کندل بسته شده
        last_ha = ha.iloc[-1]
        last_bb = bb.iloc[-1]
        last_close = df["close"].iloc[-1]
        
        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        
        near_lower = last_close <= last_bb["BB_Lower"] * 1.002
        near_upper = last_close >= last_bb["BB_Upper"] * 0.998
        
        signal = None
        if ha_bullish and near_lower:
            signal = "🟢 سیگنال خرید (Buy)"
        elif ha_bearish and near_upper:
            signal = "🔴 سیگنال فروش (Sell)"
        
        if signal:
            # جلوگیری از ارسال تکراری در ۱۵ دقیقه اخیر
            if last_signal_time and (now - last_signal_time).total_seconds() < COOLDOWN_SECONDS:
                return
            last_signal_time = now
            
            text = (
                f"{signal}\n\n"
                f"نماد: XAUUSD (طلا)\n"
                f"تایم‌فریم: {TIMEFRAME}\n"
                f"قیمت فعلی: {last_close:.2f}\n"
                f"HA: {'صعودی' if ha_bullish else 'نزولی'}\n"
                f"BB Upper: {last_bb['BB_Upper']:.2f}\n"
                f"BB Lower: {last_bb['BB_Lower']:.2f}\n"
                f"زمان: {now.strftime('%Y-%m-%d %H:%M')} (ایران)"
            )
            bot.send_message(MY_CHAT_ID, text)
            print(f"سیگنال ارسال شد: {signal}")
        else:
            print(f"بررسی شد در {now.strftime('%H:%M')} - سیگنالی وجود ندارد.")
    except Exception as e:
        print(f"خطا در تحلیل: {e}")

# ==========================================
# ۴. زمان‌بند
# ==========================================
def run_scheduler():
    schedule.every(CHECK_INTERVAL_MINUTES).minutes.do(analyze_and_send)
    # یک بار هم بلافاصله بعد از روشن شدن اجرا کن
    analyze_and_send()
    while True:
        schedule.run_pending()
        time.sleep(1)

# ==========================================
# ۵. سرور HTTP (برای رندر)
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is alive!")
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# ==========================================
# ۶. هندلر تلگرام
# ==========================================
@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    bot.reply_to(message, "ربات تحلیل طلا فعال شد. از ۸:۳۰ تا ۱۹:۳۰ هر ۵ دقیقه بررسی می‌کنم.")
    bot.reply_to(message, f"آیدی عددی شما: {message.chat.id}")

# ==========================================
# ۷. اجرا
# ==========================================
if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=run_scheduler, daemon=True).start()
    print("Bot is running... 🚀")
    bot.infinity_polling(timeout=10, long_polling_timeout=5)