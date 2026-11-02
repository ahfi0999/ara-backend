"""Twilio Content API. Credentials never leave the fixed provider origin."""
import re
from urllib.parse import urlsplit
import httpx
from fastapi import HTTPException
from ..lead_connection_store import get_settings

BASE='https://content.twilio.com/v1'
SID=re.compile(r'^HX[0-9a-fA-F]{32}$')


class NotConfigured(HTTPException):
    def __init__(self):super().__init__(503,'Twilio Content API is not configured')


def request(path,body=None,missing_ok=False):
    url=BASE+path if path.startswith('/') else path
    parsed=urlsplit(url)
    if parsed.scheme!='https' or parsed.netloc!='content.twilio.com' or not parsed.path.startswith('/v1/Content') or parsed.fragment:
        raise HTTPException(502,'Invalid Twilio pagination URL')
    settings=get_settings()
    if not settings.twilio_account_sid.strip() or not settings.twilio_auth_token.strip():raise NotConfigured()
    try:
        with httpx.Client(timeout=10,follow_redirects=False) as client:
            response=client.request('GET' if body is None else 'POST',url,auth=(settings.twilio_account_sid.strip(),settings.twilio_auth_token.strip()),json=body)
        if missing_ok and response.status_code==404:return None
        if not response.is_success:raise HTTPException(502,f'Twilio Content API returned HTTP {response.status_code}')
        result=response.json()
        if not isinstance(result,dict):raise ValueError()
        return result
    except (httpx.HTTPError,ValueError):raise HTTPException(502,'Twilio Content API is unavailable') from None


def template(raw):
    if not SID.fullmatch(str(raw.get('sid',''))):raise HTTPException(502,'Twilio returned an invalid template')
    return dict(sid=raw['sid'],friendlyName=str(raw.get('friendly_name') or ''),language=raw.get('language'),types=raw.get('types') or {},variables=raw.get('variables') or {})


def list_templates():
    out=[];url='/Content?PageSize=100';seen=set()
    for _ in range(100):
        if url in seen:raise HTTPException(502,'Twilio pagination repeated')
        seen.add(url);data=request(url)
        contents=data.get('contents')
        if not isinstance(contents,list):raise HTTPException(502,'Twilio returned an invalid template list')
        out.extend(template(row) for row in contents)
        url=(data.get('meta') or {}).get('next_page_url')
        if not url:return out
    raise HTTPException(502,'Twilio template list exceeded pagination limit')


def fetch_template(sid):
    raw=request('/Content/'+sid,missing_ok=True)
    return template(raw) if raw else None


def approval(raw,category='',name=None):
    # GET wraps the result; POST returns the approval object directly.
    value=raw.get('whatsapp',raw)
    return dict(status=value.get('status') or 'unknown',category=value.get('category') or category,
        rejectionReason=value.get('rejection_reason') or None,contentType=value.get('content_type'),name=value.get('name') or name)


def fetch_approval(sid):return approval(request('/Content/'+sid+'/ApprovalRequests'))
def create_template(body):return template(request('/Content',body))
def submit(sid,category,name):return approval(request('/Content/'+sid+'/ApprovalRequests/whatsapp',dict(category=category,name=name)),category,name)


def variable_names(value):
    names=[]
    def add(name):
        name=name.strip()
        if name and name not in names:names.append(name)
    def walk(node):
        if isinstance(node,str):
            for name in re.findall(r'\{\{\s*([^}]+?)\s*\}\}',node):add(name)
        elif isinstance(node,dict):
            for child in node.values():walk(child)
        elif isinstance(node,list):
            for child in node:walk(child)
    walk(value['types'])
    for key in value['variables']:add(key)
    return names
