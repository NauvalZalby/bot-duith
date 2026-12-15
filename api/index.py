import os
import sys
import traceback
from flask import request
import telebot

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from web_app import app
from spreadsheet import bot


@app.route('/webhook', methods=['POST', 'GET'])
@app.route('/api/webhook', methods=['POST', 'GET'])
@app.route('/api/index.py', methods=['POST', 'GET'])
def telegram_webhook():
    if request.method == 'GET':
        return "Webhook BOT DUITH Siap Menerima Pesan!", 200

    try:
        json_string = request.get_data().decode('utf-8')
        if not json_string:
            return "Empty body", 400
        update = telebot.types.Update.de_json(json_string)
        bot.process_new_updates([update])
        return "OK", 200
    except Exception as e:
        print(f"[ERROR WEBHOOK] {e}")
        traceback.print_exc()
        return "OK", 200