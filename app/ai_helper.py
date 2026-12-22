"""Existing single-question helper. No prompts or answers are written to logs."""
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, require_permission
from .ai_provider import ai_config, complete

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
    # The provider an admin chose in Setup -> AI, else the settings-file OpenAI key (gpt-4) as before.
    config = ai_config()
    if not config:
        raise HTTPException(503, 'AI responses are not configured')
    remaining = reserve(principal.subject)
    response.headers['X-RateLimit-Limit'] = '10'
    response.headers['X-RateLimit-Remaining'] = str(remaining)
    try:
        content = complete('You are Fiona AI, a helpful assistant for people learning software skills.',
            body.question + ".don't answer if question is not related to software industry. Format the response in markdown format.",
            config=config, max_tokens=2000, timeout=60, user=principal.subject)
    except Exception:
        raise HTTPException(503, 'AI responses are unavailable. Please try again later') from None
    return {'answer': content}
