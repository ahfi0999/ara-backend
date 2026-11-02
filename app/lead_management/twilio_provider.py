"""Native Twilio send contract, without retries on ambiguous provider outcomes."""
import json
import re
from dataclasses import dataclass
from urllib.parse import quote,urlsplit
import httpx
from fastapi import HTTPException
from ..lead_connection_store import get_settings
from .exotel_provider import e164


@dataclass
class SendResult:
    ok:bool
    sid:str|None=None
    error_code:str|None=None
    error_message:str|None=None
    uncertain:bool=False


def configured():
    cfg=get_settings();url=urlsplit(cfg.twilio_webhook_url)
    if (not re.fullmatch(r'AC[0-9a-fA-F]{32}',cfg.twilio_account_sid.strip()) or not cfg.twilio_auth_token.strip()
        or not e164(cfg.twilio_sms_from) or not e164(cfg.twilio_whatsapp_from)
        or url.scheme!='https' or not url.hostname or url.username or url.password or url.query or url.fragment):
        raise HTTPException(503,'Twilio messaging is not configured')
    return cfg


def send(cfg,channel,to,body,media_urls=(),content_sid=None,variables=None):
    prefix='whatsapp:' if channel=='whatsapp' else ''
    form={'From':prefix+e164(cfg.twilio_whatsapp_from if channel=='whatsapp' else cfg.twilio_sms_from),'To':prefix+to}
    if content_sid:
        form['ContentSid']=content_sid
        if variables:form['ContentVariables']=json.dumps(variables)
    else:
        if body:form['Body']=body
        if media_urls:form['MediaUrl']=list(media_urls)
    try:
        response=httpx.post('https://api.twilio.com/2010-04-01/Accounts/'+quote(cfg.twilio_account_sid.strip(),safe='')+'/Messages.json',
            auth=(cfg.twilio_account_sid.strip(),cfg.twilio_auth_token.strip()),data=form,timeout=5,follow_redirects=False)
        payload=response.json();sid=payload.get('sid')
        if response.is_success and isinstance(sid,str) and sid.strip():return SendResult(True,sid=sid)
        if response.is_success or response.status_code>=500:return SendResult(False,error_code='provider_unconfirmed',error_message='Message status is unconfirmed. Check the conversation before retrying.',uncertain=True)
        code=payload.get('code',payload.get('error_code'))
        return SendResult(False,error_code=str(code)[:40] if isinstance(code,(int,str)) else 'provider_rejected',error_message='The messaging provider rejected this message. Check the recipient, template and channel requirements.')
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        return SendResult(False,error_code='provider_unconfirmed',error_message='Message status is unconfirmed. Check the conversation before retrying.',uncertain=True)


def validate_media(channel,mime,size):
    mime=mime.lower().split(';')[0].strip()
    if channel=='sms':cap=5*1024*1024 if mime in ('image/jpeg','image/png','image/gif') else 0
    elif mime in ('image/jpeg','image/png'):cap=5*1024*1024
    elif mime in ('video/mp4','video/3gpp','audio/aac','audio/mp4','audio/amr','audio/mpeg','audio/ogg'):cap=16*1024*1024
    elif mime in ('application/pdf','application/msword','application/vnd.ms-excel','application/vnd.ms-powerpoint',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'application/vnd.openxmlformats-officedocument.presentationml.presentation','text/plain'):cap=100*1024*1024
    else:cap=0
    if not cap:raise HTTPException(400,'This attachment type is not supported on '+channel)
    if size<0 or size>cap:raise HTTPException(400,'Attachment exceeds the '+channel+' size limit')
