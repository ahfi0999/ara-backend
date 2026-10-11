"""Bounded Exotel REST calls; credentials stay on approved provider origins."""
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException
from ..config import get_settings


def e164(value):
    digits = re.sub(r'\D', '', value or '')
    return '+' + digits if 8 <= len(digits) <= 15 else ''


def configured():
    cfg = get_settings()
    callback = urlsplit(cfg.exotel_webhook_base_url)
    if (not all((cfg.exotel_sid.strip(),cfg.exotel_api_key.strip(),cfg.exotel_api_token.strip(),e164(cfg.exotel_virtual_number)))
        or cfg.exotel_subdomain not in ('api.in.exotel.com','api.exotel.com')
        or callback.scheme != 'https' or not callback.hostname or callback.username or callback.password or callback.query or callback.fragment):
        raise HTTPException(503, 'Exotel calling is not configured')
    return cfg


@dataclass
class CallResult:
    ok: bool
    call_sid: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    uncertain: bool = False


def initiate(cfg, agent, customer, work_item):
    try:
        response = httpx.post(f'https://{cfg.exotel_subdomain}/v1/Accounts/{quote(cfg.exotel_sid.strip(),safe="")}/Calls/connect',
            auth=(cfg.exotel_api_key.strip(),cfg.exotel_api_token.strip()),timeout=8,follow_redirects=False,
            data={'From':agent,'To':customer,'CallerId':e164(cfg.exotel_virtual_number),'CallType':'trans',
                'TimeLimit':'1800','TimeOut':'30','Record':'true','CustomField':str(work_item or '')[:128],
                'StatusCallback':cfg.exotel_webhook_base_url.rstrip('/')+'/status','StatusCallbackContentType':'application/json',
                'StatusCallbackEvents':['terminal','answered']})
        payload = response.json()
        sid = payload.get('Call',{}).get('Sid')
        if response.is_success and isinstance(sid,str) and sid.strip(): return CallResult(True,call_sid=sid)
        if response.is_success or response.status_code >= 500:
            return CallResult(False,error_code='provider_unconfirmed',error_message='Call status could not be confirmed. Check the call history before trying again.',uncertain=True)
        return CallResult(False,error_code='provider_rejected',error_message='The calling provider did not accept this call.')
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        return CallResult(False,error_code='provider_unconfirmed',error_message='Call status could not be confirmed. Check the call history before trying again.',uncertain=True)


def details(call_sid):
    cfg=configured()
    if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}',call_sid):raise HTTPException(400,'Invalid call reference')
    try:
        response=httpx.get(f'https://{cfg.exotel_subdomain}/v1/Accounts/{quote(cfg.exotel_sid.strip(),safe="")}/Calls/{quote(call_sid,safe="")}.json',
            params={'details':'true'},auth=(cfg.exotel_api_key.strip(),cfg.exotel_api_token.strip()),timeout=8,follow_redirects=False)
        if response.status_code==404:return None
        response.raise_for_status();call=response.json()['Call']
        if not isinstance(call,dict) or call.get('Sid')!=call_sid or call.get('AccountSid')!=cfg.exotel_sid.strip():raise ValueError()
        return call
    except (httpx.HTTPError,ValueError,TypeError,KeyError):raise HTTPException(502,'Call details could not be verified') from None
