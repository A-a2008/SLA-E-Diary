#!/usr/bin/env python3
"""
Standalone SLA E-Diary Telegram Worker (Option A).
Runs on the 24/7 Linux host: owns Telegram long-polling, NVIDIA NIM parsing,
inline-keyboard confirmations, local SQLite state, 6:30 PM IST reminders,
and website outbox draining.
"""

import datetime
import html
import logging
import os
import re
import threading
import time
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from ai import parse_message, parse_reminder
from client import PythonAnywhereClient
from state import BotStateStore

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
)
logger = logging.getLogger('sla_telegram_worker')

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
GROUP_CHAT_ID = os.getenv('TELEGRAM_GROUP_CHAT_ID', '')
ADMIN_CHAT_ID = os.getenv('TELEGRAM_ADMIN_CHAT_ID', '')
API_BASE_URL = os.getenv('API_BASE_URL', '')
API_TOKEN = os.getenv('API_TOKEN', '')
POLL_TIMEOUT = int(os.getenv('POLL_TIMEOUT', '30'))
OUTBOX_POLL_INTERVAL = int(os.getenv('OUTBOX_POLL_INTERVAL', '15'))
REMINDER_CHECK_INTERVAL = int(os.getenv('REMINDER_CHECK_INTERVAL', '60'))
STATE_DB_PATH = os.getenv('STATE_DB_PATH', 'bot_state.db')
DELETE_WEBHOOK_ON_START = os.getenv('DELETE_WEBHOOK_ON_START', 'true').lower() in ('1', 'true', 'yes')

TELEGRAM_API = f'https://api.telegram.org/bot{BOT_TOKEN}'
IST = ZoneInfo('Asia/Kolkata')

state = BotStateStore(STATE_DB_PATH)
api = PythonAnywhereClient(API_BASE_URL, API_TOKEN)

_user_cache: dict[str, tuple[float, dict]] = {}
_USER_CACHE_TTL = 120.0
_started_at = time.time()


def _esc(val) -> str:
    return html.escape(str(val or ''))


# ── Telegram Bot API helpers ──

def tg_call(method: str, payload: dict, timeout: int = 20) -> dict:
    try:
        r = requests.post(f'{TELEGRAM_API}/{method}', json=payload, timeout=timeout)
        data = r.json()
        if not data.get('ok'):
            logger.error(f'Telegram {method} failed: {data.get("description", data)}')
        return data
    except Exception as e:
        logger.error(f'Telegram {method} error: {e}')
        return {'ok': False, 'error': str(e)}


def send_message(chat_id: str, text: str, reply_markup: dict = None) -> dict:
    payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}
    if reply_markup:
        payload['reply_markup'] = reply_markup
    return tg_call('sendMessage', payload)


def edit_message(chat_id: str, message_id: int, text: str, reply_markup: dict = None) -> dict:
    payload = {
        'chat_id': chat_id,
        'message_id': message_id,
        'text': text,
        'parse_mode': 'HTML',
    }
    if reply_markup is not None:
        payload['reply_markup'] = reply_markup
    return tg_call('editMessageText', payload)


def answer_callback(callback_query_id: str, text: str = '') -> None:
    payload = {'callback_query_id': callback_query_id}
    if text:
        payload['text'] = text
    tg_call('answerCallbackQuery', payload, timeout=10)


def send_group_message(text: str) -> bool:
    if not GROUP_CHAT_ID:
        logger.warning('TELEGRAM_GROUP_CHAT_ID not set, skipping group broadcast')
        return False
    return bool(send_message(GROUP_CHAT_ID, text).get('ok'))


def get_linked_user(chat_id: str) -> dict:
    now = time.time()
    cached = _user_cache.get(chat_id)
    if cached and cached[0] > now:
        return cached[1]
    data = api.get_user(chat_id)
    if data.get('linked'):
        _user_cache[chat_id] = (now + _USER_CACHE_TTL, data)
    else:
        _user_cache.pop(chat_id, None)
    return data


# ── Formatting helpers ──

def format_preview(action: str, case_info: dict, parsed: dict) -> str:
    title = 'Preview: Advance Hearing Date' if action == 'advance' else 'Preview: New Diary Entry'
    lines = [
        f'<b>{title}</b>',
        '',
        f'<b>Case:</b> {_esc(case_info["case_display"])}',
        f'<b>Parties:</b> {_esc(case_info["party_1"])} vs {_esc(case_info["party_2"])}',
    ]
    if action == 'diary_entry':
        lines.append(f'<b>Type:</b> {"Mediation Session" if parsed.get("is_mediation") else "Court Hearing"}')
        if parsed.get('previous_date'):
            lines.append(f'<b>Appearance:</b> {_esc(parsed["previous_date"])}')
    lines.append(f'<b>Next Date:</b> {_esc(parsed.get("next_date") or "—")}')
    if parsed.get('mediation_next_date') and not parsed.get('is_mediation'):
        lines.append(f'<b>Mediation Date:</b> {_esc(parsed["mediation_next_date"])}')
    lines.append(f'<b>Stage:</b> {_esc(parsed.get("stage") or "—")}')
    lines.append(f'<b>Business:</b> {_esc(parsed.get("business") or "—")}')
    lines.append('')
    lines.append('Save this update and post it to the group?')
    return '\n'.join(lines)


def send_confirmation(chat_id: str, action: str, case_info: dict, parsed: dict, update_id: int) -> None:
    state.set_pending(chat_id, 'AWAITING_CONFIRM', {
        'action': action,
        'case_info': case_info,
        'parsed': parsed,
        'update_id': update_id,
    })
    markup = {
        'inline_keyboard': [
            [
                {'text': '✅ Save & Post to Group', 'callback_data': 'confirm:yes'},
                {'text': '❌ Cancel', 'callback_data': 'confirm:no'},
            ]
        ]
    }
    send_message(chat_id, format_preview(action, case_info, parsed), reply_markup=markup)


def send_mediation_choice(chat_id: str, action: str, case_info: dict, parsed: dict, update_id: int) -> None:
    state.set_pending(chat_id, 'AWAITING_MEDIATION_CLARIFICATION', {
        'action': action,
        'case_info': case_info,
        'parsed': parsed,
        'update_id': update_id,
    })
    markup = {
        'inline_keyboard': [
            [
                {'text': '🏛 Court Hearing', 'callback_data': 'med:court'},
                {'text': '🤝 Mediation Session', 'callback_data': 'med:mediation'},
            ],
            [{'text': '❌ Cancel', 'callback_data': 'cancel'}],
        ]
    }
    send_message(
        chat_id,
        f'Matched <b>{_esc(case_info["case_display"])}</b> ({_esc(case_info["party_1"])} vs {_esc(case_info["party_2"])}).\n\n'
        'You mentioned mediation — was this a regular <b>court hearing</b> or an actual <b>mediation session</b>?',
        reply_markup=markup,
    )


def proceed_with_case(chat_id: str, action: str, case_info: dict, parsed: dict, update_id: int) -> None:
    if action == 'diary_entry' and parsed.get('mediation_clarification_needed'):
        send_mediation_choice(chat_id, action, case_info, parsed, update_id)
    else:
        send_confirmation(chat_id, action, case_info, parsed, update_id)


# ── Message & Callback Handlers ──

def handle_message(update: dict, msg: dict) -> None:
    chat = msg.get('chat', {})
    if chat.get('type') in ('group', 'supergroup'):
        return

    chat_id = str(chat.get('id', ''))
    text = (msg.get('text') or '').strip()
    first_name = chat.get('first_name', '')
    update_id = update.get('update_id')
    if not chat_id or not text:
        return

    cmd = text.split()[0].lower()
    if cmd == '/cancel':
        state.clear_pending(chat_id)
        send_message(chat_id, '✅ Cancelled any pending action.')
        return
    if cmd == '/help':
        send_message(
            chat_id,
            '<b>SLA E-Diary Bot</b>\n\n'
            '• Send a hearing update (case no., what happened, next date) to log a diary entry.\n'
            '• Send an advance message (e.g. "OS 123/25 advanced to 10/01/27") to update the next date.\n'
            '• Send a 16-char CNR number (optionally with case no.) to link eCourts.\n'
            '• Shelf Box values are edited on the website only.\n'
            '• Commands: /start, /help, /cancel, /status',
        )
        return
    if cmd == '/status':
        uptime_min = int((time.time() - _started_at) / 60)
        send_message(chat_id, f'🤖 Bot is online.\nUptime: {uptime_min} min\nModel: <code>{_esc(os.getenv("LLM_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b"))}</code>')
        return

    try:
        user_info = get_linked_user(chat_id)
    except Exception as e:
        logger.error(f'API user lookup failed: {e}')
        send_message(chat_id, 'Could not reach SLA E-Diary right now. Please try again in a moment.')
        return

    if cmd == '/start':
        if user_info.get('linked'):
            send_message(chat_id, f'Hi {_esc(first_name)}! You are linked as <b>{_esc(user_info["username"])}</b>.')
        else:
            send_message(chat_id, f'Hello {_esc(first_name)}! Send your 6-digit verification code to link your SLA E-Diary account.')
        return

    if not user_info.get('linked'):
        if len(text) == 6 and text.isdigit():
            status_code, data = api.link_user(chat_id, text)
            if status_code == 200 and data.get('ok'):
                _user_cache.pop(chat_id, None)
                send_message(chat_id, f'✅ Linked as <b>{_esc(data["username"])}</b>! You can now send diary entry updates.')
            else:
                send_message(chat_id, _esc(data.get('error') or 'Invalid code. Please check and try again.'))
        else:
            send_message(chat_id, 'Please send your 6-digit verification code to link your account, or type /start to begin.')
        return

    # Check if awaiting reminder details
    pending = state.get_pending(chat_id)
    if pending and pending['state'] == 'AWAITING_REMINDER_DETAILS':
        p = pending['payload']
        try:
            rem = parse_reminder(text, p.get('next_date_str', ''))
        except Exception as e:
            logger.exception(f'Reminder parsing failed: {e}')
            send_message(chat_id, 'Could not understand those reminder details. Please send: task, frequency (daily/alternate/twice_week/weekly), ramp-up (yes/no), start date (DD-MM-YYYY). Or /cancel.')
            return

        status_code, data = api.create_reminder(
            chat_id=chat_id,
            diary_entry_id=p['diary_entry_id'],
            task=rem.task,
            frequency=rem.frequency,
            ramp_up=rem.ramp_up,
            start_on=rem.start_on,
        )
        state.clear_pending(chat_id)
        if status_code == 200 and data.get('ok'):
            send_message(
                chat_id,
                f'✅ Reminder set!\n\n'
                f'<b>Task:</b> {_esc(data["task"])}\n'
                f'<b>Frequency:</b> {_esc(data["frequency_label"])}\n'
                f'<b>Ramp-up:</b> {"Enabled" if data["ramp_up"] else "Disabled"}\n'
                f'<b>Start:</b> {_esc(data["start_on"])}\n\n'
                f'You will receive this reminder in the group at 6:30 PM IST on scheduled days.',
            )
        else:
            send_message(chat_id, f'Failed to save reminder: {_esc(data.get("error", "unknown error"))}')
        return

    # Single-call LLM parse
    try:
        parsed_obj = parse_message(text)
        parsed = parsed_obj.model_dump()
    except Exception as e:
        logger.exception(f'LLM parse failed: {e}')
        send_message(chat_id, 'Sorry, I had trouble understanding that message. Please try again.')
        return

    msg_type = parsed['message_type']

    if msg_type == 'cnr':
        cnr = (parsed.get('cnr') or '').strip().upper()
        if not cnr:
            m = re.search(r'\b([A-Z0-9]{16})\b', text.upper())
            if m:
                cnr = m.group(1)
        if not cnr:
            send_message(chat_id, 'I detected a CNR reference but could not find the 16-character code. Please resend it clearly.')
            return
        parsed['cnr'] = cnr
        status_code, data = api.commit(chat_id, 'cnr', parsed, update_id=update_id)
        if status_code == 200 and data.get('ok'):
            reply = _esc(data.get('message', f'CNR {cnr} processed.'))
            if data.get('matched'):
                reply += '\n\nYou can now fetch eCourts data from the website.'
            send_message(chat_id, reply)
        else:
            send_message(chat_id, f'Could not save CNR: {_esc(data.get("error", "unknown error"))}')
        return

    if msg_type == 'case_update':
        send_message(chat_id, 'This looks like an automated eCourts notice. Please forward the 16-character CNR separately to link it.')
        return

    if msg_type == 'unrelated':
        send_message(chat_id, 'I can process diary entry updates, hearing date advances, and CNR numbers. Type /help for examples.')
        return

    if not parsed.get('next_date'):
        send_message(chat_id, 'I understood the case update, but could not find a <b>next hearing date</b>. Please include the next date and resend.')
        return

    try:
        match_resp = api.match_case(parsed)
    except Exception as e:
        logger.error(f'Case match API error: {e}')
        send_message(chat_id, 'Could not reach SLA E-Diary to match the case. Please try again shortly.')
        return

    status = match_resp.get('status', 'none')
    cases = match_resp.get('cases', [])

    if status == 'none' or not cases:
        send_message(
            chat_id,
            'Could not find a matching case for:\n'
            f'<b>{_esc(parsed.get("case_type") or "?")}/{_esc(parsed.get("case_number") or "?")}/{_esc(parsed.get("case_year") or "?")}</b> '
            f'— {_esc(parsed.get("party_1") or "?")} vs {_esc(parsed.get("party_2") or "?")}\n\n'
            'Please check the case number and try again.',
        )
        return

    if status == 'exact':
        proceed_with_case(chat_id, msg_type, cases[0], parsed, update_id)
        return

    # Ambiguous — let user pick with inline buttons
    state.set_pending(chat_id, 'AWAITING_CASE_PICK', {
        'action': msg_type,
        'cases': cases,
        'parsed': parsed,
        'update_id': update_id,
    })
    buttons = [
        [{'text': f"{c['case_display']} — {c['party_1']} vs {c['party_2']}"[:60], 'callback_data': f"pick:{c['id']}"}]
        for c in cases
    ]
    buttons.append([{'text': '❌ Cancel', 'callback_data': 'cancel'}])
    send_message(
        chat_id,
        'Multiple cases matched. Which one did you mean?',
        reply_markup={'inline_keyboard': buttons},
    )


def handle_callback(update: dict, cb: dict) -> None:
    cb_id = cb.get('id', '')
    data = cb.get('data', '')
    msg = cb.get('message') or {}
    chat_id = str(msg.get('chat', {}).get('id', ''))
    message_id = msg.get('message_id')

    if not chat_id:
        answer_callback(cb_id)
        return

    if data == 'cancel' or data == 'confirm:no':
        state.clear_pending(chat_id)
        answer_callback(cb_id, 'Cancelled')
        if message_id:
            edit_message(chat_id, message_id, '❌ Cancelled.', reply_markup={'inline_keyboard': []})
        return

    if data == 'rem:no':
        state.clear_pending(chat_id)
        answer_callback(cb_id, 'No reminder set')
        if message_id:
            edit_message(chat_id, message_id, '✅ Saved. No reminder set.', reply_markup={'inline_keyboard': []})
        return

    if data.startswith('rem:yes:'):
        parts = data.split(':', 3)
        if len(parts) == 4:
            entry_id = int(parts[2])
            next_date_str = parts[3]
            state.set_pending(chat_id, 'AWAITING_REMINDER_DETAILS', {
                'diary_entry_id': entry_id,
                'next_date_str': next_date_str,
            })
            answer_callback(cb_id)
            send_message(
                chat_id,
                'Please send reminder details in one message:\n'
                '1. Task description\n'
                '2. Frequency (daily / alternate / twice_week / weekly)\n'
                '3. Ramp-up in last week? (yes/no)\n'
                '4. Start date (DD-MM-YYYY, default today)\n\n'
                'Example: "Prepare arguments, daily, yes ramp-up"',
            )
        return

    pending = state.get_pending(chat_id)
    if not pending:
        answer_callback(cb_id, 'Session expired')
        if message_id:
            edit_message(chat_id, message_id, '⏳ This confirmation expired. Please resend your message.', reply_markup={'inline_keyboard': []})
        return

    p = pending['payload']

    if data.startswith('pick:'):
        picked_id = int(data.split(':', 1)[1])
        chosen = next((c for c in p.get('cases', []) if c['id'] == picked_id), None)
        if not chosen:
            answer_callback(cb_id, 'Case not found')
            return
        answer_callback(cb_id, f'Selected {chosen["case_display"]}')
        if message_id:
            edit_message(chat_id, message_id, f'Selected <b>{_esc(chosen["case_display"])}</b>.', reply_markup={'inline_keyboard': []})
        proceed_with_case(chat_id, p['action'], chosen, p['parsed'], p.get('update_id'))
        return

    if data in ('med:court', 'med:mediation'):
        parsed = p['parsed']
        if data == 'med:court':
            parsed['is_mediation'] = False
            parsed['mediation_clarification_needed'] = False
        else:
            parsed['is_mediation'] = True
            parsed['mediation_clarification_needed'] = False
            if parsed.get('mediation_next_date'):
                parsed['next_date'] = parsed['mediation_next_date']
                parsed['mediation_next_date'] = None
        answer_callback(cb_id)
        if message_id:
            label = 'Court Hearing' if data == 'med:court' else 'Mediation Session'
            edit_message(chat_id, message_id, f'Marked as <b>{label}</b>.', reply_markup={'inline_keyboard': []})
        send_confirmation(chat_id, p['action'], p['case_info'], parsed, p.get('update_id'))
        return

    if data == 'confirm:yes':
        action = p['action']
        case_info = p['case_info']
        parsed = p['parsed']
        update_id = p.get('update_id')

        answer_callback(cb_id, 'Saving...')
        try:
            status_code, resp = api.commit(
                chat_id=chat_id,
                action=action,
                payload=parsed,
                case_id=case_info['id'],
                update_id=update_id,
            )
        except Exception as e:
            logger.error(f'Commit API error: {e}')
            send_message(chat_id, 'Failed to reach SLA E-Diary to save. Please try tapping Save again.')
            return

        state.clear_pending(chat_id)
        if status_code != 200 or not resp.get('ok'):
            err = _esc(resp.get('error', 'unknown error'))
            if message_id:
                edit_message(chat_id, message_id, f'❌ Failed to save: {err}', reply_markup={'inline_keyboard': []})
            return

        if resp.get('duplicate'):
            if message_id:
                edit_message(chat_id, message_id, '✅ Already saved.', reply_markup={'inline_keyboard': []})
            return

        if action == 'advance':
            group_msg = (
                f'✅ Advanced by <b>{_esc(resp["user_name"])}</b>\n'
                f'<b>Case:</b> {_esc(resp["case_display"])}\n'
                f'<b>Parties:</b> {_esc(resp["party_1"])} vs {_esc(resp["party_2"])}\n'
                f'<b>Advanced To:</b> {_esc(resp["next_date"])}\n'
                f'<b>Stage:</b> {_esc(resp.get("stage") or "—")}\n'
                f'<b>Business:</b> {_esc(resp.get("business") or "—")}'
            )
            send_group_message(group_msg)
            if message_id:
                edit_message(
                    chat_id,
                    message_id,
                    f'✅ Advanced <b>{_esc(resp["case_display"])}</b> to <b>{_esc(resp["next_date"])}</b> and posted to the group.',
                    reply_markup={'inline_keyboard': []},
                )
            return

        # diary_entry saved
        group_msg = (
            f'✅ New diary entry by <b>{_esc(resp["user_name"])}</b>\n\n'
            f'<b>Case:</b> {_esc(resp["case_display"])}\n'
            f'<b>Parties:</b> {_esc(resp["party_1"])} vs {_esc(resp["party_2"])}\n'
            f'<b>Appearance:</b> {_esc(resp["previous_date"])}\n'
            f'<b>Next Date:</b> {_esc(resp["next_date"])}\n'
            f'<b>Business:</b> {_esc(resp.get("business") or "—")}\n'
            f'<b>Stage:</b> {_esc(resp.get("stage") or "—")}'
        )
        if resp.get('dual_mediation') and resp.get('mediation_next_date'):
            group_msg += f'\n\n📅 <b>Mediation also scheduled on:</b> {_esc(resp["mediation_next_date"])}'
        send_group_message(group_msg)

        if message_id:
            edit_message(
                chat_id,
                message_id,
                f'✅ Saved <b>{_esc(resp["case_display"])}</b> (Next: <b>{_esc(resp["next_date"])}</b>) and posted to the group.',
                reply_markup={'inline_keyboard': []},
            )

        if not resp.get('is_mediation'):
            rem_markup = {
                'inline_keyboard': [
                    [
                        {'text': '⏰ Add Reminder', 'callback_data': f'rem:yes:{resp["entry_id"]}:{resp["next_date"]}'},
                        {'text': 'No Thanks', 'callback_data': 'rem:no'},
                    ]
                ]
            }
            send_message(chat_id, 'Would you like to set a reminder for this case?', reply_markup=rem_markup)
        return

    answer_callback(cb_id)


# ── Background thread: outbox drain + 6:30 PM IST reminders ──

def background_loop() -> None:
    last_outbox = 0.0
    last_reminder_check = 0.0
    pa_down_since = None
    alert_sent = False

    while True:
        now = time.time()
        try:
            # 1. Drain website OutgoingMessage queue (e.g. "Send Reminders Now" button)
            if now - last_outbox >= OUTBOX_POLL_INTERVAL:
                last_outbox = now
                msgs = api.get_pending_messages(limit=50)
                if msgs:
                    sent_ids = []
                    for m in msgs:
                        if send_message(str(m['chat_id']), m['text']).get('ok'):
                            sent_ids.append(m['id'])
                    if sent_ids:
                        api.mark_sent_batch(sent_ids)
                        logger.info(f'Drained {len(sent_ids)} outbox message(s)')

            # 2. Check 6:30 PM IST scheduled reminders
            if now - last_reminder_check >= REMINDER_CHECK_INTERVAL:
                last_reminder_check = now
                ist_now = datetime.datetime.now(IST)
                if ist_now.hour > 18 or (ist_now.hour == 18 and ist_now.minute >= 30):
                    resp = api.get_due_reminders(force=False)
                    due = resp.get('messages', [])
                    if due:
                        delivered_ids = []
                        for item in due:
                            if send_group_message(item['text']):
                                delivered_ids.append(item['reminder_id'])
                        if delivered_ids:
                            api.mark_reminders_sent(delivered_ids)
                            logger.info(f'Sent {len(delivered_ids)} scheduled reminder(s)')

            if pa_down_since is not None:
                pa_down_since = None
                if alert_sent and ADMIN_CHAT_ID:
                    send_message(ADMIN_CHAT_ID, '✅ PythonAnywhere API connection restored.')
                alert_sent = False

        except Exception as e:
            logger.error(f'Background loop error: {e}')
            if pa_down_since is None:
                pa_down_since = now
            elif not alert_sent and ADMIN_CHAT_ID and (now - pa_down_since > 120):
                send_message(ADMIN_CHAT_ID, f'⚠️ SLA E-Diary API unreachable for >2 min: {_esc(e)}')
                alert_sent = True

        time.sleep(2)


# ── Main polling loop ──

def run() -> None:
    if not all([BOT_TOKEN, API_BASE_URL, API_TOKEN]):
        logger.error('Missing required env vars: TELEGRAM_BOT_TOKEN, API_BASE_URL, API_TOKEN')
        raise SystemExit(1)

    if DELETE_WEBHOOK_ON_START:
        tg_call('deleteWebhook', {'drop_pending_updates': False})

    bg = threading.Thread(target=background_loop, daemon=True)
    bg.start()

    offset = state.get_last_update_id() + 1
    logger.info(f'SLA Telegram Worker started (offset={offset}, api={API_BASE_URL})')

    while True:
        try:
            r = requests.get(
                f'{TELEGRAM_API}/getUpdates',
                params={
                    'offset': offset,
                    'timeout': POLL_TIMEOUT,
                    'allowed_updates': '["message","callback_query"]',
                },
                timeout=POLL_TIMEOUT + 10,
            )
            data = r.json()
            if not data.get('ok'):
                logger.warning(f'getUpdates failed: {data}')
                time.sleep(3)
                continue

            for update in data.get('result', []):
                uid = update['update_id']
                try:
                    if 'callback_query' in update:
                        handle_callback(update, update['callback_query'])
                    elif 'message' in update:
                        handle_message(update, update['message'])
                    elif 'edited_message' in update:
                        handle_message(update, update['edited_message'])
                except Exception:
                    logger.exception(f'Error handling update {uid}')
                finally:
                    state.set_last_update_id(uid)
                    offset = uid + 1

        except requests.Timeout:
            continue
        except Exception as e:
            logger.error(f'Polling error: {e}')
            time.sleep(3)


if __name__ == '__main__':
    run()
