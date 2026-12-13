import os
import telebot
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

# توکن رو از تنظیمات Render می‌خونه
TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TOKEN)

# --- بخش ربات تلگرام ---
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    bot.reply_to(message, "سلام! ربات من با موفقیت روی رندر روشن شد.")

@bot.message_handler(func=lambda message: True)
def echo_all(message):
    bot.reply_to(message, message.text)

# --- بخش وب‌سرور (برای اینکه رندر فکر نکنه ربات خوابیده) ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running!")

def run_server():
    # رندر خودش یه پورت اختصاصی میده، این کد اون رو می‌خونه
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    server.serve_forever()

# وب‌سرور رو در پس‌زمینه اجرا می‌کنیم
threading.Thread(target=run_server, daemon=True).start()

# ربات رو روشن نگه می‌داریم
print("Bot is running...")
bot.infinity_polling()