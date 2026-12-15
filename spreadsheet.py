import calendar
import csv
import io
import json
import os
import random
import re
import string
import traceback
from datetime import datetime, timedelta, timezone
import gspread
from oauth2client.service_account import ServiceAccountCredentials
import telebot
from telebot import apihelper
from telebot.apihelper import ApiTelegramException
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

# Mengaktifkan auto-retry jika koneksi/proxy ke API Telegram sempat tersendat
apihelper.RETRY_ON_ERROR = True
apihelper.RETRY_TIMEOUT = 3

# ----------------------------------------------------
# 1. KONFIGURASI BOT & GOOGLE SHEETS (SUPPORT VERCEL)
# ----------------------------------------------------
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN', '8819678108:AAGDTan1sRb9SnwLrMAyjTmxCUOVqoG2uCg').strip()
SERVICE_ACCOUNT_FILE = 'credentials.json'
MASTER_USER_SHEET_ID = os.getenv('MASTER_USER_SHEET_ID', '').strip()
USER_DATA_FILE = '/tmp/user_sheets.json' if os.getenv('VERCEL') else 'user_sheets.json'

_vercel_prod_url = os.getenv('VERCEL_PROJECT_PRODUCTION_URL', '').strip()
_vercel_url = os.getenv('VERCEL_URL', '').strip()
WEB_DASHBOARD_URL = (
    os.getenv('WEB_DASHBOARD_URL')
    or (f"https://{_vercel_prod_url}" if _vercel_prod_url else '')
    or (f"https://{_vercel_url}" if _vercel_url else '')
    or 'http://127.0.0.1:5000'
).strip().rstrip('/')

CATEGORIES = [
    'Elektronik',
    'Makanan/Minuman',
    'Transportasi',
    'Hiburan',
    'Kesehatan',
    'Tagihan & Rutin',
    'Belanja',
    'Lainnya'
]

INCOME_CATEGORIES = [
    'Uang saku',
    'Gaji',
    'Bonus/Hadiah',
    'Hasil Usaha',
    'Pemasukan Lainnya'
]

CATEGORY_EMOJI = {
    # Pengeluaran
    'Elektronik': '💻',
    'Makanan/Minuman': '🍔',
    'Transportasi': '🚘',
    'Hiburan': '🎬',
    'Kesehatan': '🏥',
    'Tagihan & Rutin': '💡',
    'Belanja': '🛍️',
    'Lainnya': '📦',
    # Pemasukan
    'Uang saku': '💵',
    'Gaji': '💼',
    'Bonus/Hadiah': '🎁',
    'Hasil Usaha': '🏪',
    'Pemasukan Lainnya': '📥'
}

INCOME_CATEGORIES_LOWER = {c.lower() for c in INCOME_CATEGORIES}

EXPECTED_HEADERS = ['User ID', 'ID', 'Tanggal', 'Kategori', 'Keterangan', 'Nominal']

PENDING_TX = {}
ORGANIZED_SHEETS_CACHE = set()

HARI_INDONESIA = ['Senin', 'Selasa', 'Rabu', 'Kamis', 'Jumat', 'Sabtu', 'Minggu']
BULAN_INDONESIA = {
    1: 'Januari', 2: 'Februari', 3: 'Maret', 4: 'April',
    5: 'Mei', 6: 'Juni', 7: 'Juli', 8: 'Agustus',
    9: 'September', 10: 'Oktober', 11: 'November', 12: 'Desember'
}
BULAN_KE_ANGKA = {v.lower(): k for k, v in BULAN_INDONESIA.items()}
BULAN_SHORT_MAP = {
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'mei': 5, 'may': 5,
    'jun': 6, 'jul': 7, 'agu': 8, 'aug': 8, 'sep': 9,
    'okt': 10, 'oct': 10, 'nov': 11, 'des': 12, 'dec': 12
}

bot = telebot.TeleBot(TELEGRAM_TOKEN, threaded=False)

WIB = timezone(timedelta(hours=7))


def now_wib():
    return datetime.now(WIB).replace(tzinfo=None)


# ----------------------------------------------------
# HELPER DATA, TAB BULANAN & AUTO-TABLE GOOGLE SHEETS
# ----------------------------------------------------
def format_rp(nominal):
    return f"Rp{nominal:,.0f}".replace(",", ".")


def parse_rupiah_nominal(val):
    """
    Membersihkan format Rupiah dari Google Sheets (termasuk desimal ,00 atau .00)
    menjadi integer akurat agar Rp23.000,00 terbaca 23000 (bukan 2.300.000).
    """
    raw = str(val).strip()
    if not raw:
        return 0
    raw = re.sub(r'[,\.]\d{1,2}$', '', raw)
    digits = re.sub(r'[^\d]', '', raw)
    return int(digits) if digits else 0


def parse_transaction_input(text):
    """
    Mem-parsing input transaksi format standar: 'Keterangan Nominal'
    Contoh: 'Saku 50k', 'Autocad 18k', 'Nasi goreng 25000'.
    (Opsional: tetap mendukung tanda + jika diketik).
    """
    raw = text.strip()
    is_income = False

    if raw.startswith('+'):
        is_income = True
        raw = raw[1:].strip()

    match = re.search(r'^(.*?)\s+(\+?[0-9kK\.\,]+)$', raw)
    if not match:
        return None, None, None

    keterangan_raw = match.group(1).strip()
    raw_nominal = match.group(2).lower()

    if raw_nominal.startswith('+'):
        is_income = True
        raw_nominal = raw_nominal[1:]

    if keterangan_raw.startswith('+'):
        is_income = True
        keterangan_raw = keterangan_raw[1:].strip()

    if not keterangan_raw:
        return None, None, None

    keterangan = keterangan_raw.capitalize()

    if 'k' in raw_nominal:
        raw_nominal = raw_nominal.replace('k', '')
        try:
            nominal = int(float(raw_nominal) * 1000)
        except ValueError:
            return None, None, 'INVALID_NOMINAL'
    else:
        raw_nominal = raw_nominal.replace('.', '').replace(',', '')
        try:
            nominal = int(raw_nominal)
        except ValueError:
            return None, None, 'INVALID_NOMINAL'

    tx_type = 'income' if is_income else 'expense'
    return tx_type, keterangan, nominal


def build_category_prompt_text(keterangan, nominal, tx_type='expense', is_edit=False, queue_pos=None):
    judul_edit = " BARU" if is_edit else ""
    label_nom = "Nominal Baru" if is_edit else "Nominal"
    suffix_antrean = f" ({queue_pos[0]}/{queue_pos[1]})" if queue_pos else ""
    if tx_type == 'income':
        return (
            f"🏷️ *PILIH KATEGORI PEMASUKAN{judul_edit}{suffix_antrean}*\n"
            f"───────────────\n"
            f"📝 *Keterangan:* {keterangan}\n"
            f"💰 *{label_nom}:* {format_rp(nominal)}\n"
            f"📌 *Jenis:* 🟢 Pemasukan\n"
            f"───────────────\n"
            f"Pilih sumber pemasukan di bawah ini:"
        )
    return (
        f"🏷️ *PILIH KATEGORI TRANSAKSI{judul_edit}{suffix_antrean}*\n"
        f"───────────────\n"
        f"📝 *Keterangan:* {keterangan}\n"
        f"💰 *{label_nom}:* {format_rp(nominal)}\n"
        f"📌 *Jenis:* 🔴 Pengeluaran\n"
        f"───────────────\n"
        f"Pilih kategori di bawah ini (atau ganti ke Pemasukan):"
    )


def generate_short_id():
    chars = string.ascii_uppercase + string.digits
    length = random.choice([3, 4])
    return ''.join(random.choices(chars, k=length))


def parse_flexible_date(date_val, is_us_locale=False):
    raw = str(date_val).strip()
    if not raw:
        return None, None

    match_iso = re.match(r'^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})', raw)
    if match_iso:
        y, m, d = map(int, match_iso.groups())
        try:
            dt = datetime(y, m, d)
            return dt, dt.strftime('%Y-%m-%d')
        except ValueError:
            pass

    match_slash4 = re.match(r'^(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})', raw)
    if match_slash4:
        part1, part2, y = map(int, match_slash4.groups())
        if is_us_locale:
            m, d = (part1, part2) if part1 <= 12 else (part2, part1)
        else:
            d, m = (part1, part2) if part2 <= 12 else (part2, part1)
        try:
            dt = datetime(y, m, d)
            return dt, dt.strftime('%Y-%m-%d')
        except ValueError:
            pass

    match_slash2 = re.match(r'^(\d{1,2})[/\-](\d{1,2})[/\-](\d{2})(?:\s|$)', raw)
    if match_slash2:
        part1, part2, y2 = map(int, match_slash2.groups())
        y = 2000 + y2
        if is_us_locale:
            m, d = (part1, part2) if part1 <= 12 else (part2, part1)
        else:
            d, m = (part1, part2) if part2 <= 12 else (part2, part1)
        try:
            dt = datetime(y, m, d)
            return dt, dt.strftime('%Y-%m-%d')
        except ValueError:
            pass

    match_text = re.match(r'^(\d{1,2})[\s\-/]+([A-Za-z]+)[\s\-/,]+(\d{2,4})', raw)
    if match_text:
        d_str, m_str, y_str = match_text.groups()
        m_key = m_str.lower()[:3]
        if m_key in BULAN_SHORT_MAP:
            m = BULAN_SHORT_MAP[m_key]
            d = int(d_str)
            y = int(y_str) if len(y_str) == 4 else 2000 + int(y_str)
            try:
                dt = datetime(y, m, d)
                return dt, dt.strftime('%Y-%m-%d')
            except ValueError:
                pass

    return None, None


def get_month_tab_name(date_str=None, is_us_locale=False):
    dt, _ = parse_flexible_date(date_str, is_us_locale=is_us_locale)
    if not dt:
        dt = now_wib()
    return f"{BULAN_INDONESIA[dt.month]} {dt.year}"


def get_spreadsheet_is_us_locale(spreadsheet):
    try:
        locale_str = spreadsheet.fetch_sheet_metadata().get('properties', {}).get('locale', '')
        return locale_str.lower().startswith('en_us')
    except Exception:
        return False


def remove_native_table_if_exists(sheet):
    try:
        meta = sheet.spreadsheet.fetch_sheet_metadata()
        for s in meta.get('sheets', []):
            if s.get('properties', {}).get('sheetId') == sheet.id:
                tables = s.get('tables', [])
                if tables:
                    reqs = [{"deleteTable": {"tableId": t["tableId"]}} for t in tables]
                    sheet.spreadsheet.batch_update({"requests": reqs})
                break
    except Exception:
        pass


def clean_category_text(kat):
    if not kat:
        return 'Lainnya'
    cleaned = re.sub(r'^[^\w\s/&]+', '', str(kat)).strip()
    text = cleaned.lower()
    if 'elektronik' in text or 'software' in text:
        return 'Elektronik'
    elif 'makan' in text or 'minum' in text:
        return 'Makanan/Minuman'
    elif 'uang saku' in text or text == 'saku':
        return 'Uang saku'
    elif 'gaji' in text:
        return 'Gaji'
    elif 'bonus' in text or 'hadiah' in text:
        return 'Bonus/Hadiah'
    elif 'hasil usaha' in text or 'usaha' in text:
        return 'Hasil Usaha'
    elif 'pemasukan lainnya' in text:
        return 'Pemasukan Lainnya'
    return cleaned if cleaned else 'Lainnya'


def is_income_category(kat):
    cleaned = clean_category_text(kat).lower()
    return cleaned in INCOME_CATEGORIES_LOWER


def get_cat_emoji(kat):
    if not kat:
        return '📦'
    text = str(kat).lower()
    if 'uang saku' in text or '💵' in text:
        return '💵'
    elif 'gaji' in text or '💼' in text:
        return '💼'
    elif 'bonus' in text or 'hadiah' in text or '🎁' in text:
        return '🎁'
    elif 'hasil usaha' in text or 'usaha' in text or '🏪' in text:
        return '🏪'
    elif 'pemasukan lainnya' in text or '📥' in text:
        return '📥'
    elif 'elektronik' in text or 'software' in text or '💻' in text:
        return '💻'
    elif 'makan' in text or 'minum' in text or '🍔' in text:
        return '🍔'
    elif 'trans' in text or '🚘' in text or '🚗' in text:
        return '🚘'
    elif 'hiburan' in text or '🎬' in text:
        return '🎬'
    elif 'sehat' in text or 'kesehatan' in text or '🏥' in text:
        return '🏥'
    elif 'tagihan' in text or 'rutin' in text or '💡' in text:
        return '💡'
    elif 'belanja' in text or '🛍️' in text:
        return '🛍️'
    else:
        return '📦'


def sync_sheet_formatting(sheet):
    try:
        sheet_id = sheet.id
        records = sheet.get_all_values()
        total_rows = len(records)

        if total_rows == 0 or records[0][:6] != EXPECTED_HEADERS:
            sheet.update(
                range_name='A1:F1',
                values=[EXPECTED_HEADERS],
                value_input_option='RAW'
            )
            records = sheet.get_all_values()
            total_rows = len(records)

        existing_table_id = None
        all_table_names = set()
        cf_count = 0
        has_basic_filter = False
        has_merges = False
        is_us_locale = False

        try:
            meta = sheet.spreadsheet.fetch_sheet_metadata()
            locale_str = meta.get('properties', {}).get('locale', '')
            is_us_locale = locale_str.lower().startswith('en_us')
            for s in meta.get('sheets', []):
                for t in s.get('tables', []):
                    if t.get('name'):
                        all_table_names.add(t['name'])
                if s.get('properties', {}).get('sheetId') == sheet_id:
                    tables = s.get('tables', [])
                    if tables:
                        existing_table_id = tables[0].get('tableId')
                    cf_count = len(s.get('conditionalFormats', []))
                    has_basic_filter = 'basicFilter' in s
                    has_merges = bool(s.get('merges'))
        except Exception:
            pass

        if total_rows > 2:
            data_rows = []
            for idx, r in enumerate(records[1:]):
                padded = (list(r) + [''] * 6)[:6]
                dt, tgl_iso = parse_flexible_date(padded[2], is_us_locale=is_us_locale)
                if tgl_iso:
                    padded[2] = tgl_iso
                padded[5] = parse_rupiah_nominal(padded[5])
                sort_key = (dt if dt else datetime.max, idx)
                data_rows.append((sort_key, padded))

            sorted_data_rows = [item[1] for item in sorted(data_rows, key=lambda x: x[0])]

            needs_rewrite = False
            for orig_r, new_r in zip(records[1:], sorted_data_rows):
                orig_padded = (list(orig_r) + [''] * 6)[:6]
                if orig_padded[:5] != new_r[:5] or str(orig_padded[5]).strip() != str(new_r[5]):
                    needs_rewrite = True
                    break

            if needs_rewrite:
                sheet.update(
                    range_name=f'A2:F{total_rows}',
                    values=sorted_data_rows,
                    value_input_option='RAW'
                )
                records = [records[0]] + [
                    [str(c) for c in row] for row in sorted_data_rows
                ]

        table_end_row = max(total_rows, 2)

        base_table_name = re.sub(r'[^A-Za-z0-9_]', '_', f"Tabel_{sheet.title}_{sheet_id}")
        if not base_table_name or not base_table_name[0].isalpha():
            base_table_name = f"T_{base_table_name}"
        safe_table_name = base_table_name
        counter = 1
        while safe_table_name in all_table_names and not existing_table_id:
            safe_table_name = f"{base_table_name}_{counter}"
            counter += 1

        table_spec = {
            "name": safe_table_name,
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": 0,
                "endRowIndex": table_end_row,
                "startColumnIndex": 0,
                "endColumnIndex": 6
            },
            "columnProperties": [
                {"columnIndex": 0, "columnName": "User ID", "columnType": "TEXT"},
                {"columnIndex": 1, "columnName": "ID", "columnType": "TEXT"},
                {"columnIndex": 2, "columnName": "Tanggal", "columnType": "TEXT"},
                {"columnIndex": 3, "columnName": "Kategori", "columnType": "TEXT"},
                {"columnIndex": 4, "columnName": "Keterangan", "columnType": "TEXT"},
                {"columnIndex": 5, "columnName": "Nominal", "columnType": "CURRENCY"}
            ],
            "rowsProperties": {
                "headerColorStyle": {
                    "rgbColor": {"red": 0.05, "green": 0.45, "blue": 0.35}
                },
                "firstBandColorStyle": {
                    "rgbColor": {"red": 1.0, "green": 1.0, "blue": 1.0}
                },
                "secondBandColorStyle": {
                    "rgbColor": {"red": 1.0, "green": 1.0, "blue": 1.0}
                }
            }
        }

        requests = []

        if has_basic_filter:
            requests.append({"clearBasicFilter": {"sheetId": sheet_id}})
        if has_merges:
            requests.append({
                "unmergeCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": table_end_row,
                        "startColumnIndex": 0,
                        "endColumnIndex": 6
                    }
                }
            })

        for _ in range(cf_count):
            requests.append({
                "deleteConditionalFormatRule": {
                    "sheetId": sheet_id,
                    "index": 0
                }
            })

        if existing_table_id:
            table_spec["tableId"] = existing_table_id
            requests.append({
                "updateTable": {
                    "table": table_spec,
                    "fields": "name,range,columnProperties,rowsProperties"
                }
            })
        else:
            requests.append({
                "addTable": {
                    "table": table_spec
                }
            })

        requests.extend([
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet_id,
                        "gridProperties": {"frozenRowCount": 1}
                    },
                    "fields": "gridProperties.frozenRowCount"
                }
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": 6
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 0.05, "green": 0.45, "blue": 0.35},
                            "textFormat": {
                                "bold": True,
                                "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                                "fontSize": 11
                            },
                            "horizontalAlignment": "CENTER",
                            "verticalAlignment": "MIDDLE"
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat,horizontalAlignment,verticalAlignment)"
                }
            }
        ])

        if total_rows > 1:
            requests.append({
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": total_rows,
                        "startColumnIndex": 0,
                        "endColumnIndex": 3
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                            "textFormat": {
                                "bold": False,
                                "foregroundColor": {"red": 0.0, "green": 0.0, "blue": 0.0}
                            },
                            "horizontalAlignment": "CENTER",
                            "verticalAlignment": "MIDDLE",
                            "numberFormat": {
                                "type": "TEXT",
                                "pattern": "@"
                            },
                            "borders": {"bottom": {"style": "NONE"}}
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat(bold,foregroundColor),horizontalAlignment,verticalAlignment,numberFormat,borders.bottom)"
                }
            })

            requests.append({
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": total_rows,
                        "startColumnIndex": 3,
                        "endColumnIndex": 5
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                            "textFormat": {
                                "bold": False,
                                "foregroundColor": {"red": 0.0, "green": 0.0, "blue": 0.0}
                            },
                            "horizontalAlignment": "LEFT",
                            "verticalAlignment": "MIDDLE",
                            "borders": {"bottom": {"style": "NONE"}}
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat(bold,foregroundColor),horizontalAlignment,verticalAlignment,borders.bottom)"
                }
            })

            requests.append({
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": total_rows,
                        "startColumnIndex": 5,
                        "endColumnIndex": 6
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
                            "textFormat": {
                                "bold": False,
                                "foregroundColor": {"red": 0.0, "green": 0.0, "blue": 0.0}
                            },
                            "horizontalAlignment": "RIGHT",
                            "verticalAlignment": "MIDDLE",
                            "numberFormat": {
                                "type": "CURRENCY",
                                "pattern": '"Rp"#,##0'
                            },
                            "borders": {"bottom": {"style": "NONE"}}
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat(bold,foregroundColor),horizontalAlignment,verticalAlignment,numberFormat,borders.bottom)"
                }
            })

            for r_idx in range(1, total_rows):
                row = records[r_idx]
                if len(row) >= 4 and is_income_category(row[3]):
                    requests.append({
                        "repeatCell": {
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": r_idx,
                                "endRowIndex": r_idx + 1,
                                "startColumnIndex": 3,
                                "endColumnIndex": 6
                            },
                            "cell": {
                                "userEnteredFormat": {
                                    "textFormat": {
                                        "bold": True,
                                        "foregroundColor": {"red": 0.05, "green": 0.30, "blue": 0.72}
                                    }
                                }
                            },
                            "fields": "userEnteredFormat.textFormat(bold,foregroundColor)"
                        }
                    })

            last_row_by_date = {}
            for r_idx in range(1, total_rows):
                row = records[r_idx]
                if len(row) >= 3:
                    _, tgl_iso = parse_flexible_date(row[2], is_us_locale=is_us_locale)
                    tgl_val = tgl_iso or str(row[2]).strip()
                    if tgl_val:
                        last_row_by_date[tgl_val] = r_idx

            for r_idx in last_row_by_date.values():
                requests.append({
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": r_idx,
                            "endRowIndex": r_idx + 1,
                            "startColumnIndex": 0,
                            "endColumnIndex": 6
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "borders": {
                                    "bottom": {
                                        "style": "SOLID_MEDIUM",
                                        "color": {"red": 0.35, "green": 0.65, "blue": 0.52}
                                    }
                                }
                            }
                        },
                        "fields": "userEnteredFormat.borders.bottom"
                    }
                })

        requests.append({
            "addConditionalFormatRule": {
                "rule": {
                    "ranges": [
                        {
                            "sheetId": sheet_id,
                            "startRowIndex": 1,
                            "startColumnIndex": 0,
                            "endColumnIndex": 6
                        }
                    ],
                    "booleanRule": {
                        "condition": {
                            "type": "CUSTOM_FORMULA",
                            "values": [
                                {
                                    "userEnteredValue": '=($C2<>"")*($C2<>$C3)'
                                }
                            ]
                        },
                        "format": {
                            "backgroundColor": {"red": 0.86, "green": 0.94, "blue": 0.90}
                        }
                    }
                },
                "index": 0
            }
        })

        sheet.spreadsheet.batch_update({"requests": requests})
    except Exception as e:
        print(f"[WARNING] Gagal sync tabel/formatting sheet '{sheet.title}': {e}")
        traceback.print_exc()


def ensure_sheet_headers(ws):
    headers = ws.row_values(1)
    if not headers or headers[:6] != EXPECTED_HEADERS:
        ws.update(
            range_name='A1:F1',
            values=[EXPECTED_HEADERS],
            value_input_option='RAW'
        )
        return True
    return False


def ensure_all_tabs_have_tables(spreadsheet, force_sort=False):
    try:
        meta = spreadsheet.fetch_sheet_metadata()
        sheets_with_tables = {
            s.get('properties', {}).get('sheetId')
            for s in meta.get('sheets', [])
            if s.get('tables')
        }
        for ws in spreadsheet.worksheets():
            if force_sort or ws.id not in sheets_with_tables:
                vals = ws.get_all_values()
                if len(vals) > 1:
                    sync_sheet_formatting(ws)
    except Exception as e:
        print(f"[WARNING] Gagal memastikan tabel di semua tab: {e}")


def organize_first_sheet_safely(spreadsheet, force=False):
    ss_id = spreadsheet.id
    if not force and ss_id in ORGANIZED_SHEETS_CACHE:
        return

    try:
        worksheets = spreadsheet.worksheets()
        if not worksheets:
            return

        ws0 = worksheets[0]
        records = ws0.get_all_values()

        if len(records) <= 1:
            ensure_all_tabs_have_tables(spreadsheet, force_sort=force)
            ORGANIZED_SHEETS_CACHE.add(ss_id)
            return

        is_us_locale = get_spreadsheet_is_us_locale(spreadsheet)

        first_month_tab = None
        grouped_rows = {}
        has_mixed_months = False

        start_idx = 1
        first_row_lower = [str(c).strip().lower() for c in records[0]]
        if 'tanggal' not in first_row_lower and 'nominal' not in first_row_lower:
            start_idx = 0

        for row in records[start_idx:]:
            if not any(str(c).strip() for c in row):
                continue

            padded = (list(row) + [''] * 6)[:6]
            dt, tgl_iso = parse_flexible_date(padded[2], is_us_locale=is_us_locale)
            if tgl_iso:
                padded[2] = tgl_iso

            padded[5] = parse_rupiah_nominal(padded[5])

            if dt:
                tab_name = f"{BULAN_INDONESIA[dt.month]} {dt.year}"
            elif first_month_tab:
                tab_name = first_month_tab
            else:
                tab_name = get_month_tab_name()

            if first_month_tab is None:
                first_month_tab = tab_name

            if tab_name != first_month_tab:
                has_mixed_months = True

            grouped_rows.setdefault(tab_name, []).append(padded)

        if not first_month_tab:
            ensure_all_tabs_have_tables(spreadsheet, force_sort=force)
            ORGANIZED_SHEETS_CACHE.add(ss_id)
            return

        needs_title_rename = (ws0.title != first_month_tab)

        if not needs_title_rename and not has_mixed_months:
            ensure_all_tabs_have_tables(spreadsheet, force_sort=force)
            ORGANIZED_SHEETS_CACHE.add(ss_id)
            return

        for target_tab, rows_to_move in grouped_rows.items():
            if target_tab == first_month_tab:
                continue

            try:
                target_ws = spreadsheet.worksheet(target_tab)
            except gspread.WorksheetNotFound:
                target_ws = spreadsheet.add_worksheet(title=target_tab, rows=1000, cols=6)

            ensure_sheet_headers(target_ws)
            existing_vals = target_ws.get_all_values()
            existing_ids = {
                str(r[1]).strip()
                for r in existing_vals[1:]
                if len(r) >= 2 and str(r[1]).strip()
            }

            new_rows = []
            for r in rows_to_move:
                tx_id = str(r[1]).strip()
                if tx_id and tx_id in existing_ids:
                    continue
                new_rows.append(r)

            if new_rows:
                target_ws.append_rows(
                    new_rows,
                    value_input_option='RAW',
                    insert_data_option='INSERT_ROWS',
                    table_range='A1:F1'
                )

            sync_sheet_formatting(target_ws)

        if has_mixed_months or start_idx == 0:
            kept_rows = grouped_rows.get(first_month_tab, [])
            remove_native_table_if_exists(ws0)
            ws0.clear()
            ws0.update(
                range_name='A1',
                values=[EXPECTED_HEADERS] + kept_rows,
                value_input_option='RAW'
            )

        if needs_title_rename:
            existing_titles = {w.title for w in spreadsheet.worksheets() if w.id != ws0.id}
            if first_month_tab not in existing_titles:
                ws0.update_title(first_month_tab)

        sync_sheet_formatting(ws0)
        ensure_all_tabs_have_tables(spreadsheet, force_sort=force)
        ORGANIZED_SHEETS_CACHE.add(ss_id)
    except Exception as e:
        print(f"[WARNING] Gagal merapikan tab pertama: {e}")
        traceback.print_exc()


def get_or_create_month_worksheet(spreadsheet, month_tab_name, auto_format=True):
    organize_first_sheet_safely(spreadsheet)

    try:
        ws = spreadsheet.worksheet(month_tab_name)
    except gspread.WorksheetNotFound:
        worksheets = spreadsheet.worksheets()
        ws0 = worksheets[0]
        if len(ws0.get_all_values()) <= 1:
            ws0.update_title(month_tab_name)
            ws = ws0
        else:
            ws = spreadsheet.add_worksheet(title=month_tab_name, rows=1000, cols=6)

    created_header = ensure_sheet_headers(ws)
    if created_header and auto_format:
        sync_sheet_formatting(ws)
    return ws


# ----------------------------------------------------
# PENYIMPANAN USER PERMANEN VIA GOOGLE SHEET MASTER
# ----------------------------------------------------
def get_credentials_dict():
    """Membaca kredensial Google dari Env Variable Vercel atau file lokal."""
    cred_env = os.getenv('GOOGLE_CREDENTIALS_JSON', '').strip()
    if cred_env:
        return json.loads(cred_env)
    if os.path.exists(SERVICE_ACCOUNT_FILE):
        with open(SERVICE_ACCOUNT_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    raise FileNotFoundError("Kredensial Google tidak ditemukan di GOOGLE_CREDENTIALS_JSON maupun credentials.json.")


def get_bot_service_email():
    try:
        return get_credentials_dict().get('client_email', 'email-service-account-kamu')
    except Exception:
        return 'email-service-account-kamu'


def get_gspread_client():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive"
    ]
    cred_dict = get_credentials_dict()
    creds = ServiceAccountCredentials.from_json_keyfile_dict(cred_dict, scope)
    return gspread.authorize(creds)


def get_master_users_worksheet():
    """Membuka tab 'Users' pada Google Sheet Master milik Admin."""
    if not MASTER_USER_SHEET_ID:
        raise ValueError("MASTER_USER_SHEET_ID belum diatur di Environment Variables.")
    client = get_gspread_client()
    ss = client.open_by_key(MASTER_USER_SHEET_ID)
    try:
        return ss.worksheet('Users')
    except gspread.WorksheetNotFound:
        ws = ss.sheet1
        ws.update_title('Users')
        return ws


def load_user_data():
    """Mengambil daftar User ID -> Link Sheet secara permanen dari Google Sheet Master."""
    if MASTER_USER_SHEET_ID:
        try:
            ws = get_master_users_worksheet()
            records = ws.get_all_values()
            data = {}
            for row in records[1:]:  # Lewati baris header
                if len(row) >= 2 and str(row[0]).strip():
                    uid = str(row[0]).strip()
                    url = str(row[1]).strip()
                    updated_at = str(row[2]).strip() if len(row) >= 3 else ''
                    data[uid] = {'sheet_url': url, 'updated_at': updated_at}
            return data
        except Exception as e:
            print(f"[ERROR] Gagal memuat data user dari Google Sheet Master: {e}")
            traceback.print_exc()

    # Fallback lokal / env JSON jika MASTER_USER_SHEET_ID belum diisi
    if os.path.exists(USER_DATA_FILE):
        try:
            with open(USER_DATA_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    env_users = os.getenv('USER_SHEETS_JSON', '').strip()
    if env_users:
        try:
            return json.loads(env_users)
        except Exception:
            pass
    return {}


def save_user_data(data):
    """Menyimpan daftar User ID -> Link Sheet secara permanen ke Google Sheet Master."""
    if MASTER_USER_SHEET_ID:
        try:
            ws = get_master_users_worksheet()
            rows = [['User ID', 'Sheet URL', 'Updated At']]
            for uid, info in data.items():
                if isinstance(info, dict):
                    url = info.get('sheet_url', '')
                    updated_at = info.get('updated_at', '')
                else:
                    url = str(info)
                    updated_at = ''
                rows.append([str(uid).strip(), str(url).strip(), str(updated_at).strip()])

            ws.clear()
            ws.update(range_name='A1', values=rows, value_input_option='RAW')
            return
        except Exception as e:
            print(f"[ERROR] Gagal menyimpan data user ke Google Sheet Master: {e}")
            traceback.print_exc()

    try:
        with open(USER_DATA_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print(f"[WARNING] Gagal menyimpan user_sheets.json lokal: {e}")


def get_user_sheet_url(user_id):
    user_data = load_user_data()
    user_id_str = str(user_id).strip()
    if user_id_str in user_data:
        val = user_data[user_id_str]
        if isinstance(val, dict):
            return val.get('sheet_url')
        elif isinstance(val, str):
            return val
    return None


def is_user_connected(user_id):
    url = get_user_sheet_url(user_id)
    return bool(url and str(url).startswith('http'))


def open_user_spreadsheet(user_id):
    sheet_url_or_id = get_user_sheet_url(user_id)
    if not sheet_url_or_id:
        raise ValueError("Google Sheet belum terhubung. Silakan gunakan perintah /setsheet terlebih dahulu.")

    client = get_gspread_client()
    if str(sheet_url_or_id).startswith('http'):
        return client.open_by_url(sheet_url_or_id)
    return client.open_by_key(sheet_url_or_id)


def get_user_worksheet(user_id, date_str=None):
    spreadsheet = open_user_spreadsheet(user_id)
    target_tab = get_month_tab_name(date_str)
    return get_or_create_month_worksheet(spreadsheet, target_tab, auto_format=True)


def get_all_transactions(user_id):
    try:
        spreadsheet = open_user_spreadsheet(user_id)
        organize_first_sheet_safely(spreadsheet)
    except Exception as e:
        print(f"[ERROR] Gagal membuka spreadsheet user {user_id}: {e}")
        traceback.print_exc()
        return [], None

    is_us_locale = get_spreadsheet_is_us_locale(spreadsheet)
    data = []
    target_uid = re.sub(r'[^\d]', '', str(user_id))

    for ws in spreadsheet.worksheets():
        try:
            records = ws.get_all_values()
        except Exception as e:
            print(f"[WARNING] Gagal membaca tab '{ws.title}': {e}")
            continue

        if len(records) <= 1:
            continue

        for idx, row in enumerate(records[1:], start=2):
            if len(row) >= 6:
                raw_uid = str(row[0]).strip()
                clean_uid = re.sub(r'[^\d]', '', raw_uid)

                if not raw_uid and not str(row[4]).strip():
                    continue
                if target_uid and clean_uid and clean_uid != target_uid:
                    continue

                _, tgl_iso = parse_flexible_date(row[2], is_us_locale=is_us_locale)
                tgl_final = tgl_iso or str(row[2]).strip()
                nominal = parse_rupiah_nominal(row[5])
                kategori_str = str(row[3]).strip()

                data.append({
                    'sheet_title': ws.title,
                    'row_idx': idx,
                    'user_id': clean_uid or raw_uid,
                    'id': str(row[1]).strip(),
                    'tanggal': tgl_final,
                    'kategori': kategori_str,
                    'keterangan': str(row[4]).strip(),
                    'nominal': nominal,
                    'is_income': is_income_category(kategori_str)
                })

    return data, spreadsheet


# ----------------------------------------------------
# HELPER KEYBOARDS
# ----------------------------------------------------
def get_main_keyboard():
    keyboard = ReplyKeyboardMarkup(resize_keyboard=True)
    keyboard.row(KeyboardButton('📊 Rekap Pengeluaran'))
    keyboard.row(KeyboardButton('🗑️ Kelola Transaksi'), KeyboardButton('⚙️ Pengaturan & Bantuan'))
    return keyboard


def get_category_selection_keyboard(tx_type='expense'):
    keyboard = InlineKeyboardMarkup(row_width=2)
    if tx_type == 'income':
        keyboard.add(
            InlineKeyboardButton('🔴 Kembali ke PENGELUARAN ⬅️', callback_data='switch_to_expense')
        )
        buttons = [
            InlineKeyboardButton(text=f"{CATEGORY_EMOJI.get(cat, '📥')} {cat}", callback_data=f"saveinc_{idx}")
            for idx, cat in enumerate(INCOME_CATEGORIES)
        ]
    else:
        keyboard.add(
            InlineKeyboardButton('🟢 Catat sebagai PEMASUKAN ➡️', callback_data='switch_to_income')
        )
        buttons = [
            InlineKeyboardButton(text=f"{CATEGORY_EMOJI.get(cat, '📦')} {cat}", callback_data=f"savecat_{idx}")
            for idx, cat in enumerate(CATEGORIES)
        ]
    keyboard.add(*buttons)
    keyboard.add(InlineKeyboardButton('❌ Batal', callback_data='cancel_tx'))
    return keyboard


def is_public_http_url(url_str):
    if not url_str:
        return False
    lower = str(url_str).lower().strip()
    if not (lower.startswith('http://') or lower.startswith('https://')):
        return False
    if '127.0.0.1' in lower or 'localhost' in lower:
        return False
    return True


def get_settings_inline_keyboard(sheet_url=None, user_id=None):
    keyboard = InlineKeyboardMarkup(row_width=1)
    btn_sheet = InlineKeyboardButton('🔗 Hubungkan / Ganti Sheet', callback_data='set_sheet_guide')
    btn_guide = InlineKeyboardButton('💡 Panduan & Format Catat', callback_data='set_guide')

    if sheet_url and str(sheet_url).startswith('http'):
        btn_open_sheet = InlineKeyboardButton('📄 Buka Google Sheet Saya', url=str(sheet_url))
    else:
        btn_open_sheet = InlineKeyboardButton('📄 Buka Google Sheet Saya', callback_data='no_sheet_info')

    # Tombol masuk ke Web Dashboard (otomatis terhubung ke akun user tanpa ketik ID)
    if is_public_http_url(WEB_DASHBOARD_URL):
        dash_link = f"{WEB_DASHBOARD_URL}/u/{user_id}" if user_id else WEB_DASHBOARD_URL
        btn_dashboard = InlineKeyboardButton('⚡ Buka Web Dashboard', url=dash_link)
    else:
        btn_dashboard = InlineKeyboardButton('⚡ Buka Web Dashboard', callback_data='web_dashboard_local')

    btn_export = InlineKeyboardButton('📥 Export Data (CSV)', callback_data='set_export')
    btn_close = InlineKeyboardButton('❌ Tutup', callback_data='close_rekap')

    keyboard.add(btn_sheet, btn_guide, btn_open_sheet, btn_dashboard, btn_export, btn_close)
    return keyboard


def get_settings_back_keyboard():
    keyboard = InlineKeyboardMarkup(row_width=1)
    keyboard.add(
        InlineKeyboardButton('🔙 Kembali ke Pengaturan', callback_data='set_main'),
        InlineKeyboardButton('❌ Tutup', callback_data='close_rekap')
    )
    return keyboard


def get_rekap_inline_keyboard(active_mode=None):
    keyboard = InlineKeyboardMarkup(row_width=2)
    btn_1hari = InlineKeyboardButton(
        f"📅 1 Hari{' ✅' if active_mode == 'rekap_1hari' else ''}",
        callback_data='rekap_1hari',
    )
    btn_1minggu = InlineKeyboardButton(
        f"🗓️ 1 Minggu{' ✅' if active_mode == 'rekap_1minggu' else ''}",
        callback_data='rekap_1minggu',
    )
    btn_1bulan = InlineKeyboardButton(
        f"📆 1 Bulan{' ✅' if active_mode == 'rekap_1bulan' else ''}",
        callback_data='rekap_1bulan',
    )
    btn_semua = InlineKeyboardButton(
        f"📊 Semua{' ✅' if active_mode == 'rekap_semua' else ''}",
        callback_data='rekap_semua',
    )

    keyboard.add(btn_1hari, btn_1minggu)
    keyboard.add(btn_1bulan, btn_semua)
    keyboard.add(InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'))
    return keyboard


def send_not_connected_warning(chat_id):
    bot_email = get_bot_service_email()
    pesan = (
        '⚠️ *GOOGLE SHEET BELUM TERHUBUNG!*\n'
        '───────────────\n'
        'Kamu belum bisa mencatat transaksi karena akun kamu belum terhubung dengan Google Sheet.\n\n'
        '📌 *Cara Hubungkan Google Sheet:*\n'
        '1. Buat Google Sheet baru di Google Drive kamu.\n'
        '2. Bagikan (*Share*) Google Sheet tersebut ke email bot berikut sebagai *Editor*:\n'
        f'`{bot_email}`\n\n'
        '3. Kirim perintah ini di chat bot:\n'
        '`/setsheet LINK_GOOGLE_SHEET_KAMU`'
    )
    bot.send_message(chat_id, pesan, parse_mode='Markdown')


# ----------------------------------------------------
# KELOLA TRANSAKSI LIFETIME & DATE PICKER BUILDERS
# ----------------------------------------------------
def build_delete_month_menu(user_id):
    transactions, _ = get_all_transactions(user_id)

    if not transactions:
        return (
            '🗑️ *KELOLA TRANSAKSI*\n───────────────\nBelum ada catatan transaksi di Google Sheet kamu.',
            InlineKeyboardMarkup().add(
                InlineKeyboardButton('❌ Tutup', callback_data='close_rekap')
            ),
        )

    month_map = {}
    for tx in transactions:
        tgl_obj, _ = parse_flexible_date(tx['tanggal'])
        if tgl_obj:
            m_key = tgl_obj.strftime('%Y-%m')
        else:
            m_key = now_wib().strftime('%Y-%m')

        if m_key not in month_map:
            month_map[m_key] = {'count': 0, 'expense': 0, 'income': 0}
        month_map[m_key]['count'] += 1
        if tx['is_income']:
            month_map[m_key]['income'] += tx['nominal']
        else:
            month_map[m_key]['expense'] += tx['nominal']

    pesan = (
        '🗑️ *KELOLA TRANSAKSI - PILIH BULAN*\n'
        '───────────────\n'
        'Pilih bulan transaksi yang ingin kamu kelola:\n'
    )

    keyboard = InlineKeyboardMarkup(row_width=1)
    sorted_months = sorted(month_map.keys(), reverse=True)
    for month_key in sorted_months:
        thn, bln = month_key.split('-')
        nama_bln = BULAN_INDONESIA[int(bln)]
        count_tx = month_map[month_key]['count']
        exp_nom = month_map[month_key]['expense']
        inc_nom = month_map[month_key]['income']
        label_bln = f"📂 {nama_bln} {thn}"
        if inc_nom > 0:
            btn_text = f"{label_bln} • {count_tx} tx (+{format_rp(inc_nom)} / -{format_rp(exp_nom)})"
        else:
            btn_text = f"{label_bln} • {count_tx} tx ({format_rp(exp_nom)})"
        keyboard.add(InlineKeyboardButton(btn_text, callback_data=f"txmonth_{month_key}"))

    keyboard.add(InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'))
    return pesan, keyboard


def build_delete_date_menu_by_month(user_id, month_key):
    transactions, _ = get_all_transactions(user_id)
    date_map = {}

    for tx in transactions:
        tgl_obj, tgl_str = parse_flexible_date(tx['tanggal'])
        if not tgl_obj:
            continue

        m_key = tgl_obj.strftime('%Y-%m')
        if m_key == month_key:
            if tgl_str not in date_map:
                date_map[tgl_str] = {'count': 0, 'expense': 0, 'income': 0, 'date': tgl_obj.date()}
            date_map[tgl_str]['count'] += 1
            if tx['is_income']:
                date_map[tgl_str]['income'] += tx['nominal']
            else:
                date_map[tgl_str]['expense'] += tx['nominal']

    thn, bln = month_key.split('-')
    nama_bln = BULAN_INDONESIA[int(bln)]

    if not date_map:
        return (
            f'🗑️ *KELOLA TRANSAKSI ({nama_bln} {thn})*\n───────────────\nTidak ada transaksi di bulan ini.',
            InlineKeyboardMarkup().add(
                InlineKeyboardButton('🔙 Kembali ke Pilih Bulan', callback_data='del_back_months'),
                InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'),
            ),
        )

    now = now_wib().date()
    pesan = (
        f'🗑️ *KELOLA TRANSAKSI - {nama_bln.upper()} {thn}*\n'
        '───────────────\n'
        'Pilih tanggal transaksi yang ingin kamu buka:\n'
    )

    keyboard = InlineKeyboardMarkup(row_width=1)
    sorted_dates = sorted(date_map.keys(), reverse=True)

    for tgl_str in sorted_dates:
        tgl = date_map[tgl_str]['date']
        count_tx = date_map[tgl_str]['count']
        exp_nom = date_map[tgl_str]['expense']
        inc_nom = date_map[tgl_str]['income']

        if tgl == now:
            label_tgl = f"📅 Hari Ini ({tgl.strftime('%d/%m')})"
        elif tgl == now - timedelta(days=1):
            label_tgl = f"📅 Kemarin ({tgl.strftime('%d/%m')})"
        else:
            nama_hari = HARI_INDONESIA[tgl.weekday()]
            label_tgl = f"📅 {nama_hari}, {tgl.strftime('%d/%m')}"

        if inc_nom > 0 and exp_nom > 0:
            btn_text = f"{label_tgl} • {count_tx} tx (+{format_rp(inc_nom)} / -{format_rp(exp_nom)})"
        elif inc_nom > 0:
            btn_text = f"{label_tgl} • {count_tx} tx (+{format_rp(inc_nom)})"
        else:
            btn_text = f"{label_tgl} • {count_tx} tx ({format_rp(exp_nom)})"
        keyboard.add(InlineKeyboardButton(btn_text, callback_data=f"txdate_{tgl_str}_{month_key}"))

    keyboard.add(
        InlineKeyboardButton('🔙 Kembali ke Pilih Bulan', callback_data='del_back_months'),
        InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'),
    )
    return pesan, keyboard


def build_tx_list_by_date(user_id, target_date_str, month_key):
    transactions, _ = get_all_transactions(user_id)
    filtered = [tx for tx in transactions if tx['tanggal'] == target_date_str]

    tgl_obj, _ = parse_flexible_date(target_date_str)
    tgl_formatted = tgl_obj.strftime('%d-%m-%Y') if tgl_obj else target_date_str

    if not filtered:
        return (
            f"📝 *DAFTAR TRANSAKSI ({tgl_formatted})*\n───────────────\nTidak ada transaksi tersisa pada tanggal ini.",
            InlineKeyboardMarkup().add(
                InlineKeyboardButton('🔙 Kembali ke Pilih Tanggal', callback_data=f"txmonth_{month_key}"),
                InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'),
            ),
        )

    pesan = (
        f"📝 *DAFTAR TRANSAKSI ({tgl_formatted})*\n"
        f"───────────────\n"
        f"Klik transaksi di bawah ini untuk mengelola item spesifik:\n\n"
    )

    keyboard = InlineKeyboardMarkup(row_width=1)
    for tx in filtered:
        emoji = get_cat_emoji(tx['kategori'])
        nom_label = f"+{format_rp(tx['nominal'])}" if tx['is_income'] else format_rp(tx['nominal'])
        btn_text = f"{emoji} {tx['keterangan']} - {nom_label}"
        keyboard.add(InlineKeyboardButton(btn_text, callback_data=f"txdetail_{tx['id']}_{target_date_str}_{month_key}"))

    keyboard.add(
        InlineKeyboardButton('🔙 Kembali ke Pilih Tanggal', callback_data=f"txmonth_{month_key}"),
        InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'),
    )
    return pesan, keyboard


def build_tx_detail_view(user_id, tx_id, target_date_str, month_key):
    transactions, _ = get_all_transactions(user_id)
    tx = next((t for t in transactions if str(t['id']) == str(tx_id)), None)

    if not tx:
        return (
            "⚠️ *Transaksi Tidak Ditemukan!*",
            InlineKeyboardMarkup().add(
                InlineKeyboardButton('🔙 Kembali', callback_data=f"txdate_{target_date_str}_{month_key}")
            ),
        )

    kat_clean = clean_category_text(tx['kategori'])
    emoji = get_cat_emoji(tx['kategori'])
    jenis_label = "🟢 Pemasukan" if tx['is_income'] else "🔴 Pengeluaran"

    pesan = (
        f"🔎 *DETAIL TRANSAKSI SPESIFIK*\n"
        f"───────────────\n"
        f"🆔 *ID Transaksi:* `{tx['id']}`\n"
        f"📌 *Jenis:* {jenis_label}\n"
        f"🏷️ *Kategori:* {emoji} {kat_clean}\n"
        f"📝 *Keterangan:* {tx['keterangan']}\n"
        f"💰 *Nominal:* {format_rp(tx['nominal'])}\n"
        f"📅 *Tanggal:* {tx['tanggal']}\n"
        f"───────────────\n"
        f"Pilih tindakan yang ingin kamu lakukan:"
    )

    keyboard = InlineKeyboardMarkup(row_width=2)
    btn_ubah_item = InlineKeyboardButton('✏️ Ubah Item/Harga', callback_data=f"actedit_{tx_id}_{target_date_str}_{month_key}")
    btn_ubah_tgl = InlineKeyboardButton('📅 Ubah Tanggal', callback_data=f"actdate_{tx_id}_{target_date_str}_{month_key}")
    btn_hapus = InlineKeyboardButton('🗑️ Hapus Transaksi', callback_data=f"actdel_{tx_id}_{target_date_str}_{month_key}")

    keyboard.add(btn_ubah_item, btn_ubah_tgl)
    keyboard.add(btn_hapus)
    keyboard.add(InlineKeyboardButton('🔙 Kembali ke Daftar Transaksi', callback_data=f"txdate_{target_date_str}_{month_key}"))
    keyboard.add(InlineKeyboardButton('❌ Tutup', callback_data='close_rekap'))
    return pesan, keyboard


def build_date_picker_view(user_id, tx_id, orig_date_str, view_ym=None):
    transactions, _ = get_all_transactions(user_id)
    tx = next((t for t in transactions if str(t['id']) == str(tx_id)), None)

    if not tx:
        orig_month = orig_date_str[:7]
        return (
            "⚠️ *Transaksi Tidak Ditemukan!*",
            InlineKeyboardMarkup().add(
                InlineKeyboardButton('🔙 Kembali', callback_data=f"txdate_{orig_date_str}_{orig_month}")
            ),
        )

    if not view_ym:
        view_ym = tx['tanggal'][:7]

    year, month = map(int, view_ym.split('-'))
    nama_bulan = BULAN_INDONESIA[month]

    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    prev_ym = f"{prev_year:04d}-{prev_month:02d}"
    next_ym = f"{next_year:04d}-{next_month:02d}"

    pesan = (
        f"📅 *PILIH TANGGAL BARU*\n"
        f"───────────────\n"
        f"📝 *Item:* {tx['keterangan']} ({format_rp(tx['nominal'])})\n"
        f"📌 *Tanggal Saat Ini:* `{tx['tanggal']}`\n"
        f"───────────────\n"
        f"Silakan ketuk tanggal baru pada kalender di bawah:"
    )

    keyboard = InlineKeyboardMarkup(row_width=7)

    keyboard.row(
        InlineKeyboardButton('◀️', callback_data=f"calnav_{tx_id}_{orig_date_str}_{prev_ym}"),
        InlineKeyboardButton(f"📆 {nama_bulan} {year}", callback_data='cal_ignore'),
        InlineKeyboardButton('▶️', callback_data=f"calnav_{tx_id}_{orig_date_str}_{next_ym}"),
    )

    hari_header = ['Sen', 'Sel', 'Rab', 'Kam', 'Jum', 'Sab', 'Min']
    keyboard.row(*[InlineKeyboardButton(h, callback_data='cal_ignore') for h in hari_header])

    cal_matrix = calendar.monthcalendar(year, month)
    today_str = now_wib().strftime('%Y-%m-%d')

    for week in cal_matrix:
        row_btns = []
        for day in week:
            if day == 0:
                row_btns.append(InlineKeyboardButton(' ', callback_data='cal_ignore'))
            else:
                date_val = f"{year:04d}-{month:02d}-{day:02d}"
                if date_val == tx['tanggal']:
                    label = f"[{day}]"
                elif date_val == today_str:
                    label = f"•{day}•"
                else:
                    label = str(day)
                row_btns.append(
                    InlineKeyboardButton(label, callback_data=f"setdate_{tx_id}_{date_val}")
                )
        keyboard.row(*row_btns)

    yesterday_str = (now_wib() - timedelta(days=1)).strftime('%Y-%m-%d')
    keyboard.row(
        InlineKeyboardButton('📍 Hari Ini', callback_data=f"setdate_{tx_id}_{today_str}"),
        InlineKeyboardButton('⏪ Kemarin', callback_data=f"setdate_{tx_id}_{yesterday_str}"),
    )

    orig_month = orig_date_str[:7]
    keyboard.row(
        InlineKeyboardButton('🔙 Batal / Kembali ke Detail', callback_data=f"txdetail_{tx_id}_{orig_date_str}_{orig_month}")
    )

    return pesan, keyboard


def process_edit_transaction_step(message, tx_id, target_date_str, month_key):
    chat_id = message.chat.id
    text = message.text.strip() if message.text else ""
    tx_type, keterangan, nominal = parse_transaction_input(text)

    if not tx_type:
        bot.reply_to(
            message,
            '⚠️ *Format Salah!*\nGunakan format: `Keterangan Nominal`\n\n*Contoh:* `Autocad 18k` atau `Saku 50k`',
            parse_mode='Markdown',
        )
        return

    if nominal == 'INVALID_NOMINAL':
        bot.reply_to(message, '❌ Nominal tidak valid.')
        return

    PENDING_TX[chat_id] = {
        'keterangan': keterangan,
        'nominal': nominal,
        'tx_type': tx_type,
        'edit_tx_id': tx_id
    }

    pesan = build_category_prompt_text(keterangan, nominal, tx_type=tx_type, is_edit=True)
    bot.reply_to(message, pesan, parse_mode='Markdown', reply_markup=get_category_selection_keyboard(tx_type))


# ----------------------------------------------------
# 2. HANDLER COMMAND /start, PENGATURAN & ADMIN
# ----------------------------------------------------
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    chat_id = message.chat.id
    bot_email = get_bot_service_email()

    if is_user_connected(chat_id):
        try:
            spreadsheet = open_user_spreadsheet(chat_id)
            organize_first_sheet_safely(spreadsheet, force=True)
        except Exception:
            pass

        text = (
            f'👋 *Selamat datang kembali di BOT DUITH!*\n'
            f'───────────────\n'
            f'🟢 *Status:* Terhubung (Google Sheet Ready)\n\n'
            f'💡 *Cara Catat Transaksi:*\n'
            f'Ketik langsung: `Keterangan Nominal`\n'
            f'• _Autocad 18k_\n'
            f'• _Makan siang 25k_\n'
            f'• _Saku 50k_\n\n'
            f'Pilih kategori pengeluaran, atau ketuk tombol *🟢 Catat sebagai PEMASUKAN ➡️* di bagian atas!'
        )
    else:
        text = (
            f'👋 *Selamat datang di BOT DUITH!*\n'
            f'───────────────\n'
            f'🔴 *Status:* Belum Terhubung ke Google Sheet\n\n'
            f'⚙️ *Langkah Awal Setup:*\n'
            f'1. Buat Google Sheet baru di Google Drive kamu.\n'
            f'2. Bagikan (*Share*) Google Sheet ke email bot berikut sebagai *Editor*:\n'
            f'   `{bot_email}`\n'
            f'3. Hubungkan dengan mengirim perintah ini:\n'
            f'   `/setsheet LINK_GOOGLE_SHEET_KAMU`'
        )

    bot.reply_to(
        message, text, parse_mode='Markdown', reply_markup=get_main_keyboard()
    )


@bot.message_handler(commands=['setsheet'])
def handle_setsheet(message):
    chat_id = str(message.chat.id)
    args = message.text.replace('/setsheet', '').strip()

    if not args or not args.startswith('http'):
        bot.reply_to(
            message,
            '⚠️ *Format Salah!*\nGunakan format: `/setsheet LINK_GOOGLE_SHEET_KAMU`',
            parse_mode='Markdown'
        )
        return

    user_data = load_user_data()
    user_data[chat_id] = {'sheet_url': args, 'updated_at': now_wib().strftime('%Y-%m-%d %H:%M:%S')}
    save_user_data(user_data)

    try:
        spreadsheet = open_user_spreadsheet(chat_id)
        ORGANIZED_SHEETS_CACHE.discard(spreadsheet.id)
        organize_first_sheet_safely(spreadsheet, force=True)
    except Exception:
        pass

    bot.reply_to(
        message,
        '✅ *Google Sheet Berhasil Terhubung!*\n\nSemua transaksi pengeluaran & pemasukan kamu akan otomatis tersimpan, terkonversi menjadi tabel, dan terpisah rapi per bulan di spreadsheet tersebut.',
        parse_mode='Markdown'
    )


@bot.message_handler(commands=['settings'])
@bot.message_handler(func=lambda msg: msg.text in ['⚙️ Pengaturan & Bantuan', '⚙️ Bantuan', '⚙️ Pengaturan'])
def show_settings_menu(message):
    chat_id = str(message.chat.id)
    sheet_url = get_user_sheet_url(chat_id)

    pesan = (
        '⚙️ *PENGATURAN & BANTUAN*\n'
        '───────────────\n'
        'Pilih opsi menu pengaturan di bawah ini:'
    )
    bot.reply_to(
        message,
        pesan,
        parse_mode='Markdown',
        reply_markup=get_settings_inline_keyboard(sheet_url, user_id=chat_id)
    )


@bot.message_handler(commands=['hapus', 'undo'])
@bot.message_handler(func=lambda msg: msg.text == '🗑️ Kelola Transaksi')
def show_delete_menu(message):
    chat_id = message.chat.id
    if not is_user_connected(chat_id):
        send_not_connected_warning(chat_id)
        return

    pesan, keyboard = build_delete_month_menu(chat_id)
    bot.reply_to(message, pesan, parse_mode='Markdown', reply_markup=keyboard)


# FITUR ADMIN RAHASIA (/faclesz & /syncall)
@bot.message_handler(commands=['faclesz'])
def handle_faclesz_command(message):
    send_admin_dashboard(message)


@bot.message_handler(commands=['syncall'])
def handle_sync_all_users(message):
    user_data = load_user_data()
    berhasil = 0
    gagal = 0
    for uid in user_data.keys():
        try:
            ss = open_user_spreadsheet(uid)
            ORGANIZED_SHEETS_CACHE.discard(ss.id)
            organize_first_sheet_safely(ss, force=True)
            berhasil += 1
        except Exception as e:
            print(f"[WARNING] Gagal sync user {uid}: {e}")
            gagal += 1

    bot.reply_to(
        message,
        f"🔄 *SINKRONISASI SEMUA USER SELESAI*\n───────────────\n✅ Berhasil: {berhasil} sheet\n⚠️ Gagal: {gagal} sheet",
        parse_mode='Markdown'
    )


def send_admin_dashboard(message):
    user_data = load_user_data()
    total_users = len(user_data)

    pesan_admin = (
        "👑 *DASHBOARD UTAMA ADMIN*\n"
        "───────────────\n"
        f"👥 *Total User Terhubung Sheet:* {total_users} orang\n"
        "───────────────\n"
        "🟢 Status Bot & Google Sheets API: Operational\n"
        "💡 Ketik `/syncall` untuk merapikan tabel & tab bulan seluruh user."
    )
    bot.reply_to(message, pesan_admin, parse_mode='Markdown')


# ----------------------------------------------------
# 3. HANDLER REKAP PENGELUARAN & PEMASUKAN
# ----------------------------------------------------
@bot.message_handler(commands=['rekap'])
@bot.message_handler(func=lambda msg: msg.text == '📊 Rekap Pengeluaran')
def choose_rekap_period(message):
    chat_id = message.chat.id
    if not is_user_connected(chat_id):
        send_not_connected_warning(chat_id)
        return

    text = (
        '📊 *DASHBOARD REKAP KEUANGAN*\n'
        '───────────────\n'
        'Pilih periode rekap melalui tombol di bawah ini:'
    )
    bot.reply_to(
        message,
        text,
        parse_mode='Markdown',
        reply_markup=get_rekap_inline_keyboard(),
    )


# ----------------------------------------------------
# 4. HANDLER CALLBACK INLINE
# ----------------------------------------------------
@bot.callback_query_handler(func=lambda call: True)
def process_all_callbacks(call):
    chat_id = call.message.chat.id

    if call.data == 'cal_ignore':
        bot.answer_callback_query(call.id)
        return

    if call.data == 'close_rekap':
        try:
            bot.delete_message(chat_id=chat_id, message_id=call.message.message_id)
        except ApiTelegramException:
            pass
        bot.answer_callback_query(call.id)
        return

    if call.data == 'no_sheet_info':
        bot.answer_callback_query(
            call.id,
            "⚠️ Kamu belum menghubungkan Google Sheet pribadi! Gunakan menu 'Hubungkan / Ganti Sheet'.",
            show_alert=True
        )
        return

    if call.data == 'web_dashboard_local':
        local_url = f"{WEB_DASHBOARD_URL}/u/{chat_id}"
        pesan = (
            '⚡ *WEB DASHBOARD (MODE LOKAL)*\n'
            '───────────────\n'
            'Web Dashboard saat ini berjalan di server lokal. Buka tautan berikut di browser kamu:\n'
            f'`{local_url}`\n\n'
            '💡 *Catatan:* Jika sudah di-hosting online (HTTPS), tombol ini otomatis menjadi link klik langsung.'
        )
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_settings_back_keyboard()
        )
        bot.answer_callback_query(call.id)
        return

    # --- SWITCH MODE PENGELUARAN <-> PEMASUKAN ---
    if call.data in ['switch_to_income', 'switch_to_expense']:
        tx_data = PENDING_TX.get(chat_id)
        if not tx_data:
            bot.answer_callback_query(call.id, "⚠️ Sesi transaksi kadaluarsa. Silakan ketik ulang transaksi.")
            return

        new_type = 'income' if call.data == 'switch_to_income' else 'expense'
        tx_data['tx_type'] = new_type
        is_edit = bool(tx_data.get('edit_tx_id'))
        queue = tx_data.get('queue')
        queue_pos = (tx_data['queue_idx'] + 1, len(queue)) if queue and len(queue) > 1 else None

        pesan = build_category_prompt_text(
            tx_data['keterangan'],
            tx_data['nominal'],
            tx_type=new_type,
            is_edit=is_edit,
            queue_pos=queue_pos
        )
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_category_selection_keyboard(new_type)
        )
        bot.answer_callback_query(
            call.id,
            "🟢 Mode Pemasukan" if new_type == 'income' else "🔴 Mode Pengeluaran"
        )
        return

    # --- PROCESS SAVE CATEGORY INTERAKTIF ---
    if call.data.startswith('savecat_') or call.data.startswith('saveinc_'):
        is_inc_choice = call.data.startswith('saveinc_')
        if is_inc_choice:
            cat_idx = int(call.data.replace('saveinc_', ''))
            kategori_pilihan = INCOME_CATEGORIES[cat_idx]
        else:
            cat_idx = int(call.data.replace('savecat_', ''))
            kategori_pilihan = CATEGORIES[cat_idx]

        tx_data = PENDING_TX.get(chat_id)
        if not tx_data:
            bot.answer_callback_query(call.id, "⚠️ Sesi transaksi kadaluarsa. Silakan ketik ulang transaksi.")
            return

        keterangan = tx_data['keterangan']
        nominal = tx_data['nominal']
        edit_tx_id = tx_data.get('edit_tx_id')
        queue = tx_data.get('queue')

        try:
            today_str = now_wib().strftime('%Y-%m-%d')

            if edit_tx_id:
                PENDING_TX.pop(chat_id, None)
                transactions, spreadsheet = get_all_transactions(chat_id)
                tx = next((t for t in transactions if str(t['id']) == str(edit_tx_id)), None)
                if tx and spreadsheet:
                    sheet = spreadsheet.worksheet(tx['sheet_title'])
                    row_idx = tx['row_idx']
                    original_date = tx['tanggal']

                    spreadsheet.values_update(
                        f"'{tx['sheet_title']}'!C{row_idx}:F{row_idx}",
                        params={'valueInputOption': 'RAW'},
                        body={'values': [[original_date, kategori_pilihan, keterangan, nominal]]}
                    )
                    display_date = original_date
                    sync_sheet_formatting(sheet)
                else:
                    display_date = today_str
            else:
                sheet = get_user_worksheet(chat_id, today_str)
                new_id = generate_short_id()
                sheet.append_row(
                    [str(chat_id), new_id, today_str, kategori_pilihan, keterangan, nominal],
                    value_input_option='RAW',
                    insert_data_option='INSERT_ROWS',
                    table_range='A1:F1'
                )
                display_date = today_str
                sync_sheet_formatting(sheet)

                if queue and len(queue) > 1:
                    tx_data.setdefault('saved_items', []).append({
                        'kategori': kategori_pilihan,
                        'keterangan': keterangan,
                        'nominal': nominal,
                        'is_income': is_inc_choice
                    })
                    next_idx = tx_data['queue_idx'] + 1
                    if next_idx < len(queue):
                        next_item = queue[next_idx]
                        tx_data['queue_idx'] = next_idx
                        tx_data['keterangan'] = next_item['keterangan']
                        tx_data['nominal'] = next_item['nominal']
                        tx_data['tx_type'] = next_item['tx_type']

                        pesan_next = build_category_prompt_text(
                            next_item['keterangan'],
                            next_item['nominal'],
                            tx_type=next_item['tx_type'],
                            is_edit=False,
                            queue_pos=(next_idx + 1, len(queue))
                        )
                        bot.edit_message_text(
                            pesan_next,
                            chat_id=chat_id,
                            message_id=call.message.message_id,
                            parse_mode='Markdown',
                            reply_markup=get_category_selection_keyboard(next_item['tx_type'])
                        )
                        bot.answer_callback_query(call.id, f"✅ Item {next_idx}/{len(queue)} tersimpan!")
                        return

                    saved_list = tx_data['saved_items']
                    PENDING_TX.pop(chat_id, None)

                    rincian_lines = []
                    for item in saved_list:
                        em = get_cat_emoji(item['kategori'])
                        tanda = "+" if item['is_income'] else "-"
                        rincian_lines.append(
                            f"• {em} {item['keterangan']} ({item['kategori']}): *{tanda}{format_rp(item['nominal'])}*"
                        )

                    pesan_multi = (
                        f"✅ *{len(saved_list)} Transaksi Berhasil Dicatat!*\n"
                        f"───────────────\n"
                        + "\n".join(rincian_lines) +
                        f"\n───────────────\n"
                        f"📅 *Tanggal:* {display_date}"
                    )
                    bot.edit_message_text(
                        pesan_multi,
                        chat_id=chat_id,
                        message_id=call.message.message_id,
                        parse_mode='Markdown'
                    )
                    bot.answer_callback_query(call.id, "✅ Semua tersimpan di Google Sheet!")
                    return

                PENDING_TX.pop(chat_id, None)

            emoji = get_cat_emoji(kategori_pilihan)
            label_jenis = "Pemasukan" if is_inc_choice else "Pengeluaran"
            pesan_sukses = (
                f'✅ *{label_jenis} Berhasil {"Diubah" if edit_tx_id else "Dicatat"}!*\n'
                f'───────────────\n'
                f'🏷️ *Kategori:* {emoji} {kategori_pilihan}\n'
                f'📝 *Keterangan:* {keterangan}\n'
                f'💰 *Nominal:* {format_rp(nominal)}\n'
                f'📅 *Tanggal:* {display_date}'
            )

            bot.edit_message_text(
                pesan_sukses,
                chat_id=chat_id,
                message_id=call.message.message_id,
                parse_mode='Markdown'
            )
            bot.answer_callback_query(call.id, "✅ Tersimpan di Google Sheet!")
        except Exception as e:
            PENDING_TX.pop(chat_id, None)
            bot.edit_message_text(
                f'❌ Gagal menyimpan data.\nError: `{e}`',
                chat_id=chat_id,
                message_id=call.message.message_id,
                parse_mode='Markdown'
            )
        return

    if call.data == 'cancel_tx':
        PENDING_TX.pop(chat_id, None)
        bot.edit_message_text(
            '❌ *Pencatatan dibatalkan.*',
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown'
        )
        bot.answer_callback_query(call.id)
        return

    # --- PENGATURAN SUBMENUS ---
    if call.data == 'set_main':
        sheet_url = get_user_sheet_url(chat_id)
        pesan = (
            '⚙️ *PENGATURAN & BANTUAN*\n'
            '───────────────\n'
            'Pilih opsi menu pengaturan di bawah ini:'
        )
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_settings_inline_keyboard(sheet_url, user_id=chat_id)
        )
        bot.answer_callback_query(call.id)
        return

    if call.data == 'set_sheet_guide':
        bot_email = get_bot_service_email()
        pesan = (
            '🔗 *CARA HUBUNGKAN GOOGLE SHEET*\n'
            '───────────────\n'
            '1. Buat Google Sheet baru di Google Drive kamu.\n'
            '2. Bagikan (Share) Google Sheet ke email bot:\n'
            f'`{bot_email}`\n'
            '   *(Beri akses sebagai Editor)*\n\n'
            '3. Kirim perintah ini di chat:\n'
            '`/setsheet LINK_GOOGLE_SHEET_KAMU`'
        )
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_settings_back_keyboard()
        )
        bot.answer_callback_query(call.id)
        return

    if call.data == 'set_guide':
        pesan = (
            '💡 *PANDUAN & FORMAT CATAT*\n'
            '───────────────\n'
            'Kamu bisa mencatat pengeluaran & pemasukan dengan format yang sama persis.\n\n'
            '📌 *Format Input:*\n'
            '`Keterangan Nominal`\n\n'
            '📝 *Contoh Input:*\n'
            '• `Autocad 18k`\n'
            '• `Nasi Goreng Spesial 26k`\n'
            '• `Saku 50k`\n'
            '• `Gaji bulanan 3000000`\n\n'
            '📌 *Input Banyak Sekaligus (Tekan Enter):*\n'
            '`Ayam geprek 50k`\n'
            '`Sangu 20k`\n\n'
            '💡 *Cara Pilih Pemasukan:* Setelah kirim pesan, cukup tekan tombol *🟢 Catat sebagai PEMASUKAN ➡️* di bagian atas pilihan kategori.'
        )
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_settings_back_keyboard()
        )
        bot.answer_callback_query(call.id)
        return

    if call.data == 'set_export':
        if not is_user_connected(chat_id):
            bot.answer_callback_query(call.id, "⚠️ Google Sheet belum terhubung!", show_alert=True)
            return

        bot.answer_callback_query(call.id, "⏳ Menyiapkan file export...")
        transactions, _ = get_all_transactions(chat_id)

        if not transactions:
            bot.send_message(
                chat_id,
                '⚠️ *Belum Ada Data!*\nKamu belum memiliki riwayat transaksi di Google Sheet untuk di-export.',
                parse_mode='Markdown'
            )
            return

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['User ID', 'ID Transaksi', 'Tanggal', 'Jenis', 'Kategori', 'Keterangan', 'Nominal (Rp)'])
        for tx in transactions:
            kat_clean = clean_category_text(tx['kategori'])
            jenis_str = 'Pemasukan' if tx['is_income'] else 'Pengeluaran'
            writer.writerow([tx['user_id'], tx['id'], tx['tanggal'], jenis_str, kat_clean, tx['keterangan'], tx['nominal']])

        csv_bytes = io.BytesIO(output.getvalue().encode('utf-8'))
        csv_bytes.name = f"Laporan_Keuangan_{now_wib().strftime('%Y%m%d')}.csv"

        bot.send_document(
            chat_id,
            csv_bytes,
            caption="📥 *EXPORT DATA TRANSAKSI SUCCESS*\n\nBerikut adalah seluruh laporan transaksi keuangan kamu dari Google Sheet.",
            parse_mode='Markdown'
        )
        return

    # --- KELOLA TRANSAKSI CALLBACKS ---
    if call.data == 'del_back_months':
        pesan, keyboard = build_delete_month_menu(chat_id)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith('txmonth_'):
        month_key = call.data.replace('txmonth_', '')
        pesan, keyboard = build_delete_date_menu_by_month(chat_id, month_key)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith('txdate_'):
        parts = call.data.split('_')
        target_date_str = parts[1]
        month_key = parts[2]
        pesan, keyboard = build_tx_list_by_date(chat_id, target_date_str, month_key)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith('txdetail_'):
        parts = call.data.split('_')
        tx_id = parts[1]
        target_date_str = parts[2]
        month_key = parts[3]
        pesan, keyboard = build_tx_detail_view(chat_id, tx_id, target_date_str, month_key)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith('actdel_'):
        parts = call.data.split('_')
        tx_id = parts[1]
        target_date_str = parts[2]
        month_key = parts[3]

        transactions, spreadsheet = get_all_transactions(chat_id)
        tx = next((t for t in transactions if str(t['id']) == str(tx_id)), None)

        if tx and spreadsheet:
            sheet = spreadsheet.worksheet(tx['sheet_title'])
            sheet.delete_rows(tx['row_idx'])
            sync_sheet_formatting(sheet)
            bot.answer_callback_query(call.id, f'✅ Transaksi "{tx["keterangan"]}" berhasil dihapus!')
        else:
            bot.answer_callback_query(call.id, '⚠️ Transaksi tidak ditemukan.')

        pesan, keyboard = build_tx_list_by_date(chat_id, target_date_str, month_key)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        return

    if call.data.startswith('actedit_'):
        parts = call.data.split('_')
        tx_id = parts[1]
        target_date_str = parts[2]
        month_key = parts[3]

        bot.answer_callback_query(call.id)
        msg = bot.send_message(
            chat_id,
            '✏️ *UBAH ITEM / HARGA TRANSAKSI*\n───────────────\nKetik keterangan dan nominal baru:\n\n*Contoh:* `Autocad 18k` atau `Saku 50k`',
            parse_mode='Markdown',
        )
        bot.register_next_step_handler(
            msg, process_edit_transaction_step, tx_id, target_date_str, month_key
        )
        return

    # --- DATE PICKER INLINE BUTTONS ---
    if call.data.startswith('actdate_'):
        parts = call.data.split('_')
        tx_id = parts[1]
        target_date_str = parts[2]

        pesan, keyboard = build_date_picker_view(chat_id, tx_id, target_date_str)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith('calnav_'):
        parts = call.data.split('_')
        tx_id = parts[1]
        orig_date_str = parts[2]
        view_ym = parts[3]

        pesan, keyboard = build_date_picker_view(chat_id, tx_id, orig_date_str, view_ym=view_ym)
        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=keyboard,
        )
        bot.answer_callback_query(call.id)
        return

    if call.data.startswith('setdate_'):
        parts = call.data.split('_')
        tx_id = parts[1]
        new_date_str = parts[2]

        try:
            transactions, spreadsheet = get_all_transactions(chat_id)
            tx = next((t for t in transactions if str(t['id']) == str(tx_id)), None)

            if not tx or not spreadsheet:
                bot.answer_callback_query(call.id, '⚠️ Transaksi tidak ditemukan.', show_alert=True)
                return

            old_date = tx['tanggal']
            old_sheet = spreadsheet.worksheet(tx['sheet_title'])
            target_tab_name = get_month_tab_name(new_date_str)

            if tx['sheet_title'] == target_tab_name:
                spreadsheet.values_update(
                    f"'{tx['sheet_title']}'!C{tx['row_idx']}",
                    params={'valueInputOption': 'RAW'},
                    body={'values': [[new_date_str]]}
                )
                sync_sheet_formatting(old_sheet)
            else:
                target_sheet = get_or_create_month_worksheet(spreadsheet, target_tab_name, auto_format=False)
                target_sheet.append_row(
                    [tx['user_id'], tx['id'], new_date_str, tx['kategori'], tx['keterangan'], tx['nominal']],
                    value_input_option='RAW',
                    insert_data_option='INSERT_ROWS',
                    table_range='A1:F1'
                )
                old_sheet.delete_rows(tx['row_idx'])
                sync_sheet_formatting(old_sheet)
                sync_sheet_formatting(target_sheet)

            ORGANIZED_SHEETS_CACHE.discard(spreadsheet.id)
            organize_first_sheet_safely(spreadsheet, force=True)

            new_month_key = new_date_str[:7]
            emoji = get_cat_emoji(tx['kategori'])
            kat_clean = clean_category_text(tx['kategori'])

            pesan_sukses = (
                f"✅ *Tanggal Transaksi Berhasil Diubah!*\n"
                f"───────────────\n"
                f"🆔 *ID Transaksi:* `{tx['id']}`\n"
                f"🏷️ *Kategori:* {emoji} {kat_clean}\n"
                f"📝 *Keterangan:* {tx['keterangan']}\n"
                f"💰 *Nominal:* {format_rp(tx['nominal'])}\n"
                f"📅 *Tanggal Lama:* `{old_date}`\n"
                f"📅 *Tanggal Baru:* `{new_date_str}`\n"
                f"📑 *Tab Sheet:* `{target_tab_name}`"
            )

            keyboard = InlineKeyboardMarkup(row_width=1)
            keyboard.add(
                InlineKeyboardButton(f'📂 Lihat Daftar ({new_date_str})', callback_data=f"txdate_{new_date_str}_{new_month_key}"),
                InlineKeyboardButton('❌ Tutup', callback_data='close_rekap')
            )

            bot.edit_message_text(
                pesan_sukses,
                chat_id=chat_id,
                message_id=call.message.message_id,
                parse_mode='Markdown',
                reply_markup=keyboard,
            )
            bot.answer_callback_query(call.id, f"✅ Tanggal diubah ke {new_date_str}!")
        except Exception as e:
            bot.answer_callback_query(call.id, f"❌ Gagal mengubah tanggal: {e}", show_alert=True)
        return

    # --- REKAP CALLBACKS ---
    if call.data.startswith('rekap_'):
        mode = call.data
        now = now_wib()
        today_date = now.date()
        today_str = today_date.strftime('%Y-%m-%d')

        transactions, _ = get_all_transactions(chat_id)

        if mode == 'rekap_1hari':
            rows = [t for t in transactions if t['tanggal'] == today_str]
            total_pemasukan = sum(r['nominal'] for r in rows if r['is_income'])
            total_pengeluaran = sum(r['nominal'] for r in rows if not r['is_income'])
            selisih = total_pemasukan - total_pengeluaran
            count_transaksi = len(rows)

            pesan = f'📅 *REKAP HARI INI ({now.strftime("%d-%m-%Y")})*\n───────────────\n'
            if rows:
                detail_items = []
                for tx in rows:
                    emoji = get_cat_emoji(tx['kategori'])
                    nom_str = f"+{format_rp(tx['nominal'])}" if tx['is_income'] else format_rp(tx['nominal'])
                    detail_items.append(f'• {emoji} {tx["keterangan"]}: *{nom_str}*')
                pesan += '\n'.join(detail_items) + '\n───────────────\n'
            else:
                pesan += 'Belum ada transaksi hari ini.\n───────────────\n'

            if total_pemasukan > 0:
                selisih_str = f"+{format_rp(selisih)}" if selisih >= 0 else f"-{format_rp(abs(selisih))}"
                pesan += (
                    f'🟢 *Pemasukan:* {format_rp(total_pemasukan)}\n'
                    f'🔴 *Pengeluaran:* {format_rp(total_pengeluaran)}\n'
                    f'💰 *Selisih:* {selisih_str}\n'
                    f'📝 *Jumlah Transaksi:* {count_transaksi} kali'
                )
            else:
                pesan += f'🔴 *Total Pengeluaran:* {format_rp(total_pengeluaran)}\n📝 *Jumlah Transaksi:* {count_transaksi} kali'

        elif mode == 'rekap_1minggu':
            one_week_ago = today_date - timedelta(days=6)
            db_results = {}
            total_pemasukan = 0
            total_pengeluaran = 0
            count_transaksi = 0

            for tx in transactions:
                tgl_dt, _ = parse_flexible_date(tx['tanggal'])
                if not tgl_dt:
                    continue
                tgl_obj = tgl_dt.date()

                if tgl_obj >= one_week_ago:
                    if tgl_obj not in db_results:
                        db_results[tgl_obj] = {'expense': 0, 'income': 0, 'count': 0}
                    if tx['is_income']:
                        db_results[tgl_obj]['income'] += tx['nominal']
                    else:
                        db_results[tgl_obj]['expense'] += tx['nominal']
                    db_results[tgl_obj]['count'] += 1

            pesan = '🗓️ *REKAP 1 MINGGU (7 Hari Terakhir)*\n───────────────\n'
            for i in range(7):
                d = one_week_ago + timedelta(days=i)
                nama_hari = HARI_INDONESIA[d.weekday()]
                tgl_fmt = d.strftime('%d/%m')
                res = db_results.get(d, {'expense': 0, 'income': 0, 'count': 0})
                exp, inc, cnt = res['expense'], res['income'], res['count']
                total_pengeluaran += exp
                total_pemasukan += inc
                count_transaksi += cnt

                if cnt > 0:
                    if inc > 0 and exp > 0:
                        pesan += f'• *{nama_hari} ({tgl_fmt})*: +{format_rp(inc)} | -{format_rp(exp)} _({cnt} tx)_\n'
                    elif inc > 0:
                        pesan += f'• *{nama_hari} ({tgl_fmt})*: +{format_rp(inc)} _({cnt} tx)_\n'
                    else:
                        pesan += f'• *{nama_hari} ({tgl_fmt})*: {format_rp(exp)} _({cnt} tx)_\n'
                else:
                    pesan += f'• *{nama_hari} ({tgl_fmt})*: Rp0\n'

            selisih = total_pemasukan - total_pengeluaran
            selisih_str = f"+{format_rp(selisih)}" if selisih >= 0 else f"-{format_rp(abs(selisih))}"
            pesan += '───────────────\n'
            if total_pemasukan > 0:
                pesan += (
                    f'🟢 *Pemasukan 1 Minggu:* {format_rp(total_pemasukan)}\n'
                    f'🔴 *Pengeluaran 1 Minggu:* {format_rp(total_pengeluaran)}\n'
                    f'💰 *Selisih:* {selisih_str}\n'
                    f'📝 *Total Transaksi:* {count_transaksi} kali'
                )
            else:
                pesan += f'🔴 *Total Pengeluaran:* {format_rp(total_pengeluaran)}\n📝 *Total Transaksi:* {count_transaksi} kali'

        elif mode == 'rekap_1bulan':
            first_day = today_date.replace(day=1)
            exp_cat_map = {}
            inc_cat_map = {}
            total_pemasukan = 0
            total_pengeluaran = 0
            count_transaksi = 0

            for tx in transactions:
                tgl_dt, _ = parse_flexible_date(tx['tanggal'])
                if not tgl_dt:
                    continue
                tgl_obj = tgl_dt.date()

                if tgl_obj >= first_day:
                    kat = clean_category_text(tx['kategori'])
                    target_map = inc_cat_map if tx['is_income'] else exp_cat_map
                    if kat not in target_map:
                        target_map[kat] = {'total': 0, 'count': 0}
                    target_map[kat]['total'] += tx['nominal']
                    target_map[kat]['count'] += 1

                    if tx['is_income']:
                        total_pemasukan += tx['nominal']
                    else:
                        total_pengeluaran += tx['nominal']
                    count_transaksi += 1

            selisih = total_pemasukan - total_pengeluaran
            selisih_str = f"+{format_rp(selisih)}" if selisih >= 0 else f"-{format_rp(abs(selisih))}"

            pesan = f'📆 *REKAP BULAN INI ({now.strftime("%m-%Y")})*\n───────────────\n'
            if inc_cat_map:
                pesan += '*🟢 Pemasukan per Kategori:*\n'
                sorted_inc = sorted(inc_cat_map.items(), key=lambda x: x[1]['total'], reverse=True)
                for kat, val in sorted_inc:
                    emoji = get_cat_emoji(kat)
                    pesan += f"📌 {emoji} *{kat}:* +{format_rp(val['total'])} _({val['count']} tx)_\n"
                pesan += '\n'

            pesan += '*🔴 Pengeluaran per Kategori:*\n'
            if exp_cat_map:
                sorted_exp = sorted(exp_cat_map.items(), key=lambda x: x[1]['total'], reverse=True)
                for kat, val in sorted_exp:
                    emoji = get_cat_emoji(kat)
                    pesan += f"📌 {emoji} *{kat}:* {format_rp(val['total'])} _({val['count']} tx)_\n"
            else:
                pesan += "Belum ada pengeluaran bulan ini.\n"

            pesan += '───────────────\n'
            if total_pemasukan > 0:
                pesan += (
                    f'🟢 *Total Pemasukan:* {format_rp(total_pemasukan)}\n'
                    f'🔴 *Total Pengeluaran:* {format_rp(total_pengeluaran)}\n'
                    f'💰 *Sisa / Selisih:* {selisih_str}\n'
                    f'📝 *Total Transaksi:* {count_transaksi} kali'
                )
            else:
                pesan += f'🔴 *Total Pengeluaran:* {format_rp(total_pengeluaran)}\n📝 *Total Transaksi:* {count_transaksi} kali'

        elif mode == 'rekap_semua':
            total_pemasukan = sum(t['nominal'] for t in transactions if t['is_income'])
            total_pengeluaran = sum(t['nominal'] for t in transactions if not t['is_income'])
            selisih = total_pemasukan - total_pengeluaran
            selisih_str = f"+{format_rp(selisih)}" if selisih >= 0 else f"-{format_rp(abs(selisih))}"
            count_transaksi = len(transactions)

            pesan = (
                f'📊 *REKAP SEMUA WAKTU*\n'
                f'───────────────\n'
                f'🟢 *Total Pemasukan:* {format_rp(total_pemasukan)}\n'
                f'🔴 *Total Pengeluaran:* {format_rp(total_pengeluaran)}\n'
                f'💰 *Sisa / Saldo Bersih:* {selisih_str}\n'
                f'📝 *Jumlah Transaksi:* {count_transaksi} kali\n'
                f'───────────────'
            )

        bot.edit_message_text(
            pesan,
            chat_id=chat_id,
            message_id=call.message.message_id,
            parse_mode='Markdown',
            reply_markup=get_rekap_inline_keyboard(active_mode=mode),
        )
        bot.answer_callback_query(call.id)


# ----------------------------------------------------
# 5. HANDLER PENCATATAN PENGELUARAN & PEMASUKAN (SINGLE & MULTI-BARIS)
# ----------------------------------------------------
@bot.message_handler(func=lambda message: not message.text.startswith('/'))
def process_expense(message):
    if message.text in ['📊 Rekap Pengeluaran', '⚙️ Bantuan', '⚙️ Pengaturan & Bantuan', '⚙️ Pengaturan', '🗑️ Kelola Transaksi']:
        return

    chat_id = message.chat.id

    if not is_user_connected(chat_id):
        send_not_connected_warning(chat_id)
        return

    lines = [line.strip() for line in message.text.strip().splitlines() if line.strip()]

    if len(lines) <= 1:
        tx_type, keterangan, nominal = parse_transaction_input(message.text)

        if not tx_type:
            bot.reply_to(
                message,
                '⚠️ *Format Salah!*\nGunakan format: `Keterangan Nominal`\n\n'
                '*Contoh:* `Autocad 18k`, `Nasi Goreng 25000`, atau `Saku 50k`',
                parse_mode='Markdown',
            )
            return

        if nominal == 'INVALID_NOMINAL':
            bot.reply_to(message, '❌ Nominal tidak valid.')
            return

        PENDING_TX[chat_id] = {
            'keterangan': keterangan,
            'nominal': nominal,
            'tx_type': tx_type
        }

        pesan = build_category_prompt_text(keterangan, nominal, tx_type=tx_type, is_edit=False)

        bot.reply_to(
            message,
            pesan,
            parse_mode='Markdown',
            reply_markup=get_category_selection_keyboard(tx_type),
        )
        return

    parsed_items = []
    for line in lines:
        tx_type, keterangan, nominal = parse_transaction_input(line)
        if not tx_type or nominal == 'INVALID_NOMINAL':
            bot.reply_to(
                message,
                f'⚠️ *Format Baris Salah:* `{line}`\n'
                'Setiap baris harus mengikuti format: `Keterangan Nominal`\n\n'
                '*Contoh:*\n`Ayam geprek 50k`\n`Sangu 20k`',
                parse_mode='Markdown',
            )
            return
        parsed_items.append({
            'keterangan': keterangan,
            'nominal': nominal,
            'tx_type': tx_type
        })

    first_item = parsed_items[0]
    PENDING_TX[chat_id] = {
        'keterangan': first_item['keterangan'],
        'nominal': first_item['nominal'],
        'tx_type': first_item['tx_type'],
        'queue': parsed_items,
        'queue_idx': 0,
        'saved_items': []
    }

    pesan = build_category_prompt_text(
        first_item['keterangan'],
        first_item['nominal'],
        tx_type=first_item['tx_type'],
        is_edit=False,
        queue_pos=(1, len(parsed_items))
    )

    bot.reply_to(
        message,
        pesan,
        parse_mode='Markdown',
        reply_markup=get_category_selection_keyboard(first_item['tx_type']),
    )


if __name__ == '__main__':
    print('BOT DUITH (Cara 1 Switch Mode, Auto-Table, Cross-Month Split & Web Dashboard) berjalan...')
    bot.infinity_polling(timeout=10, long_polling_timeout=5)