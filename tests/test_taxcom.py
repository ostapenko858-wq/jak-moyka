import os
import tempfile
import unittest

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
        # DocumentInfo запрашивается ТОЛЬКО для 2 дневных чеков общей кассы МСО (ночной и R1/R2 пропускаются)
        self.assertEqual(res1['doc_info_calls'], 2)
        self.assertEqual(len(client.doc_info_calls), 2)

        rep = app.report('2026-12-16')
        # В смену 08:00–20:00: R1 = 300-100 = 200 ₽, R2 = 200+400 = 600 ₽, МСО = 150+250 = 400 ₽ -> Итого 1200 ₽
        self.assertEqual(rep['total'], 120_000)
        self.assertEqual(rep['refunds'], -10_000)
        self.assertEqual(rep['posts']['R1'], 20_000)
        self.assertEqual(rep['posts']['R2'], 60_000)
        self.assertEqual(rep['posts']['S1'] + rep['posts']['S2'] + rep['posts']['S3'], 40_000)
        self.assertEqual(rep['methods']['cash'], 45_000)  # 200 (R2) + 250 (МСО)
        self.assertEqual(rep['methods']['card'], 75_000)  # 300 - 100 (R1) + 400 (R2) + 150 (МСО)
        # ЗП: 2000 + 8% от 1200 (96) = 2096 ₽
        self.assertEqual(rep['pay'], 209_600)

        # Повторная синхронизация: 0 новых платежей и 0 повторных вызовов DocumentInfo (всё из кэша!)
        res2 = taxcom.sync_taxcom(start_day='2026-12-16', end_day='2026-12-16', client=client)
        self.assertEqual(res2['new_payments'], 0)
        self.assertEqual(res2['doc_info_calls'], 0)
        self.assertEqual(len(client.doc_info_calls), 2)

        # Переопределение TAXCOM_AUTOMATE_MAP обновляет посты S1/S2 без повторных вызовов DocumentInfo
        os.environ['TAXCOM_AUTOMATE_MAP'] = 'd3be:S2,9ec9:S3'
        res3 = taxcom.sync_taxcom(start_day='2026-12-16', end_day='2026-12-16', client=client)
        self.assertEqual(res3['doc_info_calls'], 0)
        rep3 = app.report('2026-12-16')
        self.assertEqual(rep3['posts']['S2'], 15_000)
        self.assertEqual(rep3['posts']['S3'], 25_000)
        self.assertEqual(rep3['posts']['S1'], 0)

    def test_kkt_role_fallback_on_fn_replacement(self):
        self.assertEqual(taxcom.resolve_kkt_role('9999999999999999', '193/21.07.25 ЗН 52 1', {}), 'R1')
        self.assertEqual(taxcom.resolve_kkt_role('9999999999999999', '193/21.07.25 ЗН 52 2', {}), 'R2')
        self.assertEqual(taxcom.resolve_kkt_role('9999999999999999', '0169620128010780', {}), 'SELF')

    def test_bot_has_sync_command_and_job(self):
        tg_app = bot.build_application(token='123456:TESTTOKEN')
        jobs = tg_app.job_queue.jobs()
        self.assertGreaterEqual(len(jobs), 2)


if __name__ == '__main__':
    unittest.main()
