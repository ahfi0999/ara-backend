"""Admin-only setup checks. Never return credential values or mark delivery verified."""
import re
import secrets
from typing import Literal
from urllib.parse import urlsplit
import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from .lead_connection_store import get_settings
from .lead_management.identity import LeadAdmin
from .lead_management.database import tenant_session, default_tenant

router = APIRouter(prefix='/api/lms/leads/integrations', tags=['Lead connections'])
Provider = Literal['website', 'twilio', 'interakt', 'meta', 'email', 'facebook']
REQUIRED = {
    'website': ['intake_api_key'],
    'twilio': ['twilio_account_sid', 'twilio_auth_token', 'twilio_whatsapp_from', 'twilio_webhook_url'],
    'interakt': ['interakt_webhook_secret'],
    'meta': ['meta_app_secret', 'meta_verify_token', 'meta_whatsapp_business_account_id', 'meta_whatsapp_phone_number_id'],
    'facebook': ['meta_app_secret', 'meta_verify_token', 'meta_page_id', 'meta_page_access_token', 'meta_lead_form_ids', 'meta_graph_version'],
    'email': ['google_client_id', 'google_client_secret', 'google_redirect_uri', 'google_state_secret', 'cron_secret'],
}
PATHS = {'website': '/leads/intake', 'twilio': '/webhooks/twilio', 'interakt': '/webhooks/interakt',
         'meta': '/webhooks/meta', 'facebook': '/webhooks/meta'}

FIELDS = {
    'website': [('intake_api_key','Website access key',True)],
    'twilio': [('twilio_account_sid','Account SID',False),('twilio_auth_token','Auth token',True),('twilio_whatsapp_from','WhatsApp number (with country code)',False),('twilio_sms_from','SMS number (optional)',False)],
    'interakt': [('interakt_webhook_secret','Webhook secret',True)],
    'meta': [('meta_app_secret','App secret',True),('meta_verify_token','Webhook verification token',True),('meta_whatsapp_business_account_id','WhatsApp Business Account ID',False),('meta_whatsapp_phone_number_id','Phone Number ID',False)],
    'facebook': [('meta_app_secret','App secret',True),('meta_verify_token','Webhook verification token',True),('meta_page_id','Facebook Page ID',False),('meta_page_access_token','Page access token',True),('meta_lead_form_ids','Form IDs (comma separated)',False),('meta_graph_version','Graph API version (e.g. v24.0)',False)],
    'email': [('google_client_id','Google client ID',False),('google_client_secret','Google client secret',True)],
}


def form_fields(provider, cfg):
    fields = FIELDS[provider] + ([] if provider == 'email' else [('lead_public_base_url','Public backend URL',False)])
    return [{'key':key, 'label':label, 'secret':secret, 'saved':bool(getattr(cfg,key)),
             'value':'' if secret else getattr(cfg,key)} for key,label,secret in fields]


class ConnectionForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    values: dict[str,str] = Field(max_length=12)


@router.put('/setup/{provider}')
def save(provider: Provider, body: ConnectionForm, user: LeadAdmin):
    from .lead_connection_store import save_settings
    cfg=get_settings()
    allowed={f['key'] for f in form_fields(provider,cfg)}
    if set(body.values)-allowed or any(len(v)>8192 for v in body.values.values()):
        raise HTTPException(422,'Unsupported connection field or value too long')
    # Blank password boxes preserve the existing credential. Secrets are never returned.
    secret_keys={key for key,_,secret in FIELDS[provider] if secret}
    values={k:v.strip() for k,v in body.values.items() if k not in secret_keys or v.strip()}
    merged=cfg.model_copy(update=values)
    if provider!='email':
        base=public_base(merged)
        if not base: raise HTTPException(422,'Enter a public HTTPS backend URL')
        values['lead_public_base_url']=base
        if provider=='twilio': values['twilio_webhook_url']=base+'/api/lead-management/webhooks/twilio'
    else:
        origin=urlsplit(cfg.lead_management_web_app_url)
        values['google_redirect_uri']=f'{origin.scheme}://{origin.netloc}/admin/lead-management/api/auth/google/callback'
        values['google_state_secret']=cfg.google_state_secret or secrets.token_urlsafe(48)
        values['gmail_sync_mode']='all'
    merged=cfg.model_copy(update=values)
    required=[key for key in REQUIRED[provider] if key!='cron_secret']
    if any(not getattr(merged,key).strip() for key in required):
        raise HTTPException(422,'Complete all required connection fields')
    if provider=='twilio' and not (re.fullmatch(r'AC[0-9a-fA-F]{32}',merged.twilio_account_sid) and re.fullmatch(r'\+?[1-9][0-9]{6,14}',merged.twilio_whatsapp_from)):
        raise HTTPException(422,'Enter a valid Account SID and international WhatsApp number')
    for key in ('meta_page_id','meta_whatsapp_business_account_id','meta_whatsapp_phone_number_id'):
        if key in values and not re.fullmatch(r'[0-9]+',values[key]): raise HTTPException(422,'Account and Page IDs must contain only digits')
    if 'meta_lead_form_ids' in values and not re.fullmatch(r'[0-9]+(?:\s*,\s*[0-9]+)*',values['meta_lead_form_ids']):
        raise HTTPException(422,'Enter form IDs separated by commas')
    if 'meta_graph_version' in values and not re.fullmatch(r'v[0-9]+\.0',values['meta_graph_version']):
        raise HTTPException(422,'Enter an API version such as v24.0')
    save_settings(user.tenant_id, values)
    return {**setup(provider,user), 'message':'Details saved. Secrets remain hidden.'}


def public_base(cfg):
    value = cfg.lead_public_base_url.strip().rstrip('/')
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ''
    if parsed.scheme != 'https' or not parsed.hostname or parsed.hostname in ('localhost', '127.0.0.1', '::1') or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return ''
    return value


def setup(provider, user):
    cfg = get_settings()
    missing = [key.upper() for key in REQUIRED[provider] if not getattr(cfg, key).strip()]
    base = public_base(cfg)
    if provider != 'email' and not base: missing.append('LEAD_PUBLIC_BASE_URL')
    checks = []
    if provider != 'email':
        checks.append({'label': 'Incoming enquiries belong to this workspace', 'ok': str(default_tenant()) == str(user.tenant_id)})
    if provider == 'email':
        from .lead_management.provider_oauth import config
        valid = True
        try: config('google')
        except HTTPException: valid = False
        checks.append({'label': 'Google sign-in configured', 'ok': valid})
        with tenant_session(user.tenant_id) as session:
            connected = bool(session.scalar(text('SELECT count(*) FROM gmail_account WHERE tenant_id=:tenant AND is_shared AND revoked_at IS NULL'), {'tenant': user.tenant_id}))
        checks.extend([{'label': 'Shared mailbox signed in', 'ok': connected},
                       {'label': 'Import from new senders enabled', 'ok': cfg.gmail_sync_mode == 'all'}])
    if provider == 'twilio':
        checks.append({'label': 'Account SID and international WhatsApp number have valid formats',
                       'ok': bool(re.fullmatch(r'AC[0-9a-fA-F]{32}', cfg.twilio_account_sid) and re.fullmatch(r'\+?[1-9][0-9]{6,14}', cfg.twilio_whatsapp_from))})
        checks.append({'label': 'Signature URL matches the callback below', 'ok': bool(base) and cfg.twilio_webhook_url == base + '/api/lead-management/webhooks/twilio'})
    if provider == 'facebook':
        checks.append({'label': 'Page, selected form IDs and Graph API version have valid formats',
                       'ok': bool(re.fullmatch(r'[0-9]+', cfg.meta_page_id) and re.fullmatch(r'[0-9]+(?:\s*,\s*[0-9]+)*', cfg.meta_lead_form_ids.strip()) and re.fullmatch(r'v[0-9]+\.0', cfg.meta_graph_version))})
    return {'provider': provider, 'missing': missing, 'checks': checks,
            'fields':form_fields(provider,cfg),
            'googleCallback':cfg.google_redirect_uri or cfg.lead_management_web_app_url.split('/admin/')[0]+'/admin/lead-management/api/auth/google/callback',
            'callbackUrl': base + '/api/lead-management' + PATHS[provider] if base and provider in PATHS else None,
            'configured': not missing and all(c['ok'] for c in checks), 'deliveryVerified': False,
            'canSignIn': provider == 'email' and checks[0]['ok']}


@router.get('/setup/{provider}')
def details(provider: Provider, user: LeadAdmin):
    return setup(provider, user)


@router.post('/check/{provider}')
def check(provider: Provider, user: LeadAdmin):
    result = setup(provider, user)
    if not result['configured']:
        return {**result, 'message': 'Complete the missing setup steps, then check again.'}
    cfg = get_settings()
    # Read-only account check; never sends a message or creates a test lead.
    if provider == 'twilio':
        try:
            response = httpx.get('https://api.twilio.com/2010-04-01/Accounts/' + cfg.twilio_account_sid + '.json',
                                auth=(cfg.twilio_account_sid, cfg.twilio_auth_token), timeout=10, follow_redirects=False)
            ok = response.is_success and response.json().get('status') == 'active'
        except (httpx.HTTPError, ValueError, AttributeError): ok = False
        result['checks'].append({'label': 'Twilio account credentials accepted', 'ok': ok})
        result['configured'] = ok
    return {**result, 'message': ('Setup checks passed. Send a real test enquiry and confirm it appears in Leads. This check does not verify delivery.'
                                 if result['configured'] else 'Account check failed. Review credentials and account status.')}
