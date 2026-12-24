import csv
import hashlib
import io
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time as dt_time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill


def load_dotenv(dotenv_path=None, override=False):
    path = dotenv_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    if not os.path.isfile(path):
        return
    with open(path, encoding='utf-8') as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, val = line.split('=', 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and (override or key not in os.environ):
                os.environ[key] = val


load_dotenv()

DB = os.getenv('DB_PATH', 'carwash.db')
TZ = ZoneInfo(os.getenv('TZ_NAME', 'Europe/Moscow'))
POSTS = ['R1', 'R2', 'S1', 'S2', 'S3']
METHODS = ['cash', 'card', 'qr']
METHOD_LABELS = {'cash': 'Наличные', 'card': 'Карта', 'qr': 'QR'}
BASE_RATE_KOPECKS = 200_000  # 2 000.00 ₽ несгораемая ставка за смену
BONUS_RATE = Decimal('0.08')
MONEY_FORMAT = '#,##0.00'
FORMULA_PREFIXES = ('=', '+', '-', '@')


@contextmanager
def db():
    path = os.getenv('DB_PATH', DB)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            'CREATE TABLE IF NOT EXISTS payments('
            'source TEXT, id TEXT, post TEXT, ts TEXT, amount INTEGER, method TEXT, '
            'PRIMARY KEY(source, id))'
        )
        conn.execute('CREATE INDEX IF NOT EXISTS idx_payments_ts ON payments(ts)')
        conn.execute('CREATE TABLE IF NOT EXISTS shifts(day TEXT PRIMARY KEY, employee TEXT)')
        conn.execute('CREATE TABLE IF NOT EXISTS employees(name TEXT PRIMARY KEY, created_at TEXT)')
        conn.execute('CREATE TABLE IF NOT EXISTS default_employee(since_day TEXT PRIMARY KEY, employee TEXT)')
        conn.execute('CREATE TABLE IF NOT EXISTS bot_users(chat_id INTEGER PRIMARY KEY, label TEXT, added_at TEXT)')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _normalize_name(name):
    cleaned = ' '.join((name or '').strip().split())
    if not cleaned:
        raise ValueError('Имя сотрудника не может быть пустым')
    return cleaned


def _resolve_or_register_employee(conn, name):
    cleaned = _normalize_name(name)
    target_cf = cleaned.casefold()
    for (existing_name,) in conn.execute('SELECT name FROM employees').fetchall():
        if existing_name and existing_name.casefold() == target_cf:
            return existing_name
    canonical = cleaned
    for (shift_emp,) in conn.execute('SELECT DISTINCT employee FROM shifts WHERE employee IS NOT NULL').fetchall():
        if shift_emp and shift_emp.casefold() == target_cf:
            canonical = shift_emp
            break
    conn.execute(
        'INSERT OR IGNORE INTO employees(name, created_at) VALUES(?, ?)',
        (canonical, datetime.now(TZ).isoformat()),
    )
    return canonical


def _parse_timestamp(raw_ts, raw_time=None):
    has_separate_time = raw_time is not None and str(raw_time).strip() != ''
    if isinstance(raw_ts, datetime):
        if has_separate_time and raw_ts.time() == dt_time(0, 0, 0):
            tm = _coerce_time(raw_time)
            return datetime.combine(raw_ts.date(), tm).replace(tzinfo=TZ)
        t = raw_ts
        return t.replace(tzinfo=TZ) if t.tzinfo is None else t.astimezone(TZ)
    if isinstance(raw_ts, date) and not isinstance(raw_ts, datetime):
        if not has_separate_time:
            raise ValueError(f'Указана дата без времени: {raw_ts!r}')
        tm = _coerce_time(raw_time)
        return datetime.combine(raw_ts, tm).replace(tzinfo=TZ)

    s = str(raw_ts or '').strip()
    if not s:
        raise ValueError('Пустой timestamp')
    if raw_time is not None and str(raw_time).strip() and ('T' not in s and ':' not in s):
        d = _coerce_date(s)
        tm = _coerce_time(raw_time)
        return datetime.combine(d, tm).replace(tzinfo=TZ)

    if s.endswith(('Z', 'z')):
        s = s[:-1] + '+00:00'

    # Пробуем русские / европейские форматы дат из Excel-выгрузок (DD.MM.YYYY HH:MM[:SS])
    for fmt in (
        '%d.%m.%Y %H:%M:%S',
        '%d.%m.%Y %H:%M',
        '%d.%m.%y %H:%M:%S',
        '%d.%m.%y %H:%M',
        '%d/%m/%Y %H:%M:%S',
        '%d/%m/%Y %H:%M',
        '%Y.%m.%d %H:%M:%S',
        '%Y.%m.%d %H:%M',
    ):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=TZ)
        except ValueError:
            pass

    if 'T' not in s and ' ' not in s:
        raise ValueError(f'Timestamp должен содержать время: {raw_ts!r}')
    t = datetime.fromisoformat(s)
    return t.replace(tzinfo=TZ) if t.tzinfo is None else t.astimezone(TZ)


def _coerce_date(val):
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val or '').strip()
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d.%m.%y', '%d/%m/%Y'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f'Не удалось распознать дату: {val!r}')


def _coerce_time(val):
    if isinstance(val, datetime):
        return val.time()
    if isinstance(val, dt_time):
        return val
    s = str(val or '').strip()
    for fmt in ('%H:%M:%S', '%H:%M'):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            pass
    raise ValueError(f'Не удалось распознать время: {val!r}')


def _parse_amount_kopecks(raw_val):
    if raw_val is None:
        raise ValueError('Пустая сумма')
    if isinstance(raw_val, (int, Decimal)):
        dec = Decimal(raw_val)
    elif isinstance(raw_val, float):
        dec = Decimal(str(raw_val))
    else:
        s = str(raw_val).strip()
        # Убираем валюту, неразрывные и обычные пробелы-разделители тысяч, меняем запятую на точку
        s = re.sub(r'[₽рРрубРУБ.\s\u00a0]+$', '', s).strip()
        s = s.replace('\u00a0', '').replace(' ', '').replace(',', '.')
        if not s:
            raise ValueError('Пустая сумма')
        dec = Decimal(s)
    if not dec.is_finite():
        raise ValueError(f'Неконечное число: {raw_val!r}')
    return int((dec * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _normalize_method(raw_method):
    s = ' '.join(str(raw_method or '').strip().lower().split())
    if not s:
        return None
    if any(w in s for w in ('бонус', 'балл', 'кэшбэк', 'кешбэк', 'лояльн', 'сертификат', 'бесплат', 'bonus')):
        return 'bonus'
    if s in ('qr', 'sbp', 'сбп') or any(w in s for w in ('qr', 'сбп', 'быстрых платеж')):
        return 'qr'
    if s in ('cash', 'нал', 'нал.') or any(w in s for w in ('налич', 'купюр', 'монет')):
        return 'cash'
    if s in ('card', 'карта', 'безнал', 'безнал.') or any(
        w in s for w in ('карт', 'безнал', 'эквайр', 'терминал', 'nfc', 'pay', 'мир', 'visa', 'master')
    ):
        return 'card'
    return None


def _normalize_post(raw_post, source_hint=''):
    s = ' '.join(str(raw_post or '').strip().lower().split())
    if not s:
        return None
    up = s.upper()
    if up in POSTS:
        return up
    m_robot = re.search(r'(?:робот|robot|портал)\s*№?\s*([12])\b', s)
    if m_robot:
        return f"R{m_robot.group(1)}"
    m_self = re.search(r'(?:пост|мсо|бокс|post)\s*№?\s*([123])\b', s)
    if m_self:
        return f"S{m_self.group(1)}"
    if 'робот' in s or 'robot' in s:
        return 'R1'
    if s in ('1', '2', '3'):
        if 'robot' in source_hint or 'робот' in source_hint:
            if s in ('1', '2'):
                return f'R{s}'
        return f'S{s}'
    return None


def _safe_excel_text(val):
    if isinstance(val, str) and val.startswith(FORMULA_PREFIXES):
        return "'" + val
    return val


def _insert_payment(conn, source, pid, post, ts_iso, amount_kopecks, method):
    conn.execute(
        'INSERT INTO payments VALUES(?,?,?,?,?,?) '
        'ON CONFLICT(source,id) DO UPDATE SET '
        'post=excluded.post, ts=excluded.ts, amount=excluded.amount, method=excluded.method',
        (source, pid, post, ts_iso, amount_kopecks, method),
    )


TABLE_HEADER_ALIASES = {
    'source': {'source', 'источник', 'система', 'оборудование'},
    'id': {
        'id', 'код', 'номер операции', 'id операции', 'id транзакции',
        'транзакция', 'номер чека', '№ чека', 'фискальный признак', 'фп', '№', 'номер',
    },
    'fiscal_qr': {'fiscalqr', 'fiscal_qr', 'ссылка на чек', 'qr чека', 'чек офд'},
    'post': {'post', 'пост', 'номер поста', 'бокс', 'терминал', 'устройство', 'мойка', 'аппарат'},
    'timestamp': {
        'timestamp', 'дата и время', 'дата и время событий', 'дата и время события',
        'время события', 'дата/время', 'время оплаты', 'дата операции',
        'дата платежа', 'дата чека', 'создан', 'проведен', 'дата создания',
    },
    'start_ts': {'старт программы', 'начало программы', 'время старта', 'начало мойки', 'старт мойки'},
    'end_ts': {'время выезда', 'окончание программы', 'конец мойки', 'завершение'},
    'date_only': {'дата', 'date', 'день'},
    'time_only': {'время', 'time'},
    'amount': {
        'amount', 'сумма', 'сумма, руб', 'сумма, руб.', 'сумма (руб)',
        'сумма (руб.)', 'сумма, ₽', 'сумма оплаты', 'оплачено', 'итого', 'стоимость',
    },
    'finances': {'финансы', 'финансовые данные'},
    'method': {
        'method', 'способ оплаты', 'тип оплаты', 'вид оплаты',
        'оплата', 'тип платежа', 'платеж', 'средство оплаты',
    },
    'status': {
        'status', 'статус', 'состояние', 'тип операции', 'тип события',
        'признак расчета', 'признак расчёта',
    },
    'split_cash': {'наличные', 'наличными', 'нал', 'нал.', 'купюры'},
    'split_card': {'карта', 'банковская карта', 'банковской картой', 'безнал', 'безнал.', 'безналичные', 'эквайринг'},
    'split_qr': {'qr', 'сбп', 'qr-код', 'qr / сбп', 'оплата по qr', 'система быстрых платежей'},
    'split_bonus': {'бонусы', 'бонусами', 'баллы', 'кэшбэк', 'кешбэк', 'бонусный аккаунт'},
}


def _detect_table_columns(row_values):
    norm_cells = [' '.join(str(c).strip().lower().split()) if c is not None else '' for c in row_values]
    if ('ставка' in norm_cells and ('к выплате' in norm_cells or '8%' in norm_cells)) or (
        'всего за сутки' in norm_cells and 'смена 08-20' in norm_cells
    ):
        raise ValueError('Это уже сформированный отчёт по зарплате, а не выгрузка платежей с терминалов.')
    col_map = {}
    for col_idx, text in enumerate(norm_cells):
        if not text:
            continue
        for role, aliases in TABLE_HEADER_ALIASES.items():
            if role not in col_map and text in aliases:
                col_map[role] = col_idx
    has_time = ('timestamp' in col_map) or ('date_only' in col_map) or ('start_ts' in col_map)
    has_money = (
        ('amount' in col_map)
        or ('finances' in col_map)
        or ('method' in col_map)
        or any(k in col_map for k in ('split_cash', 'split_card', 'split_qr'))
    )
    if has_time and has_money:
        return col_map
    return None


def _parse_embedded_payments(raw_text):
    """Разбирает ячейку формата WBS: 'Наличные: 50<br>Безнал: 0.00<br>Оплата по QR: 0.00<br>Бонусный аккаунт: 100'."""
    if raw_text is None:
        return None
    s = str(raw_text).strip()
    if ':' not in s:
        return None
    parts = re.split(r'(?:<br\s*/?>|\r?\n|;)+', s, flags=re.IGNORECASE)
    payments = []
    bonus_total = 0
    matched_keys = 0
    for part in parts:
        part = part.strip()
        if ':' not in part:
            continue
        k, v = part.split(':', 1)
        m = _normalize_method(k)
        if m is None:
            continue
        matched_keys += 1
        v_clean = v.strip()
        if not v_clean:
            continue
        amt = _parse_amount_kopecks(v_clean)
        if m == 'bonus':
            if amt != 0:
                bonus_total += amt
        elif amt != 0:
            payments.append((m, amt))
    if matched_keys == 0:
        return None
    return {'payments': payments, 'bonus': bonus_total}


def _parse_finances_realization(raw_finances):
    """Резервное извлечение суммы 'Реализация: 200' или 'Внесено: 200 руб.' из колонки Финансы."""
    if raw_finances is None:
        return None
    parts = re.split(r'(?:<br\s*/?>|\r?\n|;)+', str(raw_finances), flags=re.IGNORECASE)
    fallback = None
    for part in parts:
        if ':' not in part:
            continue
        k, v = part.split(':', 1)
        kl = k.strip().lower()
        if 'реализац' in kl:
            return _parse_amount_kopecks(v)
        if 'внесено' in kl and fallback is None:
            fallback = _parse_amount_kopecks(v)
    return fallback


def _import_tabular_sheets(sheets, base_hint=''):
    records = []
    skipped_bonus = 0
    matched_any_sheet = False

    for sheet_title, all_rows in sheets:
        header_row_idx = None
        col_map = None
        for idx, r in enumerate(all_rows[:25]):
            if not r:
                continue
            detected = _detect_table_columns(r)
            if detected:
                header_row_idx = idx
                col_map = detected
                break
        if col_map is None:
            continue

        matched_any_sheet = True
        sheet_hint = f"{base_hint} {str(sheet_title).lower()}"
        norm_header = {' '.join(str(c).strip().lower().split()) for c in all_rows[header_row_idx] if c is not None}
        is_strict_contract = {'source', 'id', 'post', 'timestamp', 'amount', 'method'}.issubset(norm_header)
        dup_counter = {}

        for row_offset, r in enumerate(all_rows[header_row_idx + 1 :], start=header_row_idx + 2):
            if not r or all(c is None or str(c).strip() == '' for c in r):
                continue
            first_texts = [str(c).strip().lower() for c in r[:3] if c is not None and str(c).strip()]
            if first_texts and any(first_texts[0].startswith(w) for w in ('итого', 'всего', 'total')):
                continue

            def _cell(role):
                ci = col_map.get(role)
                return r[ci] if (ci is not None and ci < len(r)) else None

            if is_strict_contract:
                source = str(_cell('source') or '').strip().lower()
                pid = str(_cell('id') or '').strip()
                post = str(_cell('post') or '').strip().upper()
                method = str(_cell('method') or '').strip().lower()
                if not source or not pid:
                    raise ValueError(f'Строка {row_offset}: пустой source или id')
                if post not in POSTS or method not in METHODS:
                    raise ValueError(f'Строка {row_offset}: недопустимый post ({post}) или method ({method})')
                if (source == 'robot' and not post.startswith('R')) or (
                    source == 'wbs' and not post.startswith('S')
                ):
                    raise ValueError(f'Строка {row_offset}: несоответствие источника {source} и поста {post}')
                t = _parse_timestamp(_cell('timestamp'))
                amount = _parse_amount_kopecks(_cell('amount'))
                records.append((source, pid, post, t, amount, method))
                continue

            # Режим реальной выгрузки из личного кабинета (WBS Group / RobotCarWash / ОФД)
            status_val = str(_cell('status') or '').strip().lower()
            if status_val and any(
                w in status_val
                for w in ('инкассац', 'сервис', 'ошибк', 'отмен', 'не оплач', 'отказ', 'fail', 'cancel', 'ожидан', 'тест')
            ):
                continue
            is_refund = bool(status_val and any(w in status_val for w in ('возврат', 'refund')))

            ts_primary = _cell('timestamp') if 'timestamp' in col_map else None
            if ts_primary is None or str(ts_primary).strip() == '':
                ts_primary = _cell('start_ts') if 'start_ts' in col_map else _cell('date_only')
            tm_cell = _cell('time_only') if ('date_only' in col_map and 'timestamp' not in col_map) else None
            t = _parse_timestamp(ts_primary, tm_cell)

            raw_source = str(_cell('source') or '').strip().lower()
            raw_post = _cell('post')
            post = _normalize_post(raw_post, source_hint=f'{raw_source} {status_val} {sheet_hint}')
            if post is None:
                if raw_post is not None and str(raw_post).strip():
                    raise ValueError(f'Строка {row_offset}: не удалось распознать пост {raw_post!r}')
                post = 'R1' if ('robot' in sheet_hint or 'робот' in sheet_hint or 'робот' in status_val) else 'S1'

            if not raw_source:
                raw_source = 'robot' if post.startswith('R') else 'wbs'

            raw_pid = _cell('id')
            pid_str = str(raw_pid).strip() if (raw_pid is not None and str(raw_pid).strip()) else None
            if not pid_str and 'fiscal_qr' in col_map:
                fqr = str(_cell('fiscal_qr') or '').strip()
                if fqr:
                    pid_str = fqr

            start_extra = str(_cell('start_ts') or '').strip()
            end_extra = str(_cell('end_ts') or '').strip()

            def _make_id(m_code, amount_val, multi=False):
                if pid_str:
                    return f'{pid_str}:{m_code}' if multi else pid_str
                sig = f'{post}|{t.isoformat()}|{start_extra}|{end_extra}|{amount_val}|{m_code}'
                seq = dup_counter.get(sig, 0)
                dup_counter[sig] = seq + 1
                return 'auto:' + hashlib.sha1(f'{sig}|{seq}'.encode('utf-8')).hexdigest()[:16]

            # Вариант В (WBS Group): внутри колонки 'Способ оплаты' перечислены 'Наличные: X<br>Безнал: Y<br>Оплата по QR: Z'
            embedded = _parse_embedded_payments(_cell('method')) if 'method' in col_map else None
            if embedded is not None:
                pay_items = embedded['payments']
                if not pay_items:
                    if embedded['bonus'] != 0:
                        skipped_bonus += 1
                    continue
                multi = len(pay_items) > 1
                for m_code, amount in pay_items:
                    if is_refund and amount > 0:
                        amount = -amount
                    records.append((raw_source, _make_id(m_code, amount, multi=multi), post, t, amount, m_code))
                continue

            # Вариант А: колонка суммы (или Финансы) + текстовый способ оплаты
            if 'amount' in col_map or 'finances' in col_map:
                raw_method = _cell('method')
                method = _normalize_method(raw_method) if (raw_method is not None and str(raw_method).strip()) else 'card'
                if method == 'bonus':
                    skipped_bonus += 1
                    continue
                if method not in METHODS:
                    raise ValueError(f'Строка {row_offset}: неизвестный способ оплаты {raw_method!r}')
                if 'amount' in col_map and _cell('amount') is not None and str(_cell('amount')).strip() != '':
                    amount = _parse_amount_kopecks(_cell('amount'))
                else:
                    fin_amt = _parse_finances_realization(_cell('finances'))
                    if fin_amt is None:
                        continue
                    amount = fin_amt
                if is_refund and amount > 0:
                    amount = -amount
                if amount == 0:
                    continue
                records.append((raw_source, _make_id(method, amount), post, t, amount, method))
                continue

            # Вариант Б: раздельные числовые колонки по видам оплат (Наличные | Карта | СБП | Бонусы)
            if 'split_bonus' in col_map and _cell('split_bonus') not in (None, '', 0, '0', '0.0', '0,00'):
                try:
                    if _parse_amount_kopecks(_cell('split_bonus')) != 0:
                        skipped_bonus += 1
                except ValueError:
                    pass
            has_split_cols = any(k in col_map for k in ('split_cash', 'split_card', 'split_qr'))
            if not has_split_cols:
                raise ValueError(f'Строка {row_offset}: не найдена колонка суммы платежа.')
            for role, m_code in (('split_cash', 'cash'), ('split_card', 'card'), ('split_qr', 'qr')):
                if role not in col_map:
                    continue
                val = _cell(role)
                if val is None or str(val).strip() == '':
                    continue
                amount = _parse_amount_kopecks(val)
                if is_refund and amount > 0:
                    amount = -amount
                if amount == 0:
                    continue
                records.append((raw_source, _make_id(m_code, amount, multi=True), post, t, amount, m_code))

    if not matched_any_sheet:
        raise ValueError(
            'Не удалось распознать заголовки таблицы платежей. '
            'Ожидаются колонки даты/времени и суммы/оплаты (например выгрузка WBS, RobotCarWash или demo.csv).'
        )

    days = sorted({rec[3].date().isoformat() for rec in records})
    shift_days = sorted({rec[3].date().isoformat() for rec in records if dt_time(8, 0) <= rec[3].time() < dt_time(20, 0)})
    in_shift_count = sum(1 for rec in records if dt_time(8, 0) <= rec[3].time() < dt_time(20, 0))
    night_count = len(records) - in_shift_count
    with db() as c:
        for source, pid, post, t, amount, method in records:
            _insert_payment(c, source, pid, post, t.isoformat(), amount, method)
    return {
        'imported': len(records),
        'in_shift': in_shift_count,
        'night': night_count,
        'skipped_bonus': skipped_bonus,
        'days': days,
        'shift_days': shift_days,
    }


def _read_csv_rows(path):
    with open(path, 'rb') as f:
        raw_bytes = f.read()
    try:
        text = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw_bytes.decode('cp1251')

    best_rows = None
    for delim in (',', ';', '\t'):
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
        if best_rows is None:
            best_rows = rows
        for r in rows[:25]:
            if len(r) < 2:
                continue
            try:
                if _detect_table_columns(r) is not None:
                    return rows
            except ValueError:
                raise
    return best_rows or []


def import_csv_detailed(path):
    base_hint = os.path.basename(str(path)).lower()
    rows = _read_csv_rows(path)
    return _import_tabular_sheets([('csv', rows)], base_hint=base_hint)


def import_csv(path):
    return import_csv_detailed(path)['imported']


def import_xlsx_detailed(path):
    wb = load_workbook(path, data_only=True)
    base_hint = os.path.basename(str(path)).lower()
    sheets = [(ws.title, list(ws.iter_rows(values_only=True))) for ws in wb.worksheets]
    return _import_tabular_sheets(sheets, base_hint=base_hint)


def import_xlsx(path):
    return import_xlsx_detailed(path)['imported']


def import_file_detailed(path):
    ext = os.path.splitext(str(path))[1].lower()
    if ext in ('.xlsx', '.xlsm'):
        return import_xlsx_detailed(path)
    if ext == '.csv':
        return import_csv_detailed(path)
    if ext == '.xls':
        with open(path, 'rb') as f:
            head = f.read(8)
        if not head.startswith(b'\xd0\xcf\x11\xe0') and not head.startswith(b'PK'):
            return import_csv_detailed(path)
        if head.startswith(b'PK'):
            return import_xlsx_detailed(path)
        raise ValueError('Старый бинарный формат Excel (.xls) не поддерживается напрямую — пересохраните файл как .xlsx или .csv.')
    raise ValueError(f'Неподдерживаемый формат файла {ext!r} — используйте .xlsx или .csv.')


def clear_payments():
    with db() as c:
        cnt = c.execute('SELECT COUNT(*) FROM payments').fetchone()[0]
        c.execute('DELETE FROM payments')
    return cnt


def add_bot_user(chat_id, label=''):
    cid = int(chat_id)
    clean_label = ' '.join((label or '').strip().split()) or f'Пользователь {cid}'
    with db() as c:
        c.execute(
            'INSERT OR REPLACE INTO bot_users(chat_id, label, added_at) VALUES(?, ?, ?)',
            (cid, clean_label, datetime.now(TZ).isoformat()),
        )
    return {'chat_id': cid, 'label': clean_label}


def remove_bot_user(chat_id):
    cid = int(chat_id)
    with db() as c:
        cur = c.execute('DELETE FROM bot_users WHERE chat_id = ?', (cid,))
        return cur.rowcount > 0


def list_bot_users():
    with db() as c:
        rows = c.execute('SELECT chat_id, label, added_at FROM bot_users ORDER BY added_at, chat_id').fetchall()
    return [{'chat_id': r[0], 'label': r[1], 'added_at': r[2]} for r in rows]


def add_employee(name, set_if_first=True):
    with db() as c:
        canonical = _resolve_or_register_employee(c, name)
        has_default = c.execute('SELECT 1 FROM default_employee LIMIT 1').fetchone()
        if set_if_first and not has_default:
            c.execute(
                'INSERT OR REPLACE INTO default_employee(since_day, employee) VALUES(?, ?)',
                ('1970-01-01', canonical),
            )
        return canonical


def set_default_employee(name, since_day=None):
    if since_day is not None:
        date.fromisoformat(since_day)
    with db() as c:
        canonical = _resolve_or_register_employee(c, name)
        has_default = c.execute('SELECT 1 FROM default_employee LIMIT 1').fetchone()
        effective_day = since_day or ('1970-01-01' if not has_default else str(datetime.now(TZ).date()))
        c.execute(
            'INSERT OR REPLACE INTO default_employee(since_day, employee) VALUES(?, ?)',
            (effective_day, canonical),
        )
        return canonical, effective_day


def list_employees():
    today_str = str(datetime.now(TZ).date())
    with db() as c:
        names = [r[0] for r in c.execute('SELECT name FROM employees ORDER BY created_at, name').fetchall()]
        cur = c.execute(
            'SELECT employee, since_day FROM default_employee WHERE since_day <= ? ORDER BY since_day DESC LIMIT 1',
            (today_str,),
        ).fetchone()
    return {'employees': names, 'default': cur[0] if cur else None, 'since_day': cur[1] if cur else None}


def shift(day, employee):
    date.fromisoformat(day)
    with db() as c:
        canonical = _resolve_or_register_employee(c, employee)
        c.execute('INSERT OR REPLACE INTO shifts(day, employee) VALUES(?, ?)', (day, canonical))
        return canonical


def day_off(day):
    date.fromisoformat(day)
    with db() as c:
        c.execute('INSERT OR REPLACE INTO shifts(day, employee) VALUES(?, NULL)', (day,))


def unshift(day):
    date.fromisoformat(day)
    with db() as c:
        c.execute('DELETE FROM shifts WHERE day = ?', (day,))


def _resolve_day_employee(conn, day, has_payments, today_date):
    target_date = date.fromisoformat(day)
    explicit = conn.execute('SELECT employee FROM shifts WHERE day = ?', (day,)).fetchone()
    if explicit is not None:
        emp = (explicit[0] or '').strip() if explicit[0] is not None else None
        if emp is None or not emp:
            return None, False  # Явный выходной / пустая смена
        worked = (target_date <= today_date) or has_payments
        return emp, worked

    default_row = conn.execute(
        'SELECT employee FROM default_employee WHERE since_day <= ? ORDER BY since_day DESC LIMIT 1',
        (day,),
    ).fetchone()
    if default_row and default_row[0]:
        if target_date <= today_date or has_payments:
            return default_row[0], True
    return None, False


def _report_with_conn(conn, day, today_date=None):
    target_date = date.fromisoformat(day)
    if today_date is None:
        today_date = datetime.now(TZ).date()
    start_ts = f'{day}T08:00:00'
    end_ts = f'{day}T20:00:00'
    rows = conn.execute(
        'SELECT post, method, amount FROM payments WHERE ts >= ? AND ts < ?',
        (start_ts, end_ts),
    ).fetchall()
    next_day = (target_date + timedelta(days=1)).isoformat()
    full_rows = conn.execute(
        'SELECT post, method, amount FROM payments WHERE ts >= ? AND ts < ?',
        (f'{day}T00:00:00', f'{next_day}T00:00:00'),
    ).fetchall()
    employee, worked = _resolve_day_employee(conn, day, bool(rows), today_date)
    total = sum(r[2] for r in rows)
    refunds = sum(r[2] for r in rows if r[2] < 0)
    refunds_count = sum(1 for r in rows if r[2] < 0)
    raw_bonus = int((Decimal(total) * BONUS_RATE).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    # Ставка 2 000 ₽ несгораемая: при отрицательной чистой выручке за день бонус равен 0 ₽
    effective_bonus = max(0, raw_bonus)
    base = BASE_RATE_KOPECKS if (employee and worked) else 0
    bonus = effective_bonus if (employee and worked) else 0
    pay = base + bonus
    full_day_total = sum(r[2] for r in full_rows)
    full_day_refunds = sum(r[2] for r in full_rows if r[2] < 0)
    full_day_refunds_count = sum(1 for r in full_rows if r[2] < 0)
    return {
        'day': day,
        'employee': employee if worked else (f'{employee} (план)' if employee else None),
        'worked_employee': employee if worked else None,
        'worked': bool(employee and worked),
        'total': total,
        'refunds': refunds,
        'refunds_count': refunds_count,
        'base': base,
        'bonus': bonus,
        'pay': pay,
        'posts': {p: sum(r[2] for r in rows if r[0] == p) for p in POSTS},
        'methods': {m: sum(r[2] for r in rows if r[1] == m) for m in METHODS},
        'full_day_total': full_day_total,
        'full_day_refunds': full_day_refunds,
        'full_day_refunds_count': full_day_refunds_count,
        'full_day_posts': {p: sum(r[2] for r in full_rows if r[0] == p) for p in POSTS},
        'full_day_methods': {m: sum(r[2] for r in full_rows if r[1] == m) for m in METHODS},
        'night_total': full_day_total - total,
    }


def report(day):
    with db() as c:
        return _report_with_conn(c, day)


def period(start, end):
    a = date.fromisoformat(start)
    b = date.fromisoformat(end)
    if b < a or (b - a).days > 366:
        raise ValueError('Invalid period')
    today_date = datetime.now(TZ).date()
    with db() as c:
        return [_report_with_conn(c, str(a + timedelta(days=i)), today_date) for i in range((b - a).days + 1)]


def current_pay_period_bounds(ref_date=None):
    d = ref_date or datetime.now(TZ).date()
    start = d.replace(day=1 if d.day <= 15 else 16)
    return str(start), str(d)


def money(n):
    dec = (Decimal(n) / Decimal(100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return f'{dec:,.2f} ₽'.replace(',', ' ')


def kopecks_to_rub(n):
    return float((Decimal(n) / Decimal(100)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


POST_LABELS = {
    'R1': '🤖 R1 (Робот 1)',
    'R2': '🤖 R2 (Робот 2)',
    'S1': '🚿 S1 (Пост 1)',
    'S2': '🚿 S2 (Пост 2)',
    'S3': '🚿 S3 (Пост 3)',
}
METHOD_ICONS = {'cash': '💵 Наличные', 'card': '💳 Карта', 'qr': '📱 QR / СБП'}


def daily_text(r):
    sep = '────────────────────'
    lines = [
        f"📅 Смена {r['day']}  |  08:00–20:00 МСК",
        '👷 Сотрудник: ' + (r['employee'] or 'смена не назначена'),
        sep,
        'Посты:',
        *[f"  {POST_LABELS[p]}: {money(v)}" for p, v in r['posts'].items()],
        '',
        'Способы оплаты:',
        *[f"  {METHOD_ICONS[m]}: {money(v)}" for m, v in r['methods'].items()],
    ]
    if r['refunds_count'] > 0:
        lines.append(f"  ↩️ Возвраты: {money(r['refunds'])} ({r['refunds_count']} шт., учтены в выручке)")
    lines.extend([sep, f"💰 Выручка смены: {money(r['total'])}"])
    if r['worked']:
        lines.append(f"📌 Ставка: {money(r['base'])}  |  8%: {money(r['bonus'])}")
        lines.append(f"✅ Зарплата за смену: {money(r['pay'])}")
    else:
        lines.append('⏳ Зарплата за смену: не рассчитана')

    if 'full_day_total' in r:
        full_posts = r.get('full_day_posts') or {}
        full_methods = r.get('full_day_methods') or {}
        night_total = r.get('night_total', r['full_day_total'] - r['total'])
        lines.extend(
            [
                '',
                sep,
                f"📊 Полные сутки {r['day']}  |  00:00–24:00 МСК",
                'Посты (за сутки):',
                *[f"  {POST_LABELS[p]}: {money(full_posts.get(p, 0))}" for p in POSTS],
                '',
                'Способы оплаты (за сутки):',
                *[f"  {METHOD_ICONS[m]}: {money(full_methods.get(m, 0))}" for m in METHODS],
            ]
        )
        if r.get('full_day_refunds_count', 0) > 0:
            lines.append(
                f"  ↩️ Возвраты за сутки: {money(r['full_day_refunds'])} ({r['full_day_refunds_count']} шт.)"
            )
        lines.extend(
            [
                sep,
                f"💰 Выручка за сутки (всего): {money(r['full_day_total'])}",
                f"🌙 Из них ночных (20:00–08:00): {money(night_total)}",
            ]
        )
    return '\n'.join(lines)


def summarize_period(reports):
    summary = {}
    unassigned_days = 0
    unassigned_revenue = 0
    for r in reports:
        emp = r.get('worked_employee')
        if emp:
            item = summary.setdefault(emp, {'shifts': 0, 'total': 0, 'base': 0, 'bonus': 0, 'pay': 0})
            item['shifts'] += 1
            item['total'] += r['total']
            item['base'] += r['base']
            item['bonus'] += r['bonus']
            item['pay'] += r['pay']
        elif r['total'] != 0 or r['refunds_count'] > 0:
            unassigned_days += 1
            unassigned_revenue += r['total']
    return summary, unassigned_days, unassigned_revenue


def period_summary_text(start, end, reports=None):
    if reports is None:
        reports = period(start, end)
    summary, unassigned_days, unassigned_revenue = summarize_period(reports)
    sep = '────────────────────'
    lines = [f'🧾 Итоговый расчёт ЗП\n📅 Период: {start} — {end}', sep]
    if not summary:
        lines.append('Отработанных смен с назначенным сотрудником нет.')
    else:
        total_payout = 0
        for emp, s in summary.items():
            total_payout += s['pay']
            lines.extend(
                [
                    f"👷 {emp} — {money(s['pay'])}",
                    f"   • Смен: {s['shifts']}  |  Ставки: {money(s['base'])}",
                    f"   • Бонус 8%: {money(s['bonus'])} (выручка: {money(s['total'])})",
                ]
            )
        if len(summary) > 1:
            lines.extend([sep, f'💰 Всего к выплате: {money(total_payout)}'])
    if unassigned_days > 0:
        lines.append(
            f"\n⚠️ Смен с выручкой без сотрудника: {unassigned_days} ({money(unassigned_revenue)})"
        )
    if reports and 'full_day_total' in reports[0]:
        full_total = sum(r['full_day_total'] for r in reports)
        night_total = sum(r.get('night_total', 0) for r in reports)
        robots_total = sum((r.get('full_day_posts') or {}).get('R1', 0) + (r.get('full_day_posts') or {}).get('R2', 0) for r in reports)
        mso_total = sum(
            (r.get('full_day_posts') or {}).get('S1', 0)
            + (r.get('full_day_posts') or {}).get('S2', 0)
            + (r.get('full_day_posts') or {}).get('S3', 0)
            for r in reports
        )
        lines.extend(
            [
                sep,
                '📊 Полная выручка за сутки (00:00–24:00):',
                f'  🤖 Роботы (R1+R2): {money(robots_total)}',
                f'  🚿 МСО (S1–S3): {money(mso_total)}',
                f'  💰 Всего за период: {money(full_total)} (ночных: {money(night_total)})',
            ]
        )
    return '\n'.join(lines)


def export(start, end):
    reports = period(start, end)
    w = Workbook()
    s = w.active
    s.title = 'Смены'
    headers_shifts = [
        'Дата',
        'Сотрудник',
        'Выручка',
        'Возвраты',
        'Ставка',
        '8%',
        'К выплате',
        *POSTS,
        'Наличные',
        'Карта',
        'QR',
    ]
    s.append(headers_shifts)

    col_sums = [0] * (len(headers_shifts) - 2)
    for r in reports:
        numeric_kopecks = [
            r['total'],
            r['refunds'],
            r['base'],
            r['bonus'],
            r['pay'],
            *[r['posts'][p] for p in POSTS],
            *[r['methods'][m] for m in METHODS],
        ]
        for i, val in enumerate(numeric_kopecks):
            col_sums[i] += val
        s.append(
            [
                r['day'],
                _safe_excel_text(r['employee']),
                *[kopecks_to_rub(v) for v in numeric_kopecks],
            ]
        )

    total_row_idx = s.max_row + 1
    s.append(['ИТОГО', '', *[kopecks_to_rub(v) for v in col_sums]])

    t = w.create_sheet('Итоги')
    t.append(['Сотрудник', 'Смен', 'Выручка смен', 'Сумма ставок', 'Сумма 8%', 'К выплате'])
    summary, unassigned_days, unassigned_revenue = summarize_period(reports)
    for emp, item in summary.items():
        t.append(
            [
                _safe_excel_text(emp),
                item['shifts'],
                kopecks_to_rub(item['total']),
                kopecks_to_rub(item['base']),
                kopecks_to_rub(item['bonus']),
                kopecks_to_rub(item['pay']),
            ]
        )
    if unassigned_days > 0:
        t.append(
            [
                'НЕ НАЗНАЧЕН СОТРУДНИК',
                unassigned_days,
                kopecks_to_rub(unassigned_revenue),
                0.0,
                0.0,
                0.0,
            ]
        )

    # Лист "Сутки (00-24)" — полная выручка комплекса за сутки по всем постам и способам оплаты
    f = w.create_sheet('Сутки (00-24)')
    headers_full = [
        'Дата',
        'Всего за сутки',
        'Смена 08-20',
        'Ночь 20-08',
        'Возвраты',
        *POSTS,
        'Наличные',
        'Карта',
        'QR',
    ]
    f.append(headers_full)
    full_col_sums = [0] * (len(headers_full) - 1)
    for r in reports:
        f_posts = r.get('full_day_posts') or {p: 0 for p in POSTS}
        f_methods = r.get('full_day_methods') or {m: 0 for m in METHODS}
        full_numeric_kopecks = [
            r['full_day_total'],
            r['total'],
            r['night_total'],
            r['full_day_refunds'],
            *[f_posts[p] for p in POSTS],
            *[f_methods[m] for m in METHODS],
        ]
        for i, val in enumerate(full_numeric_kopecks):
            full_col_sums[i] += val
        f.append([r['day'], *[kopecks_to_rub(v) for v in full_numeric_kopecks]])
    full_total_row_idx = f.max_row + 1
    f.append(['ИТОГО', *[kopecks_to_rub(v) for v in full_col_sums]])

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill('solid', fgColor='24465A')
    total_font = Font(bold=True)
    total_fill = PatternFill('solid', fgColor='E8EEF2')

    # Оформление листа "Смены"
    s.freeze_panes = 'C2'
    s.auto_filter.ref = f'A1:O{max(1, total_row_idx - 1)}'
    for cell in s[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    for row in s.iter_rows(min_row=2, max_row=total_row_idx, min_col=3, max_col=15):
        for cell in row:
            cell.number_format = MONEY_FORMAT
    for cell in s[total_row_idx]:
        cell.font = total_font
        cell.fill = total_fill
    for col in s.columns:
        letter = col[0].column_letter
        s.column_dimensions[letter].width = 16 if letter not in ('B',) else 24

    # Оформление листа "Итоги"
    t.freeze_panes = 'B2'
    t.auto_filter.ref = t.dimensions
    for cell in t[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    for row in t.iter_rows(min_row=2, max_row=t.max_row, min_col=3, max_col=6):
        for cell in row:
            cell.number_format = MONEY_FORMAT
    for col in t.columns:
        letter = col[0].column_letter
        t.column_dimensions[letter].width = 24 if letter == 'A' else 18

    # Оформление листа "Сутки (00-24)"
    f.freeze_panes = 'B2'
    f.auto_filter.ref = f'A1:M{max(1, full_total_row_idx - 1)}'
    for cell in f[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')
    for row in f.iter_rows(min_row=2, max_row=full_total_row_idx, min_col=2, max_col=13):
        for cell in row:
            cell.number_format = MONEY_FORMAT
    for cell in f[full_total_row_idx]:
        cell.font = total_font
        cell.fill = total_fill
    for col in f.columns:
        letter = col[0].column_letter
        f.column_dimensions[letter].width = 16

    buf = io.BytesIO()
    w.save(buf)
    buf.seek(0)
    return buf


def main(argv=None):
    import argparse

    p = argparse.ArgumentParser(description='MVP учёта выручки смены автомойки и расчёта ЗП')
    sub = p.add_subparsers(dest='action', required=True)

    p_imp = sub.add_parser('import', help='Импортировать платежи из .xlsx или .csv')
    p_imp.add_argument('file_path')

    p_shift = sub.add_parser('shift', help='Назначить сотрудника на дату')
    p_shift.add_argument('day')
    p_shift.add_argument('employee', nargs='+')

    p_unshift = sub.add_parser('unshift', help='Снять ручное назначение смены на дату')
    p_unshift.add_argument('day')

    p_dayoff = sub.add_parser('dayoff', help='Отметить день без сотрудника (выходной мойки)')
    p_dayoff.add_argument('day')

    p_emp = sub.add_parser('employee', help='Назначить основного сотрудника по умолчанию')
    p_emp.add_argument('employee', nargs='+')
    p_emp.add_argument('--since', default=None, help='Дата начала (YYYY-MM-DD)')

    sub.add_parser('employees', help='Показать список сотрудников')

    p_rep = sub.add_parser('report', help='Отчёт за день (YYYY-MM-DD)')
    p_rep.add_argument('day')

    p_exp = sub.add_parser('export', help='Выгрузить накопительный Excel за период')
    p_exp.add_argument('start')
    p_exp.add_argument('end')
    p_exp.add_argument('output')

    args = p.parse_args(argv)
    if args.action == 'import':
        res = import_file_detailed(args.file_path)
        extra = f" (пропущено оплат бонусами: {res['skipped_bonus']})" if res['skipped_bonus'] else ''
        print(f"Импортировано записей: {res['imported']}{extra}")
    elif args.action == 'shift':
        emp = shift(args.day, ' '.join(args.employee))
        print(f'Смена {args.day}: назначен {emp}')
    elif args.action == 'unshift':
        unshift(args.day)
        print(f'Ручное назначение на {args.day} снято')
    elif args.action == 'dayoff':
        day_off(args.day)
        print(f'День {args.day} отмечен как смена без сотрудника')
    elif args.action == 'employee':
        emp, since = set_default_employee(' '.join(args.employee), since_day=args.since)
        print(f'Основной сотрудник: {emp} (действует с {since})')
    elif args.action == 'employees':
        info = list_employees()
        print('Сотрудники:', ', '.join(info['employees']) if info['employees'] else 'нет')
        print('Основной на смене:', info['default'] or 'не задан')
    elif args.action == 'report':
        print(daily_text(report(args.day)))
    elif args.action == 'export':
        data = export(args.start, args.end).read()
        with open(args.output, 'wb') as out:
            out.write(data)
        print(f'Отчёт сохранён: {args.output}')


if __name__ == '__main__':
    main()
