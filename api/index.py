import os
import sys
from urllib.parse import parse_qsl, urlencode
from flask import render_template, request
import telebot

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web_app import app
from spreadsheet import bot

# Kembalikan path asli (/webhook, /, /u/..., /api/...) yang dititipkan vercel.json
orig_wsgi = app.wsgi_app
def vercel_path_middleware(environ, start_response):
    qs = parse_qsl(environ.get('QUERY_STRING', ''), keep_blank_values=True)
    new_qs = []
    real_path = None
    for k, v in qs:
        if k == '__path':
            real_path = v if v.startswith('/') else '/' + v
        else:
            new_qs.append((k, v))
    if real_path:
        environ['PATH_INFO'] = real_path
        environ['QUERY_STRING'] = urlencode(new_qs)
    return orig_wsgi(environ, start_response)

app.wsgi_app = vercel_path_middleware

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