import os
import sys
from flask import request
import telebot

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web_app import app
from spreadsheet import bot

@app.route('/webhook', methods=['POST', 'GET'])
@app.route('/api/index.py', methods=['POST', 'GET'])
def vercel_telegram_webhook():
    if request.method == 'POST':
        json_string = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_string)
        bot.process_new_updates([update])
        return 'OK', 200
    return 'Webhook BOT DUITH Aktif!', 200