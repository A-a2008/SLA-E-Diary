import logging
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)


class PythonAnywhereClient:
    """Thin HTTP client for SLA E-Diary's Bearer-authenticated JSON API."""

    def __init__(self, base_url: str, api_token: str, timeout: int = 20):
        self.base_url = base_url.rstrip('/')
        self.api_token = api_token
        self.timeout = timeout

    def _headers(self) -> dict:
        return {
            'Authorization': f'Bearer {self.api_token}',
            'Content-Type': 'application/json',
            'Connection': 'close',
        }

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        r = requests.get(
            f'{self.base_url}{path}',
            headers=self._headers(),
            params=params,
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, payload: Optional[dict] = None, allow_error: bool = False) -> tuple[int, dict]:
        r = requests.post(
            f'{self.base_url}{path}',
            headers=self._headers(),
            json=payload or {},
            timeout=self.timeout,
        )
        if not allow_error:
            r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            data = {'error': r.text[:300]}
        return r.status_code, data

    def get_user(self, chat_id: str) -> dict:
        return self._get('/api/telegram/user/', params={'chat_id': str(chat_id)})

    def link_user(self, chat_id: str, code: str) -> tuple[int, dict]:
        return self._post(
            '/api/telegram/link/',
            {'chat_id': str(chat_id), 'code': code},
            allow_error=True,
        )

    def match_case(self, parsed: dict) -> dict:
        _, data = self._post('/api/telegram/match-case/', {
            'case_type': parsed.get('case_type'),
            'case_number': parsed.get('case_number'),
            'case_year': parsed.get('case_year'),
            'party_1': parsed.get('party_1'),
            'party_2': parsed.get('party_2'),
        })
        return data

    def commit(
        self,
        chat_id: str,
        action: str,
        payload: dict,
        case_id: Optional[int] = None,
        update_id: Optional[int] = None,
    ) -> tuple[int, dict]:
        body: dict[str, Any] = {
            'chat_id': str(chat_id),
            'action': action,
            'payload': payload,
        }
        if case_id is not None:
            body['case_id'] = case_id
        if update_id is not None:
            body['update_id'] = update_id
        return self._post('/api/telegram/commit/', body, allow_error=True)

    def create_reminder(
        self,
        chat_id: str,
        diary_entry_id: int,
        task: str,
        frequency: str,
        ramp_up: bool,
        start_on: Optional[str] = None,
    ) -> tuple[int, dict]:
        return self._post(
            '/api/telegram/reminder/',
            {
                'chat_id': str(chat_id),
                'diary_entry_id': diary_entry_id,
                'task': task,
                'frequency': frequency,
                'ramp_up': ramp_up,
                'start_on': start_on,
            },
            allow_error=True,
        )

    def get_due_reminders(self, force: bool = False) -> dict:
        _, data = self._post('/api/telegram/due-reminders/', {'force': force})
        return data

    def mark_reminders_sent(self, ids: list[int]) -> dict:
        _, data = self._post('/api/telegram/reminders-sent/', {'ids': ids})
        return data

    def get_pending_messages(self, limit: int = 50) -> list[dict]:
        data = self._get('/api/pending-messages/', params={'limit': limit})
        return data.get('messages', [])

    def mark_sent_batch(self, ids: list[int]) -> list[int]:
        if not ids:
            return []
        _, data = self._post('/api/mark-sent/', {'ids': ids})
        return data.get('sent', [])
