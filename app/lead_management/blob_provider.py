"""Vercel Blob protocol compatible with the installed @vercel/blob 2.8.1.

Client tokens are signed locally. Metadata and delete calls use the fixed API
origin, never an arbitrary caller-provided URL with storage credentials.
"""
import base64
import hashlib
import hmac
import json
import re
import time
from urllib.parse import urlsplit,unquote

import httpx
from fastapi import HTTPException
from ..config import get_settings

MAX_BYTES=100*1024*1024
ALLOWED_TYPES=(
    'image/jpeg','image/png','image/gif','image/webp','video/mp4','video/3gpp','video/quicktime',
    'audio/mpeg','audio/mp4','audio/aac','audio/amr','audio/ogg','application/pdf','application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document','application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','application/vnd.ms-powerpoint',
    'application/vnd.openxmlformats-officedocument.presentationml.presentation','text/plain','text/csv','application/rtf',
    'application/zip','application/x-zip-compressed','application/x-rar-compressed','application/x-7z-compressed','application/gzip','application/x-tar')


def credentials():
    token=get_settings().blob_read_write_token.strip()
    match=re.fullmatch(r'vercel_blob_rw_([A-Za-z0-9]+)_.+',token)
    if not match:raise HTTPException(503,'Media storage is not configured')
    return token,match.group(1)


def validate_path(path,tenant,user):
    prefix=f'tenants/{tenant}/{user}/'
    if not path.startswith(prefix) or not re.fullmatch(r'[0-9a-f]{16}-[A-Za-z0-9_.-]+',path[len(prefix):]) or len(path)>400:
        raise HTTPException(400,'Invalid upload path')
    return path


def validate_url(url):
    _,store=credentials()
    try:
        parsed=urlsplit(url)
        valid=(parsed.scheme=='https' and parsed.hostname in (f'{store.lower()}.public.blob.vercel-storage.com',f'{store.lower()}.private.blob.vercel-storage.com')
            and not any((parsed.username,parsed.password,parsed.port,parsed.query,parsed.fragment)))
    except ValueError:valid=False
    if not valid:
        raise HTTPException(400,'Invalid storage URL')
    return unquote(parsed.path.lstrip('/'))


def client_token(path):
    token,store=credentials()
    payload=dict(allowedContentTypes=list(ALLOWED_TYPES),maximumSizeInBytes=MAX_BYTES,addRandomSuffix=True,allowOverwrite=False,
        pathname=path,validUntil=int(time.time()*1000)+3600000)
    encoded=base64.b64encode(json.dumps(payload,separators=(',',':')).encode()).decode()
    signature=hmac.new(token.encode(),encoded.encode(),hashlib.sha256).hexdigest()
    return 'vercel_blob_client_'+store+'_'+base64.b64encode((signature+'.'+encoded).encode()).decode()


def headers():
    token,store=credentials()
    return {'Authorization':'Bearer '+token,'x-api-version':'12','x-vercel-blob-store-id':store}


def head(url):
    validate_url(url)
    try:
        response=httpx.get('https://vercel.com/api/blob',params={'url':url},headers=headers(),timeout=10,follow_redirects=False)
        if response.status_code==404:raise HTTPException(404,'Uploaded file not found')
        response.raise_for_status()
        value=response.json()
        if not isinstance(value,dict):raise ValueError()
        return value
    except (httpx.HTTPError,ValueError):raise HTTPException(503,'Could not verify the uploaded file') from None


def delete(path_or_url):
    # Called with a trusted database row after authorization and usage checks.
    try:
        response=httpx.post('https://vercel.com/api/blob/delete',headers=headers(),json={'urls':[path_or_url]},timeout=10,follow_redirects=False)
        response.raise_for_status()
    except httpx.HTTPError:raise HTTPException(503,'Could not remove the stored file; please try again later') from None
