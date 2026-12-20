import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dt_time, timedelta

import httpx

from app import POSTS, TZ, _insert_payment, daily_text, db, load_dotenv, report

DEFAULT_BASE_URL = 'https://api-lk-ofd.taxcom.ru/API/v2'
TAXCOM_SOURCE = 'taxcom'
SELF_POSTS = ('S1', 'S2', 'S3')
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Дефолтная привязка ФН комплекса (можно переопределить через TAXCOM_FN_POST_MAP в .env)
DEFAULT_FN_POST_MAP = {
    '7381440901015209': 'R1',  # 193/21.07.25 ЗН 52 1 (Робот 1)
    '7385440900098844': 'R2',  # 193/21.07.25 ЗН 52 2 (Робот 2)
    '7381441001423953': 'SELF',  # 0169620128010780 (Посты самообслуживания S1–S3)
}


class TaxcomError(RuntimeError):
    """Ошибка при обращении к API Такском-ОФД."""


def _parse_kv_env(raw):
    result = {}
    for chunk in (raw or '').split(','):
        chunk = chunk.strip()
        if not chunk:
            continue
        sep = ':' if ':' in chunk else ('=' if '=' in chunk else None)
        if not sep:
            continue
        k, v = chunk.split(sep, 1)
        k = k.strip()
        v = v.strip().upper()
        if k and v:
            result[k] = v
    return result


def load_taxcom_config():
    load_dotenv(override=False)
    base_url = (os.getenv('TAXCOM_BASE_URL') or DEFAULT_BASE_URL).rstrip('/')
    integrator_id = (os.getenv('TAXCOM_INTEGRATOR_ID') or '').strip()
    login = (os.getenv('TAXCOM_LOGIN') or '').strip()
    password = (os.getenv('TAXCOM_PASSWORD') or '').strip()
    fn_post_map = dict(DEFAULT_FN_POST_MAP)
    fn_post_map.update(_parse_kv_env(os.getenv('TAXCOM_FN_POST_MAP')))
    automate_map = {k.lower(): v for k, v in _parse_kv_env(os.getenv('TAXCOM_AUTOMATE_MAP')).items() if v in POSTS}
    proxy = (os.getenv('TAXCOM_PROXY') or '').strip() or None
    direct = (os.getenv('TAXCOM_DIRECT') or '').strip().lower() in ('1', 'true', 'yes', 'on')
    return {
        'base_url': base_url,
        'integrator_id': integrator_id,
        'login': login,
        'password': password,
        'fn_post_map': fn_post_map,
        'automate_map': automate_map,
        'proxy': proxy,
        'direct': direct,
    }


def is_taxcom_configured():
    cfg = load_taxcom_config()
    return bool(cfg['integrator_id'] and cfg['login'] and cfg['password'])


def _extract_records(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ('records', 'items', 'outlets', 'kkts', 'shifts', 'documents', 'data'):
            val = payload.get(key)
            if isinstance(val, list):
                return val
    return []


def _ensure_taxcom_tables(conn):
    conn.execute(
        'CREATE TABLE IF NOT EXISTS taxcom_automates('
        'code TEXT PRIMARY KEY, post TEXT NOT NULL, first_seen TEXT NOT NULL)'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS taxcom_receipt_cache('
        'fn TEXT NOT NULL, fd INTEGER NOT NULL, automate_code TEXT, '
        'PRIMARY KEY(fn, fd))'
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS taxcom_sync_state('
        'key TEXT PRIMARY KEY, value TEXT)'
    )


def get_last_sync_info():
    with db() as conn:
        _ensure_taxcom_tables(conn)
        rows = dict(conn.execute('SELECT key, value FROM taxcom_sync_state').fetchall())
    return rows


def resolve_kkt_role(fn, kkt_name='', fn_post_map=None):
    """Определяет роль кассы: 'R1', 'R2', 'S1'..'S3' или 'SELF' (общая касса МСО)."""
    fn_str = str(fn or '').strip()
    mapping = fn_post_map if fn_post_map is not None else load_taxcom_config()['fn_post_map']
    if fn_str in mapping:
        val = mapping[fn_str].upper()
        if val in POSTS or val == 'SELF':
            return val
    name_low = str(kkt_name or '').strip().lower()
    m_zn = re.search(r'зн\s*52\s*([12])\b', name_low)
    if m_zn:
        return f'R{m_zn.group(1)}'
    m_rob = re.search(r'(?:робот|robot)\s*№?\s*([12])\b', name_low)
    if m_rob:
        return f'R{m_rob.group(1)}'
    return 'SELF'


def _resolve_automate_post(conn, automate_code, env_automate_map):
    code = str(automate_code or '').strip().lower()
    if not code:
        return 'S1'
    if code in env_automate_map:
        post = env_automate_map[code]
        conn.execute(
            'INSERT INTO taxcom_automates(code, post, first_seen) VALUES(?, ?, ?) '
            'ON CONFLICT(code) DO UPDATE SET post=excluded.post',
            (code, post, datetime.now(TZ).isoformat()),
        )
        return post
    row = conn.execute('SELECT post FROM taxcom_automates WHERE code = ?', (code,)).fetchone()
    if row and row[0] in POSTS:
        return row[0]
    used_posts = {r[0] for r in conn.execute('SELECT post FROM taxcom_automates').fetchall()}
    chosen = next((p for p in SELF_POSTS if p not in used_posts), 'S3')
    conn.execute(
        'INSERT OR IGNORE INTO taxcom_automates(code, post, first_seen) VALUES(?, ?, ?)',
        (code, chosen, datetime.now(TZ).isoformat()),
    )
    return chosen


def _parse_taxcom_datetime(raw_dt):
    s = str(raw_dt or '').strip()
    if not s:
        raise TaxcomError('Пустая дата/время чека Такском')
    if s.endswith(('Z', 'z')):
        dt = datetime.fromisoformat(s[:-1] + '+00:00')
        return dt.astimezone(TZ)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def _receipt_sign(doc):
    acc = str(doc.get('accountingType') or '').strip().lower()
    if acc == 'income':
        return 1
    if acc == 'incomereturn':
        return -1
    if acc in ('expense', 'expensereturn'):
        return 0
    op_tag = doc.get('1054')
    if op_tag in (1, '1'):
        return 1
    if op_tag in (2, '2'):
        return -1
    return 0


class TaxcomClient:
    """Клиент API v2 Такском-ОФД (https://api-lk-ofd.taxcom.ru/API/v2)."""

    def __init__(
        self,
        integrator_id=None,
        login=None,
        password=None,
        base_url=None,
        timeout=60.0,
        proxy=None,
        retries=3,
        retry_backoff=2.0,
    ):
        cfg = load_taxcom_config()
        self.base_url = (base_url or cfg['base_url']).rstrip('/')
        self.integrator_id = (integrator_id or cfg['integrator_id']).strip()
        self.login_name = (login or cfg['login']).strip()
        self.password = (password or cfg['password']).strip()
        if not (self.integrator_id and self.login_name and self.password):
            raise TaxcomError(
                'Не заданы настройки Такском в .env (TAXCOM_INTEGRATOR_ID, TAXCOM_LOGIN, TAXCOM_PASSWORD)'
            )
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.retry_backoff = max(0.0, float(retry_backoff))
        self._session_token = None
        self._auth_lock = threading.Lock()
        http_timeout = timeout if isinstance(timeout, httpx.Timeout) else httpx.Timeout(timeout, connect=min(20.0, float(timeout)))
        client_kwargs = {
            'timeout': http_timeout,
            'limits': httpx.Limits(max_connections=12, max_keepalive_connections=12),
        }
        effective_proxy = proxy if proxy is not None else cfg['proxy']
        if effective_proxy:
            client_kwargs['proxy'] = effective_proxy
        elif cfg['direct']:
            client_kwargs['trust_env'] = False
        self._client = httpx.Client(**client_kwargs)

    def _request(self, method, url, **kwargs):
        last_exc = None
        for attempt in range(self.retries + 1):
            try:
                resp = self._client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.retries:
                    delay = self.retry_backoff * (2 ** attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise
            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < self.retries:
                delay = self.retry_backoff * (2 ** attempt)
                if delay > 0:
                    time.sleep(delay)
                continue
            return resp
        if last_exc is not None:
            raise last_exc
        raise TaxcomError(f'Не удалось выполнить {method} {url}')

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _base_headers(self, with_session=True):
        headers = {
            'Integrator-ID': self.integrator_id,
            'Accept': 'application/json',
        }
        if with_session:
            token = self._session_token
            if not token:
                token = self.authenticate()
            headers['Session-Token'] = token
        return headers

    def authenticate(self, force=False):
        with self._auth_lock:
            if self._session_token and not force:
                return self._session_token
            url = f'{self.base_url}/Login'
            headers = {
                'Integrator-ID': self.integrator_id,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            }
            body = {'login': self.login_name, 'password': self.password}
            resp = self._request('POST', url, headers=headers, json=body)
            if resp.status_code != 200:
                raise TaxcomError(f'Ошибка авторизации Такском (HTTP {resp.status_code}): {resp.text[:400]}')
            data = resp.json()
            token = data.get('sessionToken') or data.get('Session-Token') or data.get('token')
            if not token:
                raise TaxcomError(f'Такском не вернул sessionToken. Ключи ответа: {list(data.keys())}')
            self._session_token = token
            return token

    def _get(self, path, params=None, retry_auth=True):
        url = f'{self.base_url}{path}'
        resp = self._request('GET', url, headers=self._base_headers(with_session=True), params=params)
        if resp.status_code == 401 and retry_auth:
            self.authenticate(force=True)
            resp = self._request('GET', url, headers=self._base_headers(with_session=True), params=params)
        if resp.status_code != 200:
            raise TaxcomError(f'GET {path} вернул HTTP {resp.status_code}: {resp.text[:400]}')
        return resp.json()

    def list_outlets(self, pn=1, ps=100):
        return self._get('/OutletList', params={'pn': pn, 'ps': ps})

    def list_kkts(self, outlet_id, pn=1, ps=100):
        return self._get('/KKTList', params={'id': outlet_id, 'pn': pn, 'ps': ps})

    def list_shifts(self, fn, begin_dt, end_dt, pn=1, ps=100):
        begin_s = begin_dt.strftime('%Y-%m-%dT%H:%M:%S') if isinstance(begin_dt, datetime) else str(begin_dt)
        end_s = end_dt.strftime('%Y-%m-%dT%H:%M:%S') if isinstance(end_dt, datetime) else str(end_dt)
        return self._get(
            '/ShiftList',
            params={'fn': fn, 'begin': begin_s, 'end': end_s, 'pn': pn, 'ps': ps},
        )

    def list_documents(self, fn, shift_number, doc_type=None, pn=1, ps=100):
        params = {'fn': fn, 'shift': shift_number, 'pn': pn, 'ps': ps}
        if doc_type is not None:
            params['type'] = doc_type
        return self._get('/DocumentList', params=params)

    def get_document_info(self, fn, fd):
        return self._get('/DocumentInfo', params={'fn': fn, 'fd': fd})

    def list_new_documents(self, last_id=None, agreement_number=None):
        params = {}
        if last_id is not None:
            params['id'] = last_id
        if agreement_number is not None:
            params['an'] = agreement_number
        return self._get('/NewDocuments', params=params)


def _iter_paginated(fetch_page, page_size=100):
    pn = 1
    while True:
        payload = fetch_page(pn, page_size)
        records = _extract_records(payload)
        if not records:
            break
        for rec in records:
            yield rec
        if len(records) < page_size:
            break
        pn += 1


def sync_taxcom(days=3, start_day=None, end_day=None, client=None):
    """Синхронизирует фискальные чеки из Такском-ОФД в SQLite таблицу payments.

    По умолчанию забирает последние `days` календарных дней (включая сегодня).
    Безопасно для повторного запуска (полная дедупликация по (source='taxcom', id='{fn}:{fd}:{method}')).
    """
    cfg = load_taxcom_config()
    now = datetime.now(TZ)
    end_d = date.fromisoformat(end_day) if end_day else now.date()
    if start_day:
        start_d = date.fromisoformat(start_day)
    else:
        span = max(1, int(days))
        start_d = end_d - timedelta(days=span - 1)
    if end_d < start_d:
        raise ValueError('Конечная дата меньше начальной')

    # Смены ККТ могут открываться накануне вечером и длиться до 24 часов — берём запас -1 день
    shift_begin = datetime.combine(start_d - timedelta(days=1), dt_time(0, 0, 0))
    shift_end = datetime.combine(end_d, dt_time(23, 59, 59))

    own_client = client is None
    cli = client or TaxcomClient()
    try:
        cli.authenticate()

        # Собираем все активные ККТ по всем торговым точкам
        kkts = []
        seen_fns = set()
        for outlet in _iter_paginated(lambda pn, ps: cli.list_outlets(pn=pn, ps=ps)):
            oid = outlet.get('id') or outlet.get('outletId')
            if not oid:
                continue
            for kkt in _iter_paginated(lambda pn, ps, _oid=oid: cli.list_kkts(_oid, pn=pn, ps=ps)):
                fn = str(kkt.get('fnFactoryNumber') or kkt.get('fn') or kkt.get('fnNumber') or '').strip()
                if not fn or fn in seen_fns:
                    continue
                seen_fns.add(fn)
                kkts.append(kkt)

        # Загружаем кэш (fn, fd) -> automate_code и существующие ID платежей
        with db() as conn:
            _ensure_taxcom_tables(conn)
            cached_automates = {
                (r[0], int(r[1])): (r[2] or '')
                for r in conn.execute('SELECT fn, fd, automate_code FROM taxcom_receipt_cache').fetchall()
            }
            existing_ids = {
                r[0]
                for r in conn.execute('SELECT id FROM payments WHERE source = ?', (TAXCOM_SOURCE,)).fetchall()
            }

        pending_payments = []  # (pid, post, ts_iso, amount, method, is_in_shift, is_refund, day_iso)
        new_cache_entries = []  # (fn, fd, automate_code)
        receipts_seen = 0
        skipped_non_cash = 0
        doc_info_calls = 0

        # Первый проход: собираем чеки из Такском (сетевые запросы вне транзакции SQLite)
        raw_entries = []
        missing_self_docs = []  # (fn, fd) для дневных чеков МСО, которых ещё нет в кэше
        missing_self_seen = set()

        for kkt in kkts:
            fn = str(kkt.get('fnFactoryNumber') or kkt.get('fn') or kkt.get('fnNumber')).strip()
            kkt_name = kkt.get('name') or ''
            role = resolve_kkt_role(fn, kkt_name, cfg['fn_post_map'])

            shifts = list(_iter_paginated(lambda pn, ps, _fn=fn: cli.list_shifts(_fn, shift_begin, shift_end, pn=pn, ps=ps)))
            for sh in shifts:
                shift_num = sh.get('shiftNumber') if sh.get('shiftNumber') is not None else sh.get('shift')
                if shift_num is None:
                    continue
                docs = _iter_paginated(
                    lambda pn, ps, _fn=fn, _sn=shift_num: cli.list_documents(_fn, _sn, doc_type=3, pn=pn, ps=ps)
                )
                for doc in docs:
                    if str(doc.get('documentType', '3')) != '3':
                        continue
                    sign = _receipt_sign(doc)
                    if sign == 0:
                        continue
                    dt_val = _parse_taxcom_datetime(doc.get('dateTime'))
                    if not (start_d <= dt_val.date() <= end_d):
                        continue

                    receipts_seen += 1
                    fd = int(doc.get('fdNumber') or doc.get('fd'))
                    cash_kop = int(doc.get('cash') or 0)
                    ecash_kop = int(doc.get('electronic') or 0)
                    if cash_kop <= 0 and ecash_kop <= 0:
                        skipped_non_cash += 1
                        continue

                    in_shift = dt_time(8, 0) <= dt_val.time() < dt_time(20, 0)
                    if role == 'SELF' and in_shift and (fn, fd) not in cached_automates and (fn, fd) not in missing_self_seen:
                        missing_self_seen.add((fn, fd))
                        missing_self_docs.append((fn, fd))

                    raw_entries.append((fn, fd, role, dt_val, sign, cash_kop, ecash_kop))

        # Параллельно догружаем тег 1036 (номер поста МСО) только для новых дневных чеков общей кассы
        if missing_self_docs:
            def _fetch_automate(pair):
                _fn, _fd = pair
                info = cli.get_document_info(_fn, _fd)
                inner = info.get('document') if isinstance(info, dict) else {}
                return _fn, _fd, str((inner or {}).get('1036') or '').strip().lower()

            workers = min(4, len(missing_self_docs))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for _fn, _fd, automate_code in pool.map(_fetch_automate, missing_self_docs):
                    doc_info_calls += 1
                    cached_automates[(_fn, _fd)] = automate_code
                    new_cache_entries.append((_fn, _fd, automate_code))

        # Второй проход: атомарная запись в SQLite
        new_count = 0
        updated_count = 0
        in_shift_count = 0
        night_count = 0
        refunds_count = 0
        shift_days_set = set()

        with db() as conn:
            _ensure_taxcom_tables(conn)
            for fn, fd, automate_code in new_cache_entries:
                conn.execute(
                    'INSERT OR REPLACE INTO taxcom_receipt_cache(fn, fd, automate_code) VALUES(?, ?, ?)',
                    (fn, fd, automate_code),
                )

            for fn, fd, role, dt_val, sign, cash_kop, ecash_kop in raw_entries:
                automate_code = cached_automates.get((fn, fd), '') if role == 'SELF' else None
                post = _resolve_automate_post(conn, automate_code, cfg['automate_map']) if role == 'SELF' else role
                in_shift = dt_time(8, 0) <= dt_val.time() < dt_time(20, 0)
                day_iso = dt_val.date().isoformat()
                ts_iso = dt_val.isoformat()

                for method, kop in (('cash', cash_kop), ('card', ecash_kop)):
                    if kop <= 0:
                        continue
                    amount = kop * sign
                    pid = f'{fn}:{fd}:{method}'
                    if pid in existing_ids:
                        updated_count += 1
                    else:
                        new_count += 1
                        existing_ids.add(pid)
                    _insert_payment(conn, TAXCOM_SOURCE, pid, post, ts_iso, amount, method)
                    pending_payments.append((pid, post, ts_iso, amount, method))
                    if in_shift:
                        in_shift_count += 1
                        shift_days_set.add(day_iso)
                    else:
                        night_count += 1
                    if sign < 0:
                        refunds_count += 1

            synced_at = datetime.now(TZ).isoformat()
            conn.execute(
                'INSERT OR REPLACE INTO taxcom_sync_state(key, value) VALUES(?, ?)',
                ('last_sync_at', synced_at),
            )
            conn.execute(
                'INSERT OR REPLACE INTO taxcom_sync_state(key, value) VALUES(?, ?)',
                ('last_sync_range', f'{start_d.isoformat()}..{end_d.isoformat()}'),
            )
            automate_map_rows = dict(
                conn.execute('SELECT code, post FROM taxcom_automates ORDER BY post, code').fetchall()
            )

        return {
            'start_day': start_d.isoformat(),
            'end_day': end_d.isoformat(),
            'kkts_count': len(kkts),
            'receipts_seen': receipts_seen,
            'total_payments': len(pending_payments),
            'new_payments': new_count,
            'updated_payments': updated_count,
            'in_shift': in_shift_count,
            'night': night_count,
            'refunds': refunds_count,
            'skipped_non_cash': skipped_non_cash,
            'doc_info_calls': doc_info_calls,
            'shift_days': sorted(shift_days_set),
            'automate_map': automate_map_rows,
            'synced_at': synced_at,
        }
    finally:
        if own_client:
            cli.close()


def format_sync_summary(res):
    lines = [
        f"🔄 Синхронизация Такском-ОФД ({res['start_day']} — {res['end_day']})",
        f"• Касс опрошено: {res['kkts_count']} | чеков: {res['receipts_seen']}",
        f"• Оплат обработано: {res['total_payments']} (новых: {res['new_payments']})",
        f"• В смену 08:00–20:00: {res['in_shift']} | ночных: {res['night']}",
    ]
    if res.get('refunds'):
        lines.append(f"• Возвратов учтено: {res['refunds']}")
    if res.get('skipped_non_cash'):
        lines.append(f"• Неденежных/бонусных пропущено: {res['skipped_non_cash']}")
    amap = res.get('automate_map') or {}
    if amap:
        pairs = ', '.join(f'{code}→{post}' for code, post in amap.items())
        lines.append(f'• Терминалы МСО: {pairs}')
    return '\n'.join(lines)


def run_probe(days=3):
    """Диагностика подключения к Такском: точки, кассы, последние смены и пример чека."""
    with TaxcomClient() as client:
        client.authenticate()
        print('=== 1. Авторизация Такском: OK ===\n')

        outlets_raw = client.list_outlets()
        outlets = _extract_records(outlets_raw)
        print(f'=== 2. Торговые точки ({len(outlets)}) ===')
        print(json.dumps(outlets_raw, ensure_ascii=False, indent=2)[:4000])

        now = datetime.now(TZ)
        begin = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = now.replace(hour=23, minute=59, second=59, microsecond=0)

        all_kkts = []
        for o in outlets:
            oid = o.get('id') or o.get('outletId')
            if not oid:
                continue
            kkts_raw = client.list_kkts(oid)
            kkts = _extract_records(kkts_raw)
            print(f"\n=== 3. Кассы точки «{o.get('name')}» (id={oid}, найдено {len(kkts)}) ===")
            print(json.dumps(kkts_raw, ensure_ascii=False, indent=2)[:4000])
            for k in kkts:
                all_kkts.append((o, k))

        if not all_kkts:
            print('\nКассы не найдены.')
            return

        shown_receipt = 0
        for o, k in all_kkts:
            fn = k.get('fnFactoryNumber') or k.get('fn') or k.get('fnNumber')
            name = k.get('name') or k.get('kktRegNumber') or fn
            print(f'\n=== 4. Смены кассы «{name}» (ФН={fn}) за {days} дн. ===')
            if not fn:
                continue
            shifts_raw = client.list_shifts(fn, begin, end)
            shifts = _extract_records(shifts_raw)
            print(f'  Найдено смен: {len(shifts)}')
            if not shifts:
                continue
            last_shift = shifts[-1]
            print('  Последняя смена:', json.dumps(last_shift, ensure_ascii=False))
            shift_num = last_shift.get('shiftNumber') or last_shift.get('shift') or last_shift.get('number')
            if shift_num is None:
                continue
            docs_raw = client.list_documents(fn, shift_num, pn=1, ps=10)
            docs = _extract_records(docs_raw)
            print(f'  Документов в смене #{shift_num} (первые 10): {len(docs)}')
            for d in docs[:3]:
                print('   -', json.dumps(d, ensure_ascii=False)[:300])
            if shown_receipt < 2:
                for d in docs:
                    fd = d.get('fdNumber') or d.get('fd') or d.get('fiscalDocumentNumber')
                    dtype = d.get('documentType') if 'documentType' in d else d.get('type')
                    if fd and (dtype in (3, '3', 'Receipt', 'FiscalReceipt', None) or 'чек' in str(dtype).lower()):
                        info = client.get_document_info(fn, fd)
                        print(f'\n=== 5. Пример чека (ФН={fn}, ФД={fd}) ===')
                        print(json.dumps(info, ensure_ascii=False, indent=2)[:4500])
                        shown_receipt += 1
                        break


def run_probe_fn(fn, days=3, sample_count=5):
    """Показать несколько примеров чеков (DocumentInfo) для конкретного ФН."""
    with TaxcomClient() as client:
        client.authenticate()
        now = datetime.now(TZ)
        begin = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = now.replace(hour=23, minute=59, second=59, microsecond=0)
        shifts = _extract_records(client.list_shifts(fn, begin, end))
        print(f'ФН={fn}: найдено смен за {days} дн. — {len(shifts)}')
        if not shifts:
            return
        last_shift = shifts[-1]
        shift_num = last_shift.get('shiftNumber') or last_shift.get('shift')
        docs = _extract_records(client.list_documents(fn, shift_num, doc_type=3, pn=1, ps=30))
        print(f'Смена #{shift_num}: чеков в выборке — {len(docs)}')
        shown = 0
        for d in docs:
            fd = d.get('fdNumber') or d.get('fd')
            if not fd:
                continue
            info = client.get_document_info(fn, fd)
            doc = info.get('document') or {}
            items = doc.get('1059') or []
            item_names = [it.get('1030') for it in items if isinstance(it, dict)]
            print(
                f'  ФД={fd} | dt={doc.get("1012")} | op={doc.get("1054")} '
                f'| cash={doc.get("1031")} ecash={doc.get("1081")} '
                f'| tag1036={doc.get("1036")!r} | items={item_names!r}'
            )
            if shown == 0:
                print('  Полный JSON первого чека:')
                print(json.dumps(info, ensure_ascii=False, indent=2)[:3500])
            shown += 1
            if shown >= sample_count:
                break


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'sync'
    if cmd == 'probe':
        run_probe(days=int(sys.argv[2]) if len(sys.argv) > 2 else 3)
    elif cmd == 'probe-fn' and len(sys.argv) >= 3:
        run_probe_fn(sys.argv[2], days=int(sys.argv[3]) if len(sys.argv) > 3 else 3)
    elif cmd == 'sync':
        days_arg = int(sys.argv[2]) if len(sys.argv) > 2 else 3
        res = sync_taxcom(days=days_arg)
        print(format_sync_summary(res))
        print()
        today_iso = datetime.now(TZ).date().isoformat()
        print(daily_text(report(today_iso)))
    else:
        print('Использование: python taxcom.py [sync [days] | probe [days] | probe-fn <FN> [days]]')
        sys.exit(2)
