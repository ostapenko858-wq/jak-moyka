import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

import app
import bot
import taxcom


class FakeTaxcomClient:
    def __init__(self, outlets, kkts_by_outlet, shifts_by_fn, docs_by_fn_shift, doc_info_by_fn_fd):
        self.outlets = outlets
        self.kkts_by_outlet = kkts_by_outlet
        self.shifts_by_fn = shifts_by_fn
        self.docs_by_fn_shift = docs_by_fn_shift
        self.doc_info_by_fn_fd = doc_info_by_fn_fd
        self.doc_info_calls = []

    def authenticate(self):
        return 'fake-token'

    def list_outlets(self, pn=1, ps=100):
        return {'records': self.outlets if pn == 1 else []}

    def list_kkts(self, outlet_id, pn=1, ps=100):
        return {'records': self.kkts_by_outlet.get(outlet_id, []) if pn == 1 else []}

    def list_shifts(self, fn, begin_dt, end_dt, pn=1, ps=100):
        return {'records': self.shifts_by_fn.get(fn, []) if pn == 1 else []}

    def list_documents(self, fn, shift_number, doc_type=None, pn=1, ps=100):
        docs = self.docs_by_fn_shift.get((fn, shift_number), [])
        return {'records': docs if pn == 1 else []}

    def get_document_info(self, fn, fd):
        self.doc_info_calls.append((fn, fd))
        return self.doc_info_by_fn_fd[(fn, fd)]


class TaxcomIntegrationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, 'test_taxcom.db')
        self._old_db = os.environ.get('DB_PATH')
        self._old_amap = os.environ.get('TAXCOM_AUTOMATE_MAP')
        os.environ['DB_PATH'] = self.db_path
        os.environ.pop('TAXCOM_AUTOMATE_MAP', None)

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop('DB_PATH', None)
        else:
            os.environ['DB_PATH'] = self._old_db
        if self._old_amap is None:
            os.environ.pop('TAXCOM_AUTOMATE_MAP', None)
        else:
            os.environ['TAXCOM_AUTOMATE_MAP'] = self._old_amap
        self.tmpdir.cleanup()

    def _build_fake_client(self):
        outlets = [{'id': 'out-1', 'name': 'Без торговой точки'}]
        kkts = {
            'out-1': [
                {'name': '193/21.07.25 ЗН 52 1', 'fnFactoryNumber': '7381440901015209'},
                {'name': '193/21.07.25 ЗН 52 2', 'fnFactoryNumber': '7385440900098844'},
                {'name': '0169620128010780', 'fnFactoryNumber': '7381441001423953'},
            ]
        }
        shifts = {
            '7381440901015209': [{'shiftNumber': 30}],
            '7385440900098844': [{'shiftNumber': 30}],
            '7381441001423953': [{'shiftNumber': 36}],
        }
        docs = {
            ('7381440901015209', 30): [
                # Открытие смены — должно игнорироваться
                {'documentType': '2', 'fdNumber': 776, 'dateTime': '2026-12-16T08:00:00', 'accountingType': None, 'cash': 0, 'electronic': 0},
                # Робот 1, безнал 300 ₽ в смену
                {'documentType': '3', 'fdNumber': 777, 'dateTime': '2026-12-16T10:15:00', 'accountingType': 'Income', 'cash': 0, 'electronic': 30000},
                # Робот 1, возврат 100 ₽ в смену
                {'documentType': '3', 'fdNumber': 778, 'dateTime': '2026-12-16T11:00:00', 'accountingType': 'IncomeReturn', 'cash': 0, 'electronic': 10000},
                # Робот 1, оплата полностью бонусами/неденежно (cash=0, electronic=0) — пропускается
                {'documentType': '3', 'fdNumber': 779, 'dateTime': '2026-12-16T12:00:00', 'accountingType': 'Income', 'cash': 0, 'electronic': 0},
            ],
            ('7385440900098844', 30): [
                # Робот 2, смешанная оплата 200 ₽ нал + 400 ₽ безнал
                {'documentType': '3', 'fdNumber': 667, 'dateTime': '2026-12-16T14:30:00', 'accountingType': 'Income', 'cash': 20000, 'electronic': 40000},
                # Расход — пропускается
                {'documentType': '3', 'fdNumber': 668, 'dateTime': '2026-12-16T15:00:00', 'accountingType': 'Expense', 'cash': 5000, 'electronic': 0},
            ],
            ('7381441001423953', 36): [
                # МСО ночной чек (04:32) — попадает в БД, но НЕ в рабочую смену 08:00–20:00
                {'documentType': '3', 'fdNumber': 2665, 'dateTime': '2026-12-16T04:32:00', 'accountingType': 'Income', 'cash': 10000, 'electronic': 0},
                # МСО дневной чек терминал d3be (150 ₽ безнал)
                {'documentType': '3', 'fdNumber': 2666, 'dateTime': '2026-12-16T09:10:00', 'accountingType': 'Income', 'cash': 0, 'electronic': 15000},
                # МСО дневной чек терминал 9ec9 (250 ₽ нал)
                {'documentType': '3', 'fdNumber': 2667, 'dateTime': '2026-12-16T13:45:00', 'accountingType': 'Income', 'cash': 25000, 'electronic': 0},
            ],
        }
        doc_info = {
            ('7381441001423953', 2665): {'document': {'1036': '9ec9'}},
            ('7381441001423953', 2666): {'document': {'1036': 'd3be'}},
            ('7381441001423953', 2667): {'document': {'1036': '9ec9'}},
        }
        return FakeTaxcomClient(outlets, kkts, shifts, docs, doc_info)

    def test_sync_taxcom_posts_refunds_night_dedup_and_cache(self):
        app.set_default_employee('Иван', since_day='2026-12-01')
        client = self._build_fake_client()

        res1 = taxcom.sync_taxcom(start_day='2026-12-16', end_day='2026-12-16', client=client)
        self.assertEqual(res1['kkts_count'], 3)
        self.assertEqual(res1['receipts_seen'], 7)
        self.assertEqual(res1['skipped_non_cash'], 1)
        self.assertEqual(res1['new_payments'], 7)  # R1(+300,-100), R2(cash 200, card 400), SELF(night 100, 150, 250)
        self.assertEqual(res1['in_shift'], 6)
        self.assertEqual(res1['night'], 1)
        self.assertEqual(res1['refunds'], 1)
        # DocumentInfo запрашивается для всех 3 чеков общей кассы МСО (дневных и ночного, чтобы суточный отчёт был точен по постам)
        self.assertEqual(res1['doc_info_calls'], 3)
        self.assertEqual(len(client.doc_info_calls), 3)

        rep = app.report('2026-12-16')
        # В смену 08:00–20:00: R1 = 300-100 = 200 ₽, R2 = 200+400 = 600 ₽, МСО = 150+250 = 400 ₽ -> Итого 1200 ₽
        self.assertEqual(rep['total'], 120_000)
        # Полные сутки 00:00–24:00: смена 1200 ₽ + ночной МСО 100 ₽ = 1300 ₽
        self.assertEqual(rep['full_day_total'], 130_000)
        self.assertEqual(rep['night_total'], 10_000)
        self.assertEqual(rep['refunds'], -10_000)
        self.assertEqual(rep['posts']['R1'], 20_000)
        self.assertEqual(rep['posts']['R2'], 60_000)
        self.assertEqual(rep['posts']['S1'] + rep['posts']['S2'] + rep['posts']['S3'], 40_000)
        self.assertEqual(rep['full_day_posts']['S1'] + rep['full_day_posts']['S2'] + rep['full_day_posts']['S3'], 50_000)
        self.assertEqual(rep['methods']['cash'], 45_000)  # 200 (R2) + 250 (МСО)
        self.assertEqual(rep['methods']['card'], 75_000)  # 300 - 100 (R1) + 400 (R2) + 150 (МСО)
        # ЗП: 2000 + 8% от 1200 (96) = 2096 ₽
        self.assertEqual(rep['pay'], 209_600)

        # Повторная синхронизация: 0 новых платежей и 0 повторных вызовов DocumentInfo (всё из кэша!)
        res2 = taxcom.sync_taxcom(start_day='2026-12-16', end_day='2026-12-16', client=client)
        self.assertEqual(res2['new_payments'], 0)
        self.assertEqual(res2['doc_info_calls'], 0)
        self.assertEqual(len(client.doc_info_calls), 3)

        # Переопределение TAXCOM_AUTOMATE_MAP обновляет посты S1/S2 без повторных вызовов DocumentInfo
        os.environ['TAXCOM_AUTOMATE_MAP'] = 'd3be:S2,9ec9:S3'
        res3 = taxcom.sync_taxcom(start_day='2026-12-16', end_day='2026-12-16', client=client)
        self.assertEqual(res3['doc_info_calls'], 0)
        rep3 = app.report('2026-12-16')
        self.assertEqual(rep3['posts']['S2'], 15_000)
        self.assertEqual(rep3['posts']['S3'], 25_000)
        self.assertEqual(rep3['posts']['S1'], 0)
        self.assertEqual(rep3['full_day_posts']['S3'], 35_000)  # 250 день + 100 ночь (9ec9 -> S3)

    def test_kkt_role_fallback_on_fn_replacement(self):
        self.assertEqual(taxcom.resolve_kkt_role('9999999999999999', '193/21.07.25 ЗН 52 1', {}), 'R1')
        self.assertEqual(taxcom.resolve_kkt_role('9999999999999999', '193/21.07.25 ЗН 52 2', {}), 'R2')
        self.assertEqual(taxcom.resolve_kkt_role('9999999999999999', '0169620128010780', {}), 'SELF')

    def test_bot_has_sync_command_and_job(self):
        tg_app = bot.build_application(token='123456:TESTTOKEN')
        jobs = tg_app.job_queue.jobs()
        self.assertGreaterEqual(len(jobs), 2)

    def test_taxcom_client_retries_on_timeout_and_503(self):
        attempts = {'count': 0}

        def handler(request):
            attempts['count'] += 1
            if attempts['count'] == 1:
                raise httpx.ReadTimeout('The read operation timed out', request=request)
            if attempts['count'] == 2:
                return httpx.Response(503, text='Service Unavailable', request=request)
            if request.url.path.endswith('/Login'):
                return httpx.Response(200, json={'sessionToken': 'tok-123'}, request=request)
            return httpx.Response(200, json={'records': []}, request=request)

        cli = taxcom.TaxcomClient(
            integrator_id='id',
            login='user',
            password='pwd',
            retries=3,
            retry_backoff=0.0,
        )
        cli._client.close()
        cli._client = httpx.Client(transport=httpx.MockTransport(handler))
        try:
            token = cli.authenticate()
            self.assertEqual(token, 'tok-123')
            self.assertEqual(attempts['count'], 3)
        finally:
            cli.close()

    def test_daily_sync_retry_sends_updated_report_when_receipts_arrive(self):
        app.set_default_employee('Иван', since_day='2026-12-01')
        app.add_bot_user(111222, 'Владелец')
        day_str = '2026-12-20'

        # На момент 20:15 в базе только один чек на 1000 ₽
        with app.db() as conn:
            app._insert_payment(conn, 'taxcom', 'fn1:1:card', 'R1', f'{day_str}T12:00:00+03:00', 100_000, 'card')
        before_rep = app.report(day_str)

        async def fake_sync_adds_receipt(days=2, start_day=None, end_day=None):
            with app.db() as conn:
                app._insert_payment(conn, 'taxcom', 'fn1:2:card', 'R2', f'{day_str}T19:50:00+03:00', 112_500, 'card')
            return {'new_payments': 1}

        sent_messages = []

        async def fake_send_message(chat_id, text):
            sent_messages.append((chat_id, text))

        fake_context = SimpleNamespace(
            bot=SimpleNamespace(send_message=fake_send_message, send_document=AsyncMock()),
            job=SimpleNamespace(
                data={
                    'day': day_str,
                    'prev_total': before_rep['total'],
                    'prev_pay': before_rep['pay'],
                    'is_payday': False,
                    'start_s': '2026-12-16',
                    'end_s': day_str,
                    'attempt': 0,
                }
            ),
            job_queue=SimpleNamespace(run_once=lambda *a, **kw: None),
        )

        with patch.object(bot, '_admin_chat_ids', return_value=[]), \
             patch.object(bot, 'is_taxcom_configured', return_value=True), \
             patch.object(bot, '_run_taxcom_sync_locked', side_effect=fake_sync_adds_receipt):
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(bot._daily_sync_retry_job(fake_context))
            finally:
                loop.close()

        self.assertEqual(len(sent_messages), 1)
        cid, text = sent_messages[0]
        self.assertEqual(cid, 111222)
        self.assertIn('Обновлённый отчёт', text)
        # Выручка выросла на 1125 ₽ -> ЗП выросла на 90 ₽ (с 2080 до 2170 ₽)
        self.assertIn('2 170.00', text)
        self.assertIn('Полные сутки', text)

    def test_admin_vs_owner_menu_and_error_visibility(self):
        admin_kb = bot._main_menu(is_admin=True).keyboard
        owner_kb = bot._main_menu(is_admin=False).keyboard
        admin_btns = {b.text for row in admin_kb for b in row}
        owner_btns = {b.text for row in owner_kb for b in row}

        self.assertIn(bot.BTN_SYNC, admin_btns)
        self.assertIn(bot.BTN_USERS, admin_btns)
        self.assertNotIn(bot.BTN_SYNC, owner_btns)
        self.assertNotIn(bot.BTN_USERS, owner_btns)
        self.assertIn(bot.BTN_EXCEL, owner_btns)
        self.assertIn(bot.BTN_TODAY, owner_btns)

        # При ошибке Такском в daily_job предупреждение получает только админ (999), владелец (111222) — чистый отчёт
        app.set_default_employee('Иван', since_day='2026-12-01')
        app.add_bot_user(111222, 'Владелец')
        sent = {}

        async def fake_send(chat_id, text):
            sent[chat_id] = text

        fake_context = SimpleNamespace(
            bot=SimpleNamespace(send_message=fake_send, send_document=AsyncMock()),
            job_queue=SimpleNamespace(run_once=lambda *a, **kw: None),
        )
        with patch.object(bot, '_admin_chat_ids', return_value=[999]), \
             patch.object(bot, 'is_taxcom_configured', return_value=True), \
             patch.object(bot, '_sync_with_retry', side_effect=taxcom.TaxcomError('Ошибка авторизации Такском (HTTP 401)')):
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(bot.daily_job(fake_context))
            finally:
                loop.close()

        self.assertIn(999, sent)
        self.assertIn(111222, sent)
        self.assertIn('HTTP 401', sent[999])
        self.assertNotIn('HTTP 401', sent[111222])
        self.assertNotIn('Не удалось обновить чеки', sent[111222])
        self.assertIn('Полные сутки', sent[111222])


if __name__ == '__main__':
    unittest.main()
