import datetime
import json
import logging
import os
import re
from typing import Literal, Optional

from openai import OpenAI
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

DEFAULT_NVIDIA_BASE_URL = 'https://integrate.api.nvidia.com/v1'
DEFAULT_LLM_MODEL = 'nvidia/nemotron-3.5-lightning-30b-a3b'


class ParsedMessage(BaseModel):
    message_type: Literal['diary_entry', 'advance', 'cnr', 'case_update', 'unrelated'] = 'unrelated'
    reason: str = ''
    cnr: Optional[str] = None
    case_type: Optional[str] = None
    case_number: Optional[str] = None
    case_year: Optional[int] = None
    party_1: Optional[str] = None
    party_2: Optional[str] = None
    previous_date: Optional[str] = None
    next_date: Optional[str] = None
    mediation_next_date: Optional[str] = None
    business: str = ''
    stage: Optional[str] = None
    is_mediation: bool = False
    mediation_clarification_needed: bool = False
    mentions_reminder: Optional[bool] = None
    wants_reminder: Optional[bool] = None


class ReminderExtraction(BaseModel):
    task: str = Field(default='Follow up on case')
    frequency: Literal['daily', 'alternate', 'twice_week', 'weekly'] = 'daily'
    ramp_up: bool = False
    start_on: Optional[str] = None


def strip_json_wrapper(raw: str) -> str:
    """Strip <think>...</think> blocks and markdown code fences from LLM output."""
    text = (raw or '').strip()
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE).strip()
    fence = re.search(r'```(?:json)?\s*(.*?)\s*```', text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    else:
        start = text.find('{')
        end = text.rfind('}')
        if start != -1 and end != -1 and end > start:
            text = text[start:end + 1]
    return text


def _get_client() -> tuple[OpenAI, str]:
    api_key = os.getenv('NVIDIA_API_KEY', '')
    base_url = os.getenv('NVIDIA_BASE_URL', DEFAULT_NVIDIA_BASE_URL)
    model = os.getenv('LLM_MODEL', DEFAULT_LLM_MODEL)
    if not api_key:
        raise RuntimeError('NVIDIA_API_KEY is not set.')
    return OpenAI(api_key=api_key, base_url=base_url, timeout=60), model


def _call_json(system_prompt: str, user_text: str) -> dict:
    client, model = _get_client()
    resp = client.chat.completions.create(
        model=model,
        temperature=0,
        messages=[
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_text},
        ],
    )
    content = resp.choices[0].message.content or '{}'
    cleaned = strip_json_wrapper(content)
    return json.loads(cleaned)


def parse_message(text: str) -> ParsedMessage:
    today = datetime.date.today()
    today_str = today.strftime('%d-%m-%Y')
    year_str = str(today.year)

    system_prompt = f"""You are a legal assistant for an Indian law firm. Today's date is {today_str} (current year: {year_str}).
Classify AND extract the user's message into a SINGLE strict JSON object with these exact keys:
{{
  "message_type": "diary_entry" | "advance" | "cnr" | "case_update" | "unrelated",
  "reason": "brief reason",
  "cnr": "16-char uppercase CNR or null",
  "case_type": "e.g. OS, CC, MC, CRL_MISC, WP or null",
  "case_number": "numeric case number only or null",
  "case_year": 4-digit integer or null,
  "party_1": "first party name or null",
  "party_2": "second party name or null",
  "previous_date": "DD-MM-YYYY appearance date or null if today/unspecified",
  "next_date": "DD-MM-YYYY next hearing date or null",
  "mediation_next_date": "DD-MM-YYYY separate mediation date only if distinct from court next_date, else null",
  "business": "concise court proceedings/orders only, do NOT repeat case number or party names",
  "stage": "current stage (e.g. Cross of PW1, Arguments, Evidence, Mediation) or null",
  "is_mediation": true/false,
  "mediation_clarification_needed": true/false,
  "mentions_reminder": true/false/null,
  "wants_reminder": true/false/null
}}

Rules:
- Return ONLY the JSON object. No prose, no markdown fences.
- If the message contains a 16-character alphanumeric CNR code, set message_type="cnr" and extract cnr (and case_type/case_number/case_year if present).
- If the message is advancing/preponing/postponing an existing case's next hearing date, set message_type="advance" and put the NEW date in next_date.
- If the message is a regular court appearance update, set message_type="diary_entry".
- If the message is an automated eCourts notice, set message_type="case_update".
- Otherwise set message_type="unrelated".
- If a date omits the year (e.g. "31/7"), assume {year_str}.
- For "cc/6759/23", extract case_type="CC", case_number="6759", case_year=2023.
- is_mediation=true ONLY for an actual mediation session at a mediation centre.
- mediation_clarification_needed=true ONLY when mediation is mentioned and it is genuinely unclear whether it was a court hearing or an actual mediation session.
"""
    data = _call_json(system_prompt, text)
    parsed = ParsedMessage.model_validate(data)
    if parsed.cnr:
        parsed.cnr = parsed.cnr.strip().upper()
    return parsed


def parse_reminder(text: str, next_date_str: str) -> ReminderExtraction:
    today = datetime.date.today().strftime('%d-%m-%Y')
    system_prompt = f"""Extract reminder details from the user's message into a SINGLE strict JSON object.
Today is {today}. Next hearing date is {next_date_str}.
Return ONLY valid JSON with these exact keys:
{{
  "task": "short task description",
  "frequency": "daily" | "alternate" | "twice_week" | "weekly",
  "ramp_up": true/false,
  "start_on": "DD-MM-YYYY"
}}
Default frequency to "daily", ramp_up to false, and start_on to "{today}" if unspecified."""
    data = _call_json(system_prompt, text)
    return ReminderExtraction.model_validate(data)
