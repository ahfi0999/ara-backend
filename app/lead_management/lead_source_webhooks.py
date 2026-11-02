"""Inbound lead capture only: no campaigns, outbound messages or consent changes."""
import hashlib
import hmac
import json
import re

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse

from ..lead_connection_store import get_settings
from .intake import IntakeBody, capture
from .website_chat import allow
from .twilio_webhook import OUT, IN

router = APIRouter(prefix='/api/lead-management/webhooks', tags=['Lead source connections'])


async def signed_payload(request, secret, header):
    if not secret.strip():
        raise HTTPException(503, 'Connection has not been configured')
    if not allow('lead-webhook:' + (request.client.host if request.client else 'unknown'), 120):
        raise HTTPException(429, 'Too many requests')
    chunks = []; size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > 1024 * 1024:
            raise HTTPException(413, 'Request too large')
        chunks.append(chunk)
    raw = b''.join(chunks)
    expected = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get(header, '')):
        raise HTTPException(401, 'Invalid webhook signature')
    try:
        data = json.loads(raw)
        if not isinstance(data, dict): raise ValueError()
        return data
    except (ValueError, UnicodeError):
        raise HTTPException(400, 'Invalid webhook payload') from None


def phone(value):
    value = str(value or '').strip().lstrip('+')
    if not re.fullmatch(r'[1-9][0-9]{6,14}', value):
        raise HTTPException(400, 'A complete international phone number is required')
    return '+' + value


def import_contact(name, number, source, note=''):
    if note.strip().lower() in OUT | IN:
        return  # Consent control messages are not sales enquiries.
    return capture(IntakeBody(name=str(name or number)[:200], phone=phone(number),
                              source=source, notes=str(note)[:5000]), 'provider')


def interakt(data):
    if data.get('type') != 'message_received': return 0
    try:
        customer = data['data']['customer']; message = data['data']['message']
        if not message.get('id'): raise ValueError()
        note = message.get('message') or ''
        if not isinstance(note, str): note = ''
        result = import_contact(customer.get('traits', {}).get('name'),
                                customer['channel_phone_number'], 'WhatsApp', note)
        return int(bool(result))
    except (KeyError, TypeError, AttributeError, ValueError):
        raise HTTPException(400, 'Invalid Interakt enquiry') from None


@router.post('/interakt')
async def receive_interakt(request: Request):
    data = await signed_payload(request, get_settings().interakt_webhook_secret, 'interakt-signature')
    return {'ok': True, 'processed': await run_in_threadpool(interakt, data)}


@router.get('/meta')
def verify_meta(request: Request):
    token = get_settings().meta_verify_token
    supplied = request.query_params.get('hub.verify_token', '')
    if not token or request.query_params.get('hub.mode') != 'subscribe' or not hmac.compare_digest(token, supplied):
        raise HTTPException(403, 'Webhook verification failed')
    challenge = request.query_params.get('hub.challenge', '')
    if not re.fullmatch(r'[0-9]{1,200}', challenge):
        raise HTTPException(400, 'Invalid verification challenge')
    return PlainTextResponse(challenge)


def fetch_ad_lead(lead_id, cfg):
    if not re.fullmatch(r'[0-9]+', str(lead_id)) or not re.fullmatch(r'v[0-9]+\.0', cfg.meta_graph_version):
        raise HTTPException(400, 'Invalid Meta lead or API version')
    try:
        response = httpx.get(f'https://graph.facebook.com/{cfg.meta_graph_version}/{lead_id}',
            params={'fields': 'id,form_id,field_data'},
            headers={'Authorization': 'Bearer ' + cfg.meta_page_access_token}, timeout=10, follow_redirects=False)
        if not response.is_success: raise ValueError()
        result = response.json()
        if not isinstance(result, dict) or str(result.get('id')) != str(lead_id): raise ValueError()
        return result
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, 'Could not retrieve the Meta lead; check Page access') from None


def meta(data):
    cfg = get_settings(); count = 0
    try:
        for entry in data.get('entry', []):
            for change in entry.get('changes', []):
                value = change.get('value', {})
                if data.get('object') == 'whatsapp_business_account' and change.get('field') == 'messages':
                    if not cfg.meta_whatsapp_business_account_id or not cfg.meta_whatsapp_phone_number_id:
                        raise HTTPException(503, 'Meta WhatsApp is not configured')
                    if str(entry.get('id')) != cfg.meta_whatsapp_business_account_id or str(value.get('metadata', {}).get('phone_number_id')) != cfg.meta_whatsapp_phone_number_id:
                        raise HTTPException(403, 'WhatsApp account does not match this environment')
                    names = {c.get('wa_id'): c.get('profile', {}).get('name') for c in value.get('contacts', [])}
                    for message in value.get('messages', []):
                        if not message.get('id') or message.get('type') in ('system', 'unsupported'): continue
                        note = message.get('text', {}).get('body', '')
                        result = import_contact(names.get(message.get('from')), message.get('from'), 'WhatsApp', note)
                        count += int(bool(result))
                elif data.get('object') == 'page' and change.get('field') == 'leadgen':
                    forms = {item.strip() for item in cfg.meta_lead_form_ids.split(',') if item.strip()}
                    if not all((cfg.meta_page_id, cfg.meta_page_access_token, cfg.meta_graph_version)) or not forms:
                        raise HTTPException(503, 'Meta Lead Ads is not configured')
                    if str(entry.get('id')) != cfg.meta_page_id or str(value.get('page_id')) != cfg.meta_page_id:
                        raise HTTPException(403, 'Page does not match this environment')
                    if str(value.get('form_id')) not in forms: continue
                    lead = fetch_ad_lead(value.get('leadgen_id'), cfg)
                    if str(lead.get('form_id')) != str(value.get('form_id')):
                        raise HTTPException(403, 'Lead form does not match')
                    fields = {f['name']: f.get('values', [''])[0] for f in lead.get('field_data', []) if f.get('values')}
                    name = fields.get('full_name') or ' '.join(filter(None, [fields.get('first_name'), fields.get('last_name')])) or 'Ad enquiry'
                    capture(IntakeBody(name=name, email=fields.get('email'), phone=fields.get('phone_number'), source='Facebook'), 'provider')
                    count += 1
        return count
    except (KeyError, TypeError, AttributeError, ValueError):
        raise HTTPException(400, 'Invalid Meta enquiry; name and email or phone are required') from None


@router.post('/meta')
async def receive_meta(request: Request):
    data = await signed_payload(request, get_settings().meta_app_secret, 'x-hub-signature-256')
    return {'ok': True, 'processed': await run_in_threadpool(meta, data)}
