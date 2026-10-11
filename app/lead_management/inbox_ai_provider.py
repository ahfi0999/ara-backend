"""Existing inbox draft contract; no message delivery or CRM mutation."""
import json
import re
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings

SYSTEM_PROMPT = Path(__file__).with_name('inbox_ai_prompt.txt').read_text(encoding='utf-8')


class Draft(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    body: str = Field(min_length=1, max_length=1600)
    rationale: str = Field(min_length=1, max_length=240)
    confidence: int = Field(ge=1, le=100)


def enabled():
    cfg = get_settings()
    flag = cfg.inbox_ai_assist_enabled.strip().lower()
    if flag in ('false', '0'): return False
    if flag in ('true', '1'): return True
    return bool(cfg.openai_api_key.strip())


def model():
    return get_settings().openai_inbox_model.strip() or 'gpt-5.6-terra'


def redact(value, identifiers=(), limit=1200):
    result = str(value) if value is not None else ''
    for identifier in sorted((str(v).strip() for v in identifiers if v and len(str(v).strip()) >= 3), key=len, reverse=True):
        result = re.sub(re.escape(identifier), '[identifier removed]', result, flags=re.I)
    replacements = (
        (r'\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b', '[email removed]'),
        (r'(?:\+?\d[\d\s().-]{7,}\d)', '[phone removed]'),
        (r'(?:₹|\bINR\b|\bRs\.?)(?:\s*)[\d,.]+(?:\s*(?:lakhs|lakh|lac|k|l))?', '[amount removed]'),
        (r'\b(?:fee|fees|paid|payment|balance|due|discount|refund|invoice)\s*(?:is|was|of|:|-)?\s*[₹$]?\s*[\d,.]+(?:\s*(?:lakhs|lakh|lac|k|l))?', '[payment information removed]'),
        (r'\b(?:password|passwd|secret|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|otp|pin)\s*(?:is|:|=|-)?\s*[^\s,;]+', '[secret removed]'),
        (r'\b(?:account|a/c|card)\s*(?:no\.?|number|:|=|-)?\s*[\d -]{6,}\d\b', '[financial identifier removed]'),
        (r'https?://\S+', '[link removed]'),
    )
    for pattern, replacement in replacements:
        result = re.sub(pattern, replacement, result, flags=re.I)
    return result[:limit].strip()


def draft_reply(context):
    key = get_settings().openai_api_key.strip()
    if not key: raise ValueError('Draft provider unavailable')
    schema = Draft.model_json_schema()
    response = httpx.post('https://api.openai.com/v1/responses',
        headers={'Authorization': 'Bearer ' + key}, timeout=30, follow_redirects=False,
        json=dict(model=model(), instructions=SYSTEM_PROMPT,
            input="Draft the advisor's next reply from this JSON context:\n" + json.dumps(context),
            reasoning={'effort': 'none'}, max_output_tokens=700, store=False,
            text=dict(verbosity='low', format=dict(type='json_schema', name='inbox_reply_draft', strict=True, schema=schema))))
    response.raise_for_status()
    payload = response.json()
    if payload.get('status') not in (None, 'completed') or payload.get('error'):
        raise ValueError('Draft response incomplete')
    parts = [part for item in payload.get('output', []) for part in item.get('content', [])]
    if any(part.get('type') == 'refusal' for part in parts):
        raise ValueError('Draft unavailable')
    output = payload.get('output_text') or next((part.get('text') for part in parts if part.get('type') == 'output_text'), None)
    if not output: raise ValueError('Draft output missing')
    result = Draft.model_validate(json.loads(output))
    if not result.body.strip() or not result.rationale.strip(): raise ValueError('Draft output empty')
    return result
