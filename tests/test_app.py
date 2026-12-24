import os
import tempfile
import unittest
from datetime import date
from openpyxl import load_workbook

import app
import bot


DEMO_CSV = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'demo.csv')


class CarwashMvpTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, 'test_carwash.db')
        os.environ['DB_PATH'] = self.db_path

    def tearDown(self):
        os.environ.pop('DB_PATH', None)
        self.tmpdir.cleanup()

    def test_demo_import_deduplication_and_shift_boundaries(self):
        cnt1 = app.import_csv(DEMO_CSV)
        cnt2 = app.import_csv(DEMO_CSV)
        self.assertEqual(cnt1, 7)
        self.assertEqual(cnt2, 7)

        with app.db() as c:
            stored = c.execute('SELECT COUNT(*) FROM payments').fetchone()[0]
        self.assertEqual(stored, 7)

        app.shift('2026-12-07', 'Иван')
        rep = app.report('2026-12-07')
        # Из 7 платежей в demo.csv: 07:59:59 (1000) и 20:00:00 (500) вне смены -> остаётся 27 000.00 ₽
        self.assertEqual(rep['total'], 2_700_000)
        self.assertEqual(rep['base'], 200_000)
        self.assertEqual(rep['bonus'], 216_000)
        self.assertEqual(rep['pay'], 416_000)
        self.assertEqual(rep['posts'], {'R1': 840_000, 'R2': 720_000, 'S1': 350_000, 'S2': 410_000, 'S3': 380_000})
        self.assertEqual(rep['methods'], {'cash': 410_000, 'card': 1_940_000, 'qr': 350_000})

    def test_utc_z_timestamps_and_validation(self):
        csv_path = os.path.join(self.tmpdir.name, 'utc.csv')
        with open(csv_path, 'w', encoding='utf-8') as f:
            f.write('source,id,post,timestamp,amount,method\n')
            # 05:00:00Z == 08:00:00+03:00 (входит в смену)
            f.write(' robot , 101 , r1 , 2026-12-07T05:00:00Z , 1000.50 , CARD \n')
            # 17:00:00Z == 20:00:00+03:00 (не входит в смену)
            f.write('wbs,102,S1,2026-12-07T17:00:00Z,500.00,qr\n')

        app.import_csv(csv_path)
        app.set_default_employee('Иван')
        rep = app.report('2026-12-07')
        self.assertEqual(rep['total'], 100_050)
        self.assertEqual(rep['bonus'], 8_004)
        self.assertEqual(rep['pay'], 208_004)

        # Пустой ID или неверный пост должны отклоняться атомарно
        bad_csv = os.path.join(self.tmpdir.name, 'bad.csv')
        with open(bad_csv, 'w', encoding='utf-8') as f:
            f.write('source,id,post,timestamp,amount,method\n')
            f.write('robot,,R1,2026-12-07T10:00:00,500,card\n')
        with self.assertRaises(ValueError):
            app.import_csv(bad_csv)

        mismatch_csv = os.path.join(self.tmpdir.name, 'mismatch.csv')
        with open(mismatch_csv, 'w', encoding='utf-8') as f:
            f.write('source,id,post,timestamp,amount,method\n')
            f.write('robot,999,S1,2026-12-07T10:00:00,500,card\n')
        with self.assertRaises(ValueError):
            app.import_csv(mismatch_csv)

    def test_non_burnable_base_rate_and_refunds(self):
        csv_path = os.path.join(self.tmpdir.name, 'refunds.csv')
        with open(csv_path, 'w', encoding='utf-8') as f:
            f.write('source,id,post,timestamp,amount,method\n')
            # День 1: выручка 3000 ₽, возврат -500 ₽ -> чистая 2500 ₽, 8% = 200 ₽, ЗП = 2200 ₽
            f.write('robot,1,R1,2026-12-05T10:00:00,3000,card\n')
            f.write('robot,2,R1,2026-12-05T11:00:00,-500,card\n')
            # День 2: выручка 300 ₽, возврат -1000 ₽ -> чистая -700 ₽, ставка несгораемая 2000 ₽, 8% = 0 ₽
            f.write('wbs,3,S1,2026-12-06T10:00:00,300,qr\n')
            f.write('wbs,4,S1,2026-12-06T12:00:00,-1000,qr\n')

        app.import_csv(csv_path)
        app.set_default_employee('Иван')

        rep1 = app.report('2026-12-05')
        self.assertEqual(rep1['total'], 250_000)
        self.assertEqual(rep1['refunds'], -50_000)
        self.assertEqual(rep1['refunds_count'], 1)
        self.assertEqual(rep1['base'], 200_000)
        self.assertEqual(rep1['bonus'], 20_000)
        self.assertEqual(rep1['pay'], 220_000)
        self.assertIn('Возвраты: -500.00 ₽', app.daily_text(rep1))

        rep2 = app.report('2026-12-06')
        self.assertEqual(rep2['total'], -70_000)
        self.assertEqual(rep2['base'], 200_000)
        self.assertEqual(rep2['bonus'], 0)
        self.assertEqual(rep2['pay'], 200_000)

    def test_default_employee_two_shift_workers_and_future_days(self):
        # Первый сотрудник назначается один раз и автоматически получает ставку за все прошедшие дни
        app.add_employee('Иван')
        # Добавляем второго сотрудника-сменщика (не затирая основного)
        app.add_employee('Пётр')
        # В конкретный день на смену выходит Пётр (и проверяем регистронезависимость имени "пётр ")
        app.shift('2026-12-03', ' пётр ')
        # Один день мойка была на ТО без сотрудника
        app.day_off('2026-12-04')

        # Проверяем расчёт за 1..15 декабря, если сегодня 2026-12-05 (будущие дни 6..15 не должны начисляться авансом)
        with app.db() as c:
            reports = [app._report_with_conn(c, f'2026-12-{d:02d}', today_date=date(2026, 12, 5)) for d in range(1, 16)]

        summary, unassigned_days, _ = app.summarize_period(reports)
        self.assertEqual(unassigned_days, 0)
        # 1, 2, 5 декабря -> Иван (3 смены = 6 000 ₽)
        self.assertEqual(summary['Иван']['shifts'], 3)
        self.assertEqual(summary['Иван']['pay'], 600_000)
        # 3 декабря -> Пётр (1 смена = 2 000 ₽)
        self.assertEqual(summary['Пётр']['shifts'], 1)
        self.assertEqual(summary['Пётр']['pay'], 200_000)
        # 6..15 декабря -> будущие дни, не начислены
        for r in reports[5:]:
            self.assertFalse(r['worked'])
            self.assertEqual(r['pay'], 0)

    def test_excel_export_structure_and_formula_safety(self):
        app.import_csv(DEMO_CSV)
        app.shift('2026-12-07', '=Иван')
        buf = app.export('2026-12-07', '2026-12-08')
        wb = load_workbook(buf)
        self.assertEqual(wb.sheetnames, ['Смены', 'Итоги', 'Сутки (00-24)'])

        ws_shifts = wb['Смены']
        self.assertEqual(ws_shifts['B2'].value, "'=Иван")
        self.assertEqual(ws_shifts['C2'].value, 27000.0)
        self.assertEqual(ws_shifts['C2'].number_format, '#,##0.00')
        self.assertEqual(ws_shifts['G2'].value, 4160.0)
        # Итоговая строка
        self.assertEqual(ws_shifts['A4'].value, 'ИТОГО')
        self.assertEqual(ws_shifts['G4'].value, 4160.0)

        ws_totals = wb['Итоги']
        self.assertEqual(ws_totals['A2'].value, "'=Иван")
        self.assertEqual(ws_totals['B2'].value, 1)
        self.assertEqual(ws_totals['F2'].value, 4160.0)

        ws_full = wb['Сутки (00-24)']
        self.assertEqual(ws_full['A2'].value, '2026-12-07')
        self.assertEqual(ws_full['C2'].value, 27000.0)  # Смена 08-20
        self.assertGreaterEqual(ws_full['B2'].value, ws_full['C2'].value)  # Всего за сутки >= смены
        self.assertEqual(ws_full['A4'].value, 'ИТОГО')

    def test_xlsx_cabinet_import_bonuses_dedup_and_self_report_guard(self):
        from datetime import datetime, time as dt_time
        from openpyxl import Workbook

        # 1. Выгрузка в стиле личного кабинета (с шапкой-заголовком, русскими названиями, бонусами и строкой Итого)
        xlsx_cabinet = os.path.join(self.tmpdir.name, 'wbs_robot_cabinet.xlsx')
        wb = Workbook()
        ws = wb.active
        ws.title = 'Отчет по операциям'
        ws.append(['Отчёт по автомойке за 08.12.2026'])
        ws.append([])
        ws.append(['Дата и время', 'Пост', 'Способ оплаты', 'Сумма, руб.', 'Статус'])
        ws.append(['08.12.2026 09:15:00', 'Робот №1', 'Банковской картой', '1 200,00 ₽', 'Успешно'])
        ws.append([datetime(2026, 12, 8, 12, 30, 0), 'Пост № 2', 'Наличными', 400, 'Оплачен'])
        ws.append(['08.12.2026 14:00:00', 'Пост № 3', 'СБП', '350,50', 'Успешно'])
        ws.append(['08.12.2026 15:00:00', 'Пост № 2', 'Бонусами', 300, 'Успешно'])  # Бонусы пропускаются!
        ws.append(['08.12.2026 16:00:00', 'Робот 2', 'Банковская карта', 200, 'Возврат'])  # Возврат -> -200
        ws.append(['08.12.2026 17:00:00', 'Робот 2', 'Банковская карта', 900, 'Отменен'])  # Отмена пропускается!
        ws.append(['08.12.2026 21:30:00', 'Пост № 1', 'Наличными', 500, 'Успешно'])  # Ночь -> вне смены
        ws.append(['Итого:', '', '', 3850.50, ''])
        wb.save(xlsx_cabinet)

        res1 = app.import_file_detailed(xlsx_cabinet)
        res2 = app.import_file_detailed(xlsx_cabinet)  # Повторная загрузка того же файла без ID не двоит выручку!
        self.assertEqual(res1['imported'], 5)
        self.assertEqual(res1['skipped_bonus'], 1)
        self.assertEqual(res2['imported'], 5)

        app.set_default_employee('Иван')
        rep = app.report('2026-12-08')
        # В смене: 1200.00 + 400.00 + 350.50 - 200.00 = 1750.50 ₽ (175 050 коп.)
        self.assertEqual(rep['total'], 175_050)
        self.assertEqual(rep['refunds'], -20_000)

        # 2. Выгрузка с раздельными колонками оплат (Дата | Время | Пост | Наличные | Карта | СБП | Бонусы)
        xlsx_split = os.path.join(self.tmpdir.name, 'split_cols.xlsx')
        wb2 = Workbook()
        ws2 = wb2.active
        ws2.append(['Дата', 'Время', 'Пост', 'Наличные', 'Банковская карта', 'СБП', 'Бонусы'])
        ws2.append([date(2026, 12, 9), dt_time(10, 0, 0), 'Пост 1', 200, 0, 0, 0])
        ws2.append(['09.12.2026', '11:30', 'Робот 1', 0, 800, 0, 100])
        wb2.save(xlsx_split)

        res_split = app.import_file_detailed(xlsx_split)
        self.assertEqual(res_split['imported'], 2)
        self.assertEqual(res_split['skipped_bonus'], 1)
        self.assertEqual(app.report('2026-12-09')['total'], 100_000)

        # 3. Защита от случайной загрузки собственного зарплатного отчёта report.xlsx
        own_report = os.path.join(self.tmpdir.name, 'own_report.xlsx')
        with open(own_report, 'wb') as out:
            out.write(app.export('2026-12-08', '2026-12-09').read())
        with self.assertRaises(ValueError):
            app.import_file_detailed(own_report)

    def test_real_wbs_group_export_csv_and_xlsx(self):
        import csv as csv_mod
        from openpyxl import Workbook

        wbs_csv_text = '\n'.join([
            'Дата и время событий,Тип события,Детали,Способ оплаты,Финансы,Старт программы,Время выезда,Устройство,fiscalQr',
            '2026-12-09 09:55,Мойка самообслуживания,"Стоимость мойки: 50.00 руб.",Наличные: 50<br>Безнал: 0.00<br>Оплата по QR: 0.00,Внесено: 50 руб.<br>Реализация: 50,2026-12-09 09:55:33,2026-12-09 09:56:26,"СБС25-535 ООО ""ТУРИСТИЧЕСКАЯ ТУЛА"" Ультра пост 1",https://cheques-lk.orangedata.ru/325203284710/26748238',
            '2026-12-09 09:42,Мойка самообслуживания,"Стоимость мойки: 120.00 руб.",Наличные: 0.00<br>Безнал: 120<br>Оплата по QR: 0.00,Внесено: 120 руб.<br>Реализация: 120,2026-12-09 09:42:27,2026-12-09 09:44:37,"СБС25-535 ООО ""ТУРИСТИЧЕСКАЯ ТУЛА"" Ультра пост 2",https://cheques-lk.orangedata.ru/325203284710/26747479',
            '2026-12-08 19:46,Мойка самообслуживания,"Стоимость мойки: 100.00 руб.",Наличные: 0.00<br>Безнал: 0.00<br>Оплата по QR: 100,Внесено: 100 руб.<br>Реализация: 100,2026-12-08 19:46:11,2026-12-08 19:47:42,"СБС25-535 ООО ""ТУРИСТИЧЕСКАЯ ТУЛА"" Ультра пост 1",https://cheques-lk.orangedata.ru/325203284710/26724493',
            '2026-12-08 19:42,Мойка самообслуживания,"Стоимость мойки: 100.00 руб.",Наличные: 100<br>Безнал: 0.00<br>Оплата по QR: 0.00,Внесено: 100 руб.<br>Реализация: 100,2026-12-08 19:42:31,2026-12-08 19:50:49,"СБС25-535 ООО ""ТУРИСТИЧЕСКАЯ ТУЛА"" Ультра пост 3",https://cheques-lk.orangedata.ru/325203284710/26724294',
            '2026-12-08 17:31,Мойка самообслуживания,"Стоимость мойки: 100.00 руб.",Наличные: 0.00<br>Безнал: 0.00<br>Оплата по QR: 0.00<br>Бонусный аккаунт: 100,Внесено: 100 руб.<br>Оплачено с номера лояльности: +7 953 194 98 54<br>Реализация: 100,2026-12-08 17:31:10,2026-12-08 17:33:01,"СБС25-535 ООО ""ТУРИСТИЧЕСКАЯ ТУЛА"" Ультра пост 1",',
            '2026-12-08 21:57,Мойка самообслуживания,"Стоимость мойки: 140.00 руб.",Наличные: 0.00<br>Безнал: 0.00<br>Оплата по QR: 140,Внесено: 140 руб.<br>Реализация: 140,2026-12-08 21:57:57,2026-12-08 22:00:22,"СБС25-535 ООО ""ТУРИСТИЧЕСКАЯ ТУЛА"" Ультра пост 1",https://cheques-lk.orangedata.ru/325203284710/26730307',
        ])

        wbs_csv_path = os.path.join(self.tmpdir.name, 'wbs_real.csv')
        with open(wbs_csv_path, 'w', encoding='utf-8') as f:
            f.write(wbs_csv_text)

        # Такой же отчёт в виде .xlsx
        wbs_xlsx_path = os.path.join(self.tmpdir.name, 'wbs_real.xlsx')
        wb = Workbook()
        ws = wb.active
        for row in csv_mod.reader(wbs_csv_text.splitlines()):
            ws.append(row)
        wb.save(wbs_xlsx_path)

        res_csv = app.import_file_detailed(wbs_csv_path)
        res_xlsx = app.import_file_detailed(wbs_xlsx_path)  # Дедупликация по fiscalQr между CSV и XLSX!
        self.assertEqual(res_csv['imported'], 5)
        self.assertEqual(res_csv['skipped_bonus'], 1)
        self.assertEqual(res_xlsx['imported'], 5)

        app.set_default_employee('Иван')
        rep_dec9 = app.report('2026-12-09')
        self.assertEqual(rep_dec9['total'], 17_000)  # 50 + 120 = 170 ₽
        self.assertEqual(rep_dec9['posts']['S1'], 5_000)
        self.assertEqual(rep_dec9['posts']['S2'], 12_000)
        self.assertEqual(rep_dec9['methods'], {'cash': 5_000, 'card': 12_000, 'qr': 0})

        rep_dec8 = app.report('2026-12-08')
        # 100 QR (19:46) + 100 cash (19:42) = 200 ₽; бонус 100 (17:31) и ночь 140 (21:57) исключены
        self.assertEqual(rep_dec8['total'], 20_000)
        self.assertEqual(rep_dec8['posts']['S1'], 10_000)
        self.assertEqual(rep_dec8['posts']['S3'], 10_000)
        self.assertEqual(rep_dec8['methods'], {'cash': 10_000, 'card': 0, 'qr': 10_000})

    def test_bot_users_access_management(self):
        self.assertEqual(app.list_bot_users(), [])
        rec = app.add_bot_user(987654321, '  Владелец   Тула ')
        self.assertEqual(rec, {'chat_id': 987654321, 'label': 'Владелец Тула'})
        users = app.list_bot_users()
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]['chat_id'], 987654321)
        self.assertEqual(users[0]['label'], 'Владелец Тула')
        self.assertTrue(app.remove_bot_user(987654321))
        self.assertFalse(app.remove_bot_user(987654321))
        self.assertEqual(app.list_bot_users(), [])

    def test_bot_offline_builder(self):
        os.environ['OWNER_CHAT_ID'] = '123456789'
        try:
            tg_app = bot.build_application(token='123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11')
            self.assertIsNotNone(tg_app.job_queue)
            jobs = tg_app.job_queue.jobs()
            job_names = {j.name for j in jobs}
            self.assertIn('daily_job', job_names)
            self.assertIn('taxcom_sync_job', job_names)
        finally:
            os.environ.pop('OWNER_CHAT_ID', None)


if __name__ == '__main__':
    unittest.main()
