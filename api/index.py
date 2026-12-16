import os
import sys
from flask import render_template, request
import telebot

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web_app import app
from spreadsheet import bot

# Jaga-jaga jika link dashboard memakai format /u/7793148004
if not any(rule.rule == '/u/<uid>' for rule in app.url_map.iter_rules()):
    @app.route('/u/<uid>')
    def user_dashboard_alias(uid):
        return render_template('dashboard.html', default_uid=str(uid).strip())

@app.route('/webhook', methods=['POST', 'GET'])
def vercel_telegram_webhook():
    if request.method == 'POST':
        json_string = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_string)
        bot.process_new_updates([update])
        return 'OK', 200
    return 'Webhook BOT DUITH Aktif!', 200