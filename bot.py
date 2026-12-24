import asyncio
import os
import tempfile
import time as time_mod
from datetime import date, datetime, time, timedelta

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from app import (
    TZ,
    add_bot_user,
    add_employee,
    clear_payments,
    current_pay_period_bounds,
    daily_text,
    day_off,
    export,
    import_file_detailed,
    list_bot_users,
    list_employees,
    load_dotenv,
    period,
    period_summary_text,
    remove_bot_user,
    report,
    set_default_employee,
    shift,
    unshift,
)
from taxcom import format_sync_summary, is_taxcom_configured, sync_taxcom

load_dotenv()

BTN_TODAY = '📊 Сегодня'
BTN_SYNC = '🔄 Обновить ОФД'
BTN_EMPLOYEES = '👷 Сотрудники'
BTN_EXCEL = '📥 Excel за период'
BTN_USERS = '👥 Доступ'
BTN_HELP = 'ℹ️ Помощь'

_ACCESS_REQUEST_COOLDOWN = {}  # chat_id -> monotonic timestamp
_PENDING_USER_LABELS = {}  # chat_id -> suggested display label
_TAXCOM_SYNC_LOCK = None
_TAXCOM_LAST_ERROR = None  # последняя ошибка фоновой синхронизации
_TAXCOM_LAST_ALERT_TS = 0.0  # monotonic timestamp последнего алерта админу
_TAXCOM_ALERT_COOLDOWN_SECONDS = 3 * 3600  # повтор одинаковой ошибки не чаще раза в 3 часа


async def _run_taxcom_sync_locked(days=3, start_day=None, end_day=None):
    global _TAXCOM_SYNC_LOCK
    if _TAXCOM_SYNC_LOCK is None:
        _TAXCOM_SYNC_LOCK = asyncio.Lock()
    async with _TAXCOM_SYNC_LOCK:
        return await asyncio.to_thread(sync_taxcom, days=days, start_day=start_day, end_day=end_day)


def _admin_chat_ids():
    load_dotenv(override=True)
    raw = (os.getenv('OWNER_CHAT_ID') or '').strip()
    if not raw:
        return []
    ids = []
    for part in raw.split(','):
        part = part.strip()
        if part:
            ids.append(int(part))
    return ids


def _authorized_chat_ids():
    admins = _admin_chat_ids()
    db_ids = [u['chat_id'] for u in list_bot_users()]
    seen = set()
    result = []
    for cid in [*admins, *db_ids]:
        if cid not in seen:
            seen.add(cid)
            result.append(cid)
    return result


def _is_admin(update):
    chat = update.effective_chat
    admins = _admin_chat_ids()
    return bool(chat and admins and chat.id in admins)


def _is_owner(update):
    chat = update.effective_chat
    allowed = _authorized_chat_ids()
    return bool(chat and allowed and chat.id in allowed)


def _main_menu(is_admin=False):
    if is_admin:
        rows = [
            [KeyboardButton(BTN_TODAY), KeyboardButton(BTN_SYNC), KeyboardButton(BTN_EMPLOYEES)],
            [KeyboardButton(BTN_EXCEL), KeyboardButton(BTN_USERS), KeyboardButton(BTN_HELP)],
        ]
    else:
        rows = [
            [KeyboardButton(BTN_TODAY), KeyboardButton(BTN_EMPLOYEES)],
            [KeyboardButton(BTN_EXCEL), KeyboardButton(BTN_HELP)],
        ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def _menu_for(update):
    return _main_menu(is_admin=_is_admin(update))


def _is_iso_date(token):
    try:
        date.fromisoformat(token)
        return True
    except ValueError:
        return False


def _employees_keyboard(names):
    rows = []
    for idx, name in enumerate(names):
        rows.append(
            [
                InlineKeyboardButton(f'Сегодня на смене: {name}', callback_data=f'today:{idx}'),
                InlineKeyboardButton(f'Основной: {name}', callback_data=f'default:{idx}'),
            ]
        )
    return InlineKeyboardMarkup(rows) if rows else None


def _employees_status_text():
    info = list_employees()
    today_str = str(datetime.now(TZ).date())
    today_rep = report(today_str)
    names = info['employees']
    lines = [
        'Сотрудники автомойки:',
        '• Список: ' + (', '.join(names) if names else 'пока не добавлены'),
        '• Основной по умолчанию: ' + (info['default'] or 'не задан'),
        f'• Сегодня ({today_str}) на смене: ' + (today_rep['worked_employee'] or 'не назначен'),
        '',
        'Добавить сотрудника: /add_employee Имя',
        'Поставить на смену сегодня: /shift Имя',
        'Поставить на дату: /shift 2026-12-10 Имя',
    ]
    return '\n'.join(lines), names


def _users_status_text_and_keyboard():
    admins = _admin_chat_ids()
    db_users = list_bot_users()
    lines = ['👥 Пользователи с доступом к боту:']
    for aid in admins:
        lines.append(f'• 👑 Администратор: {aid} (из .env)')
    rows = []
    for u in db_users:
        if u['chat_id'] in admins:
            continue
        lines.append(f"• 👤 {u['label']} (ID: {u['chat_id']})")
        rows.append(
            [
                InlineKeyboardButton(
                    f"🗑 Отключить: {u['label']} ({u['chat_id']})",
                    callback_data=f"rmuser:{u['chat_id']}",
                )
            ]
        )
    if not db_users or all(u['chat_id'] in admins for u in db_users):
        lines.append('• Дополнительные пользователи (владелец) пока не добавлены.')
    lines.extend(
        [
            '',
            'Как подключить владельца мойки:',
            '1️⃣ Просто отправьте ему ссылку на этого бота — когда он нажмёт «Запустить», вам придёт кнопка «✅ Подключить».',
            '2️⃣ Или добавьте вручную по ID: /add_user 123456789 Владелец',
        ]
    )
    return '\n'.join(lines), (InlineKeyboardMarkup(rows) if rows else None)


def _welcome_text(is_admin=False):
    admin_block = (
        '\nКоманды администратора:\n'
        '/sync [дней] — загрузить свежие чеки из Такском-ОФД (автосбор каждые 30 мин)\n'
        '/users — список подключённых пользователей\n'
        '/add_user ID Имя — добавить владельца мойки по Chat ID\n'
        '/remove_user ID — отключить пользователя\n'
        '/clear_payments — очистить загруженные платежи\n'
        '/id — показать ваш Chat ID\n'
    ) if is_admin else ''
    return (
        'Учёт смен автомойки и расчёт ЗП (смена 08:00–20:00 МСК + полные сутки 00:00–24:00)\n'
        'Формула ЗП: 2 000 ₽ (несгораемая ставка) + 8% от выручки смены.\n\n'
        'Команды:\n'
        '/today — отчёт за сегодня (смена + полные сутки по постам)\n'
        '/report YYYY-MM-DD — отчёт за выбранную дату\n'
        '/employees — список сотрудников и быстрые кнопки смен\n'
        '/add_employee Имя — добавить сотрудника (1-го или 2-го сменщика)\n'
        '/set_employee Имя — сделать сотрудника основным с сегодняшнего дня\n'
        '/shift Имя — назначить сотрудника на сегодняшнюю смену\n'
        '/shift YYYY-MM-DD Имя — назначить сотрудника на конкретную дату\n'
        '/dayoff [YYYY-MM-DD] — отметить день без сотрудника\n'
        '/unshift [YYYY-MM-DD] — вернуть день к основному сотруднику\n'
        '/excel — Excel и итог за текущий расчётный период (1–15 или 16–конец)\n'
        '/excel YYYY-MM-DD YYYY-MM-DD — Excel за произвольный период\n'
        f'{admin_block}\n'
        '📎 Чтобы загрузить платежи вручную, отправьте в этот чат файл выгрузки .xlsx или .csv.'
    )


async def id_cmd(update, context):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    await msg.reply_text(f'Ваш Chat ID: {chat.id}')


async def start_cmd(update, context):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return
    admins = _admin_chat_ids()
    if not admins:
        await msg.reply_text(
            f'Бот запущен в режиме первичной настройки.\n'
            f'Ваш Chat ID: {chat.id}\n\n'
            f'Добавьте OWNER_CHAT_ID={chat.id} в переменные окружения (.env) и снова отправьте /start.'
        )
        return
    if not _is_owner(update):
        user = update.effective_user
        full_name = ' '.join(filter(None, [getattr(user, 'first_name', None), getattr(user, 'last_name', None)])).strip()
        uname = f"@{user.username}" if getattr(user, 'username', None) else 'без username'
        label = full_name or (f"@{user.username}" if getattr(user, 'username', None) else f'Владелец {chat.id}')
        _PENDING_USER_LABELS[chat.id] = label

        await msg.reply_text(
            f'🔒 Доступ к боту ограничен.\n'
            f'Ваш Chat ID: {chat.id}\n\n'
            f'Запрос на подключение отправлен администратору — как только доступ одобрят, бот пришлёт уведомление.'
        )

        now_mono = time_mod.monotonic()
        last_req = _ACCESS_REQUEST_COOLDOWN.get(chat.id, 0.0)
        if now_mono - last_req >= 60.0:
            _ACCESS_REQUEST_COOLDOWN[chat.id] = now_mono
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton('✅ Подключить владельца', callback_data=f'approve:{chat.id}'),
                        InlineKeyboardButton('❌ Отклонить', callback_data=f'reject:{chat.id}'),
                    ]
                ]
            )
            req_text = (
                f'🔔 Запрос на доступ к боту автомойки:\n'
                f'• Имя: {full_name or "—"} ({uname})\n'
                f'• Chat ID: {chat.id}'
            )
            for aid in admins:
                try:
                    await context.bot.send_message(aid, req_text, reply_markup=kb)
                except Exception:
                    pass
        return

    await msg.reply_text(_welcome_text(is_admin=_is_admin(update)), reply_markup=_menu_for(update))


async def users_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_admin(update):
        return
    text, kb = _users_status_text_and_keyboard()
    await msg.reply_text(text, reply_markup=kb)


async def add_user_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_admin(update):
        return
    args = context.args or []
    if not args:
        await msg.reply_text('Формат: /add_user 123456789 Владелец')
        return
    try:
        cid = int(args[0])
    except ValueError:
        await msg.reply_text('Chat ID должен быть числом. Пример: /add_user 123456789 Владелец')
        return
    label = ' '.join(args[1:]).strip() or _PENDING_USER_LABELS.get(cid) or 'Владелец мойки'
    rec = add_bot_user(cid, label)
    text, kb = _users_status_text_and_keyboard()
    await msg.reply_text(f"✅ Пользователь «{rec['label']}» (ID: {cid}) подключён.\n\n{text}", reply_markup=kb)
    try:
        await context.bot.send_message(
            cid,
            '✅ Вам открыт доступ к боту учёта смен и расчёта ЗП автомойки!\n\n' + _welcome_text(is_admin=False),
            reply_markup=_main_menu(is_admin=False),
        )
    except Exception:
        pass


async def remove_user_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_admin(update):
        return
    args = context.args or []
    if not args:
        await msg.reply_text('Формат: /remove_user 123456789')
        return
    try:
        cid = int(args[0])
    except ValueError:
        await msg.reply_text('Chat ID должен быть числом.')
        return
    if cid in _admin_chat_ids():
        await msg.reply_text('Этот ID задан как главный администратор в OWNER_CHAT_ID (.env) и не удаляется через команду.')
        return
    removed = remove_bot_user(cid)
    status = 'отключён' if removed else 'не найден в списке добавленных'
    text, kb = _users_status_text_and_keyboard()
    await msg.reply_text(f'Пользователь {cid} {status}.\n\n{text}', reply_markup=kb)


async def today_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    today_str = str(datetime.now(TZ).date())
    await msg.reply_text(daily_text(report(today_str)), reply_markup=_menu_for(update))


async def report_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    if not context.args or not _is_iso_date(context.args[0]):
        await msg.reply_text('Формат: /report 2026-12-07')
        return
    await msg.reply_text(daily_text(report(context.args[0])), reply_markup=_menu_for(update))


async def employees_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    text, names = _employees_status_text()
    await msg.reply_text(text, reply_markup=_employees_keyboard(names))


async def add_employee_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    if not context.args:
        await msg.reply_text('Укажите имя: /add_employee Иван')
        return
    try:
        name = add_employee(' '.join(context.args))
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return
    text, names = _employees_status_text()
    await msg.reply_text(f'Сотрудник «{name}» добавлен.\n\n{text}', reply_markup=_employees_keyboard(names))


async def set_employee_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    if not context.args:
        await msg.reply_text('Укажите имя: /set_employee Иван')
        return
    try:
        name, since = set_default_employee(' '.join(context.args))
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return
    await msg.reply_text(f'Основной сотрудник по умолчанию: {name} (с {since}).')


async def shift_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    args = context.args or []
    if not args:
        await msg.reply_text('Формат:\n/shift Иван — на сегодня\n/shift 2026-12-07 Иван — на дату')
        return
    if _is_iso_date(args[0]):
        if len(args) < 2:
            await msg.reply_text('Укажите имя сотрудника после даты: /shift 2026-12-07 Иван')
            return
        target_day = args[0]
        raw_name = ' '.join(args[1:])
    else:
        target_day = str(datetime.now(TZ).date())
        raw_name = ' '.join(args)
    try:
        canonical = shift(target_day, raw_name)
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return
    await msg.reply_text(f'На смену {target_day} назначен: {canonical}\n\n{daily_text(report(target_day))}')


async def dayoff_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    args = context.args or []
    target_day = args[0] if args else str(datetime.now(TZ).date())
    if not _is_iso_date(target_day):
        await msg.reply_text('Формат: /dayoff или /dayoff 2026-12-07')
        return
    day_off(target_day)
    await msg.reply_text(f'Дата {target_day} отмечена как день без сотрудника.')


async def unshift_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    args = context.args or []
    target_day = args[0] if args else str(datetime.now(TZ).date())
    if not _is_iso_date(target_day):
        await msg.reply_text('Формат: /unshift или /unshift 2026-12-07')
        return
    unshift(target_day)
    await msg.reply_text(f'Ручное назначение на {target_day} снято.')


async def callback_router(update, context):
    query = update.callback_query
    if not query:
        return
    data = query.data or ''
    if ':' not in data:
        return
    action, arg_str = data.split(':', 1)

    # Действия управления доступом пользователей (только для главного администратора)
    if action in ('approve', 'reject', 'rmuser'):
        if not _is_admin(update):
            await query.answer('Только администратор может управлять доступом.', show_alert=True)
            return
        await query.answer()
        try:
            target_cid = int(arg_str)
        except ValueError:
            return
        if action == 'approve':
            label = _PENDING_USER_LABELS.get(target_cid) or f'Владелец {target_cid}'
            rec = add_bot_user(target_cid, label)
            await query.edit_message_text(f"✅ Доступ открыт: {rec['label']} (ID: {target_cid})")
            try:
                await context.bot.send_message(
                    target_cid,
                    '✅ Вам открыт доступ к боту учёта смен и расчёта ЗП автомойки!\n\n' + _welcome_text(is_admin=False),
                    reply_markup=_main_menu(is_admin=False),
                )
            except Exception:
                pass
        elif action == 'reject':
            await query.edit_message_text(f'❌ Запрос на доступ от ID {target_cid} отклонён.')
        elif action == 'rmuser':
            remove_bot_user(target_cid)
            text, kb = _users_status_text_and_keyboard()
            await query.edit_message_text(f'🗑 Пользователь {target_cid} отключён.\n\n{text}', reply_markup=kb)
        return

    # Действия управления сменами сотрудников (для всех авторизованных владельцев/админов)
    if not _is_owner(update):
        return
    await query.answer()
    names = list_employees()['employees']
    try:
        chosen = names[int(arg_str)]
    except (ValueError, IndexError):
        await query.edit_message_text('Список сотрудников изменился, вызовите /employees заново.')
        return

    today_str = str(datetime.now(TZ).date())
    if action == 'today':
        shift(today_str, chosen)
        note = f'На сегодняшнюю смену ({today_str}) назначен: {chosen}.'
    elif action == 'default':
        _, since = set_default_employee(chosen)
        note = f'Основным сотрудником (с {since}) назначен: {chosen}.'
    else:
        return
    text, names = _employees_status_text()
    await query.edit_message_text(f'{note}\n\n{text}', reply_markup=_employees_keyboard(names))


async def clear_payments_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_admin(update):
        return
    deleted = clear_payments()
    await msg.reply_text(f'🧹 База платежей очищена (удалено записей: {deleted}).', reply_markup=_menu_for(update))


async def excel_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    args = context.args or []
    try:
        if len(args) == 0:
            a, b = current_pay_period_bounds()
        elif len(args) == 2:
            a, b = args
        else:
            raise ValueError('Invalid args')
        reports = period(a, b)
        doc = export(a, b)
    except ValueError:
        await msg.reply_text('Формат:\n/excel — за текущий период\n/excel 2026-12-01 2026-12-15 — за выбранные даты')
        return
    await msg.reply_text(period_summary_text(a, b, reports), reply_markup=_menu_for(update))
    await msg.reply_document(doc, filename=f'report_{a}_{b}.xlsx')


async def sync_cmd(update, context):
    msg = update.effective_message
    if not msg or not _is_admin(update):
        return
    if not is_taxcom_configured():
        await msg.reply_text(
            '⚠️ Такском-ОФД не настроен. Укажите TAXCOM_INTEGRATOR_ID, TAXCOM_LOGIN и TAXCOM_PASSWORD в .env.',
            reply_markup=_menu_for(update),
        )
        return
    args = context.args or []
    days = 3
    start_day = None
    end_day = None
    try:
        if len(args) == 1:
            if _is_iso_date(args[0]):
                start_day = end_day = args[0]
            else:
                days = max(1, min(62, int(args[0])))
        elif len(args) == 2:
            if not (_is_iso_date(args[0]) and _is_iso_date(args[1])):
                raise ValueError('Invalid dates')
            start_day, end_day = args[0], args[1]
        elif len(args) > 2:
            raise ValueError('Too many args')
    except ValueError:
        await msg.reply_text(
            'Формат:\n'
            '/sync — синхронизировать последние 3 дня\n'
            '/sync 15 — за последние 15 дней\n'
            '/sync 2026-12-01 2026-12-15 — за выбранный период',
            reply_markup=_menu_for(update),
        )
        return

    status_msg = await msg.reply_text('⏳ Загружаю чеки из Такском-ОФД...')
    try:
        res = await _run_taxcom_sync_locked(days=days, start_day=start_day, end_day=end_day)
    except Exception as exc:
        await status_msg.edit_text(f'❌ Ошибка синхронизации с Такском-ОФД:\n{exc}')
        return

    today_str = str(datetime.now(TZ).date())
    text = format_sync_summary(res) + '\n\n' + daily_text(report(today_str))
    await status_msg.edit_text(text)


async def menu_text_handler(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update):
        return
    txt = (msg.text or '').strip()
    if txt == BTN_TODAY:
        await today_cmd(update, context)
    elif txt == BTN_SYNC and _is_admin(update):
        context.args = []
        await sync_cmd(update, context)
    elif txt == BTN_EMPLOYEES:
        await employees_cmd(update, context)
    elif txt == BTN_EXCEL:
        context.args = []
        await excel_cmd(update, context)
    elif txt == BTN_USERS and _is_admin(update):
        await users_cmd(update, context)
    elif txt == BTN_HELP:
        await start_cmd(update, context)


async def file_upload_handler(update, context):
    msg = update.effective_message
    if not msg or not _is_owner(update) or not msg.document:
        return
    orig_name = os.path.basename(msg.document.file_name or 'upload')
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in ('.xlsx', '.xlsm', '.csv', '.xls'):
        await msg.reply_text('Отправьте файл выгрузки в формате .xlsx или .csv.')
        return
    if ext == '.xls':
        await msg.reply_text(
            'Файл в старом формате Excel 97–2003 (.xls).\n'
            'Пожалуйста, пересохраните его как .xlsx (или .csv) и отправьте снова.'
        )
        return

    tg_file = await msg.document.get_file()
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = os.path.join(tmpdir, orig_name)
        try:
            await tg_file.download_to_drive(custom_path=tmp_path)
            res = import_file_detailed(tmp_path)
        except Exception as exc:
            await msg.reply_text(f'❌ Ошибка импорта файла «{orig_name}»:\n{exc}')
            return

    lines = [
        f"✅ Файл «{orig_name}» загружен",
        f"• Всего денежных оплат: {res['imported']}",
        f"• В рабочую смену (08:00–20:00): {res.get('in_shift', res['imported'])}",
    ]
    if res.get('night'):
        lines.append(f"• Ночных (20:00–08:00, не входят в ЗП): {res['night']}")
    if res['skipped_bonus']:
        lines.append(f"• Оплат бонусами (пропущено): {res['skipped_bonus']}")

    s_days = res.get('shift_days') or []
    if len(s_days) == 1:
        lines.extend(['', daily_text(report(s_days[0]))])
    elif 1 < len(s_days) <= 4:
        for d_str in s_days:
            lines.extend(['', daily_text(report(d_str))])
        lines.extend(['', period_summary_text(s_days[0], s_days[-1])])
    elif len(s_days) > 4:
        lines.extend(['', period_summary_text(s_days[0], s_days[-1])])
    elif not s_days and res['imported'] > 0:
        lines.append('\nℹ️ В этом файле все операции пришлись на ночное время (20:00–08:00).')
    await msg.reply_text('\n'.join(lines), reply_markup=_menu_for(update))


def _is_taxcom_auth_error(exc):
    msg = str(exc or '')
    return ('HTTP 401' in msg) or ('2108' in msg) or ('Ошибка авторизации Такском' in msg)


async def _notify_admins(bot_obj, text):
    for aid in _admin_chat_ids():
        try:
            await bot_obj.send_message(aid, text)
        except Exception as exc:
            print(f'Ошибка отправки уведомления администратору {aid}: {exc}', flush=True)


async def taxcom_sync_job(context):
    global _TAXCOM_LAST_ERROR, _TAXCOM_LAST_ALERT_TS
    if not is_taxcom_configured():
        return
    try:
        res = await _run_taxcom_sync_locked(days=2)
        print(
            f"Автосинхронизация Такском OK: чеков={res['receipts_seen']}, новых оплат={res['new_payments']}",
            flush=True,
        )
        if _TAXCOM_LAST_ERROR is not None:
            _TAXCOM_LAST_ERROR = None
            _TAXCOM_LAST_ALERT_TS = 0.0
            await _notify_admins(
                context.bot,
                f"✅ Автосинхронизация Такском-ОФД восстановлена (чеков: {res['receipts_seen']}, новых оплат: {res['new_payments']}).",
            )
    except Exception as exc:
        err_text = str(exc)
        print(f'Ошибка автосинхронизации Такском: {err_text}', flush=True)
        now_mono = time_mod.monotonic()
        should_alert = (
            _TAXCOM_LAST_ERROR != err_text
            or (now_mono - _TAXCOM_LAST_ALERT_TS) >= _TAXCOM_ALERT_COOLDOWN_SECONDS
        )
        if should_alert:
            _TAXCOM_LAST_ERROR = err_text
            _TAXCOM_LAST_ALERT_TS = now_mono
            hint = (
                '\n\n🔑 Проверьте вход на lk-ofd.taxcom.ru и обновите TAXCOM_PASSWORD в Railway.'
                if _is_taxcom_auth_error(exc)
                else ''
            )
            await _notify_admins(
                context.bot,
                f'⚠️ Ошибка фоновой синхронизации Такском-ОФД:\n{err_text}{hint}',
            )


_DAILY_RETRY_DELAYS = (300, 600, 900, 1800)  # 5, 10, 15, 30 мин


async def _sync_with_retry(days=2, attempts=2, delay_seconds=20.0):
    last_exc = None
    for idx in range(max(1, attempts)):
        try:
            return await _run_taxcom_sync_locked(days=days)
        except Exception as exc:
            last_exc = exc
            if _is_taxcom_auth_error(exc):
                raise
            if idx + 1 < attempts and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
    raise last_exc


async def _daily_sync_retry_job(context):
    job = getattr(context, 'job', None)
    data = dict(getattr(job, 'data', None) or {})
    day_str = data.get('day')
    if not day_str:
        return
    attempt = int(data.get('attempt', 0))
    recipients = _authorized_chat_ids()
    if not recipients or not is_taxcom_configured():
        return
    admin_ids = set(_admin_chat_ids())

    try:
        await _run_taxcom_sync_locked(days=2)
    except Exception as exc:
        print(f'Отложенная дозагрузка Такском за {day_str} (попытка {attempt + 1}) не удалась: {exc}', flush=True)
        if _is_taxcom_auth_error(exc):
            return
        next_attempt = attempt + 1
        if next_attempt < len(_DAILY_RETRY_DELAYS) and getattr(context, 'job_queue', None):
            next_data = dict(data, attempt=next_attempt)
            context.job_queue.run_once(
                _daily_sync_retry_job,
                when=_DAILY_RETRY_DELAYS[next_attempt],
                data=next_data,
                name=f'daily_sync_retry_{day_str}',
            )
        return

    new_rep = report(day_str)
    prev_total = data.get('prev_total')
    prev_pay = data.get('prev_pay')
    prev_full_total = data.get('prev_full_total')
    changed = (
        (new_rep['total'] != prev_total)
        or (new_rep['pay'] != prev_pay)
        or (prev_full_total is not None and new_rep.get('full_day_total') != prev_full_total)
    )
    is_payday = bool(data.get('is_payday'))
    start_s = data.get('start_s')
    end_s = data.get('end_s')

    if changed:
        admin_msg_text = (
            f'✅ Связь с Такском-ОФД восстановлена — уточнённый отчёт за {day_str} (догружены последние чеки):\n\n'
            + daily_text(new_rep)
        )
        owner_msg_text = (
            f'🔄 Обновлённый отчёт за {day_str} (поступили последние чеки):\n\n'
            + daily_text(new_rep)
        )
        reports = period(start_s, end_s) if (is_payday and start_s and end_s) else None
        summary_msg = (
            f'✅ Обновлённый итог за период {start_s} — {end_s}:\n\n'
            + period_summary_text(start_s, end_s, reports)
            if reports is not None
            else None
        )
    else:
        admin_msg_text = (
            f'✅ Связь с Такском-ОФД восстановлена. Новых чеков за смену {day_str} не поступило — '
            f'предыдущий отчёт актуален.'
        )
        owner_msg_text = None
        summary_msg = None

    for chat_id in recipients:
        is_adm = chat_id in admin_ids
        text_to_send = admin_msg_text if is_adm else owner_msg_text
        if not text_to_send:
            continue
        try:
            await context.bot.send_message(chat_id, text_to_send)
            if changed and summary_msg is not None:
                await context.bot.send_message(chat_id, summary_msg)
                await context.bot.send_document(
                    chat_id,
                    export(start_s, end_s),
                    filename=f'period_{start_s}_{end_s}.xlsx',
                )
        except Exception as exc:
            print(f'Ошибка отправки уточнённого отчёта пользователю {chat_id}: {exc}', flush=True)


async def daily_job(context):
    recipients = _authorized_chat_ids()
    if not recipients:
        return
    admin_ids = set(_admin_chat_ids())
    sync_warning = ''
    sync_failed = False
    auth_failed = False
    if is_taxcom_configured():
        try:
            await _sync_with_retry(days=2, attempts=2, delay_seconds=20.0)
        except Exception as exc:
            sync_failed = True
            auth_failed = _is_taxcom_auth_error(exc)
            print(f'Ошибка синхронизации Такском перед ежедневным отчётом: {exc}', flush=True)
            if auth_failed:
                sync_warning = (
                    f'\n\n⚠️ Не удалось обновить чеки из Такском перед отчётом: {exc}\n'
                    f'🔑 Проверьте вход на lk-ofd.taxcom.ru и обновите TAXCOM_PASSWORD в Railway.'
                )
            else:
                sync_warning = (
                    f'\n\n⚠️ Не удалось обновить чеки из Такском перед отчётом: {exc}\n'
                    f'Бот автоматически повторит дозагрузку и пришлёт уточнённый отчёт, как только Такском ответит.'
                )

    d = datetime.now(TZ).date()
    day_str = str(d)
    rep = report(day_str)
    base_day_msg = daily_text(rep)
    admin_day_msg = base_day_msg + sync_warning
    is_payday = d.day == 15 or (d + timedelta(days=1)).month != d.month
    start_s = str(d.replace(day=1 if d.day == 15 else 16))
    end_s = day_str
    reports = period(start_s, end_s) if is_payday else None
    summary_msg = period_summary_text(start_s, end_s, reports) if is_payday else None

    for chat_id in recipients:
        try:
            await context.bot.send_message(chat_id, admin_day_msg if chat_id in admin_ids else base_day_msg)
            if is_payday:
                await context.bot.send_message(chat_id, summary_msg)
                await context.bot.send_document(
                    chat_id,
                    export(start_s, end_s),
                    filename=f'period_{start_s}_{end_s}.xlsx',
                )
        except Exception as exc:
            print(f'Ошибка отправки автоотчёта пользователю {chat_id}: {exc}', flush=True)

    if sync_failed and not auth_failed and getattr(context, 'job_queue', None):
        context.job_queue.run_once(
            _daily_sync_retry_job,
            when=_DAILY_RETRY_DELAYS[0],
            data={
                'day': day_str,
                'prev_total': rep['total'],
                'prev_pay': rep['pay'],
                'prev_full_total': rep.get('full_day_total'),
                'is_payday': is_payday,
                'start_s': start_s,
                'end_s': end_s,
                'attempt': 0,
            },
            name=f'daily_sync_retry_{day_str}',
        )


BOT_TITLE = 'Автомойка • Учёт смен и ЗП'
BOT_SHORT_DESC = (
    'Автоматический учёт смен автомойки (Такском-ОФД: RobotCarWash + WBS) и расчёт зарплаты сотрудников.'
)
BOT_DESCRIPTION = (
    '🚘 Автоматизированный учёт смен и расчёт ЗП автомойки\n\n'
    '• Комплекс: 2 робота RobotCarWash (R1, R2) и 3 поста WBS Group (S1–S3)\n'
    '• Источник данных: автоматический сбор чеков из Такском-ОФД каждые 30 мин\n'
    '• Рабочая смена: 08:00–20:00 МСК\n'
    '• Расчёт ЗП: 2 000 ₽ за смену + 8% от выручки смены\n'
    '• Ежедневный отчёт в 20:15 и сводный Excel каждые полмесяца\n\n'
    'Нажмите «Запустить», чтобы открыть панель управления.'
)
BOT_COMMANDS = [
    BotCommand('today', 'Отчёт и зарплата за сегодня'),
    BotCommand('sync', 'Загрузить свежие чеки из Такском-ОФД'),
    BotCommand('excel', 'Накопительный Excel за период'),
    BotCommand('employees', 'Сотрудники и переключение смен'),
    BotCommand('users', 'Управление доступом пользователей'),
    BotCommand('report', 'Отчёт за выбранную дату (YYYY-MM-DD)'),
    BotCommand('add_employee', 'Добавить сотрудника'),
    BotCommand('shift', 'Назначить сотрудника на смену'),
    BotCommand('help', 'Справка по командам'),
]


async def _post_init(application):
    bot = application.bot
    uname = getattr(getattr(bot, '_bot_user', None), 'username', None) or 'jakmojka_bot'
    print(f'Telegram-бот запущен и готов: @{uname} ({BOT_TITLE})', flush=True)


def build_application(token=None):
    load_dotenv()
    bot_token = token or os.environ['BOT_TOKEN']
    _admin_chat_ids()  # Валидируем формат OWNER_CHAT_ID, если он задан
    builder = (
        Application.builder()
        .token(bot_token)
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .get_updates_connect_timeout(30.0)
        .get_updates_read_timeout(45.0)
        .post_init(_post_init)
    )
    tg_proxy = (os.getenv('TELEGRAM_PROXY') or '').strip()
    if tg_proxy:
        builder = builder.proxy(tg_proxy).get_updates_proxy(tg_proxy)
    tg_app = builder.build()
    tg_app.add_handler(CommandHandler(['start', 'help'], start_cmd))
    tg_app.add_handler(CommandHandler('id', id_cmd))
    tg_app.add_handler(CommandHandler('users', users_cmd))
    tg_app.add_handler(CommandHandler('add_user', add_user_cmd))
    tg_app.add_handler(CommandHandler('remove_user', remove_user_cmd))
    tg_app.add_handler(CommandHandler('today', today_cmd))
    tg_app.add_handler(CommandHandler('sync', sync_cmd))
    tg_app.add_handler(CommandHandler('report', report_cmd))
    tg_app.add_handler(CommandHandler('employees', employees_cmd))
    tg_app.add_handler(CommandHandler('add_employee', add_employee_cmd))
    tg_app.add_handler(CommandHandler('set_employee', set_employee_cmd))
    tg_app.add_handler(CommandHandler('shift', shift_cmd))
    tg_app.add_handler(CommandHandler('dayoff', dayoff_cmd))
    tg_app.add_handler(CommandHandler('unshift', unshift_cmd))
    tg_app.add_handler(CommandHandler('clear_payments', clear_payments_cmd))
    tg_app.add_handler(CommandHandler('excel', excel_cmd))
    tg_app.add_handler(CallbackQueryHandler(callback_router))
    tg_app.add_handler(MessageHandler(filters.Document.ALL, file_upload_handler))
    tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_text_handler))
    tg_app.job_queue.run_daily(daily_job, time(20, 15, tzinfo=TZ))
    sync_interval = int(os.getenv('TAXCOM_SYNC_INTERVAL_SECONDS', '1800') or '1800')
    if sync_interval > 0:
        tg_app.job_queue.run_repeating(taxcom_sync_job, interval=sync_interval, first=15)
    return tg_app


def main():
    tg_app = build_application()
    tg_app.run_polling(bootstrap_retries=-1)


if __name__ == '__main__':
    main()
