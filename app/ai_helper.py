"""Existing single-question helper. No prompts or answers are written to logs."""
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Annotated
import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, require_permission
from .config import get_settings

router = APIRouter(prefix='/api/lms/utils', tags=['AI helper'])
_usage = OrderedDict()
_lock = Lock()


def reserve(subject):
    # Preserve the bounded, per-process limiter used by the original single server.
    now = monotonic()
    with _lock:
        for key in list(_usage):
            if _usage[key][0] <= now:
                del _usage[key]
        expires, count = _usage.get(subject, (now + 600, 0))
        if count >= 10:
            raise HTTPException(429, 'Rate limit exceeded', headers={'Retry-After': str(max(1, int(expires-now))), 'X-RateLimit-Limit': '10', 'X-RateLimit-Remaining': '0'})
        _usage[subject] = (expires, count + 1)
        _usage.move_to_end(subject)
        while len(_usage) > 300:
            _usage.popitem(last=False)
    return 9 - count


class Question(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=20000)


@router.post('/fiona-ai')
@router.post('/kona-ai', include_in_schema=False)
def answer(body: Question, response: Response, principal: Annotated[Principal, Depends(require_permission('read:my-training'))]):
    key = get_settings().openai_api_key
    if not key:
        raise HTTPException(503, 'AI responses are not configured')
    remaining = reserve(principal.subject)
    response.headers['X-RateLimit-Limit'] = '10'
    response.headers['X-RateLimit-Remaining'] = str(remaining)
    try:
        result = httpx.post('https://api.openai.com/v1/chat/completions',
            headers={'Authorization': 'Bearer ' + key}, timeout=60, follow_redirects=False,
            json={'model': 'gpt-4', 'user': principal.subject, 'messages': [{'role': 'user',
                'content': body.question + ".don't answer if question is not related to software industry. Format the response in markdown format."}]})
        result.raise_for_status()
        content = result.json()['choices'][0]['message']['content'] or ''
        if not isinstance(content, str):
            raise ValueError()
    except Exception:
        raise HTTPException(503, 'AI responses are unavailable. Please try again later') from None
    return {'answer': content}
