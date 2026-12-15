import os
import threading
from flask import Flask, jsonify, render_template, request
import telebot
import spreadsheet as bot_core

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')
if not os.path.isdir(TEMPLATE_DIR):
    alt_dir = os.path.join(BASE_DIR, 'Templates')
    if os.path.isdir(alt_dir):
        TEMPLATE_DIR = alt_dir

app = Flask(__name__, template_folder=TEMPLATE_DIR)


def resolve_default_uid(raw_uid=''):
    """Menentukan User ID secara otomatis dari URL atau dari akun terdaftar jika hanya 1 user."""
    uid = str(raw_uid or '').strip()
    if uid:
        return uid

    user_data = bot_core.load_user_data()
    connected_uids = [
        k for k, v in user_data.items()
        if (isinstance(v, dict) and str(v.get('sheet_url', '')).startswith('http'))
        or (isinstance(v, str) and v.startswith('http'))
    ]
    if len(connected_uids) == 1:
        return connected_uids[0]
    return ''


# --- ENDPOINT WEBHOOK TELEGRAM (UNTUK VERCEL) ---
@app.route('/webhook', methods=['POST'])
def telegram_webhook():
    if request.headers.get('content-type') == 'application/json':
        json_string = request.get_data().decode('utf-8')
        update = telebot.types.Update.de_json(json_string)
        bot_core.bot.process_new_updates([update])
        return 'OK', 200
    return 'Forbidden', 403


# --- HALAMAN WEB DASHBOARD ---
@app.route('/')
def index():
    uid = resolve_default_uid(request.args.get('uid', ''))
    return render_template('dashboard.html', default_uid=uid)


@app.route('/u/<uid>')
def user_dashboard(uid):
    clean_uid = resolve_default_uid(uid)
    return render_template('dashboard.html', default_uid=clean_uid)


# --- API TRANSAKSI ---
@app.route('/api/transactions', methods=['GET'])
def api_get_transactions():
    uid = resolve_default_uid(request.args.get('uid', ''))
    if not uid:
        return jsonify({
            'status': 'need_uid',
            'message': 'Buka dashboard melalui tombol ⚡ Buka Web Dashboard di bot Telegram kamu.'
        }), 400

    if not bot_core.is_user_connected(uid):
        return jsonify({
            'status': 'error',
            'message': 'Akun Telegram ini belum menghubungkan Google Sheet di bot (/setsheet).'
        }), 404

    try:
        transactions, spreadsheet = bot_core.get_all_transactions(uid)
        transactions.sort(key=lambda x: (x['tanggal'], x['row_idx']), reverse=True)
        sheet_url = bot_core.get_user_sheet_url(uid)
        sheet_title = spreadsheet.title if spreadsheet else 'Google Sheet'

        return jsonify({
            'status': 'success',
            'uid': uid,
            'sheet_title': sheet_title,
            'sheet_url': sheet_url,
            'data': transactions
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@app.route('/api/transactions', methods=['POST'])
def api_add_transaction():
    body = request.json or {}
    uid = resolve_default_uid(body.get('uid', ''))
    keterangan = str(body.get('keterangan', '')).strip().capitalize()
    kategori = str(body.get('kategori', 'Lainnya')).strip()
    tanggal = str(body.get('tanggal', '')).strip() or bot_core.now_wib().strftime('%Y-%m-%d')

    try:
        nominal = int(body.get('nominal', 0))
    except (ValueError, TypeError):
        return jsonify({'status': 'error', 'message': 'Nominal tidak valid.'}), 400

    if not uid or not keterangan or nominal <= 0:
        return jsonify({'status': 'error', 'message': 'Data tidak lengkap.'}), 400

    try:
        sheet = bot_core.get_user_worksheet(uid, tanggal)
        new_id = bot_core.generate_short_id()
        sheet.append_row(
            [uid, new_id, tanggal, kategori, keterangan, nominal],
            value_input_option='RAW',
            insert_data_option='INSERT_ROWS',
            table_range='A1:F1'
        )
        bot_core.sync_sheet_formatting(sheet)
        return jsonify({'status': 'success', 'id': new_id})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@app.route('/api/transactions/<tx_id>', methods=['PUT'])
def api_edit_transaction(tx_id):
    body = request.json or {}
    uid = resolve_default_uid(body.get('uid', ''))
    keterangan = str(body.get('keterangan', '')).strip().capitalize()
    kategori = str(body.get('kategori', 'Lainnya')).strip()
    new_date = str(body.get('tanggal', '')).strip()

    try:
        nominal = int(body.get('nominal', 0))
    except (ValueError, TypeError):
        return jsonify({'status': 'error', 'message': 'Nominal tidak valid.'}), 400

    try:
        transactions, spreadsheet = bot_core.get_all_transactions(uid)
        tx = next((t for t in transactions if str(t['id']) == str(tx_id)), None)
        if not tx or not spreadsheet:
            return jsonify({'status': 'error', 'message': 'Transaksi tidak ditemukan.'}), 404

        target_date = new_date or tx['tanggal']
        old_sheet = spreadsheet.worksheet(tx['sheet_title'])
        target_tab_name = bot_core.get_month_tab_name(target_date)

        if tx['sheet_title'] == target_tab_name:
            row_idx = tx['row_idx']
            spreadsheet.values_update(
                f"'{tx['sheet_title']}'!C{row_idx}:F{row_idx}",
                params={'valueInputOption': 'RAW'},
                body={'values': [[target_date, kategori, keterangan, nominal]]}
            )
            bot_core.sync_sheet_formatting(old_sheet)
        else:
            target_sheet = bot_core.get_or_create_month_worksheet(
                spreadsheet, target_tab_name, auto_format=False
            )
            target_sheet.append_row(
                [tx['user_id'], tx['id'], target_date, kategori, keterangan, nominal],
                value_input_option='RAW',
                insert_data_option='INSERT_ROWS',
                table_range='A1:F1'
            )
            old_sheet.delete_rows(tx['row_idx'])
            bot_core.sync_sheet_formatting(old_sheet)
            bot_core.sync_sheet_formatting(target_sheet)

        return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@app.route('/api/transactions/<tx_id>', methods=['DELETE'])
def api_delete_transaction(tx_id):
    uid = resolve_default_uid(request.args.get('uid', ''))
    try:
        transactions, spreadsheet = bot_core.get_all_transactions(uid)
        tx = next((t for t in transactions if str(t['id']) == str(tx_id)), None)
        if not tx or not spreadsheet:
            return jsonify({'status': 'error', 'message': 'Transaksi tidak ditemukan.'}), 404

        sheet = spreadsheet.worksheet(tx['sheet_title'])
        sheet.delete_rows(tx['row_idx'])
        bot_core.sync_sheet_formatting(sheet)
        return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


def start_telegram_bot_background():
    """Menjalankan bot polling di latar belakang khusus saat dijalankan lokal."""
    if os.getenv('VERCEL') or os.getenv('ENABLE_BOT_POLLING', 'true').lower() != 'true':
        return
    try:
        print('BOT DUITH (Telegram Polling Background) berjalan...')
        bot_core.bot.infinity_polling(timeout=10, long_polling_timeout=5)
    except Exception as e:
        print(f'[ERROR] Bot polling berhenti: {e}')


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    is_debug = os.getenv('FLASK_DEBUG', 'false').lower() == 'true'

    if not is_debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        bot_thread = threading.Thread(target=start_telegram_bot_background, daemon=True)
        bot_thread.start()

    app.run(host='0.0.0.0', port=port, debug=is_debug)