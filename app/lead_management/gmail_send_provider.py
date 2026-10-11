"""Bounded MIME construction and Gmail delivery; no automatic send retries."""
import base64
import re
from dataclasses import dataclass
from email.headerregistry import Address
from email.errors import HeaderParseError
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate,make_msgid
from urllib.parse import urljoin

import httpx
from fastapi import HTTPException
from . import gmail_provider,media_streams

MAX_ATTACH=25*1024*1024
MAX_RAW=35*1024*1024


def email_address(value):
    if not isinstance(value,str) or not value or len(value)>320 or re.search(r'[\s<>\x00-\x1f\x7f,;]',value):return None
    try:
        address=Address(addr_spec=value)
        return address.addr_spec.lower() if address.username and address.domain and '.' in address.domain else None
    except (ValueError,IndexError,HeaderParseError):return None


def mime_message(sender,name,to,cc,subject,body,html,attachments,parent=None):
    if not email_address(sender) or not email_address(to) or any(not email_address(x) for x in cc):raise HTTPException(400,'Invalid email address')
    if any(re.search(r'[\r\n\x00]',str(value)) for value in (name or '',subject,parent or '')):raise HTTPException(400,'Invalid email header')
    message=EmailMessage(policy=SMTP)
    message['From']=Address(display_name=name or '',addr_spec=sender)
    message['To']=to
    if cc:message['Cc']=', '.join(cc)
    message['Subject']=subject;message['Date']=formatdate(localtime=False)
    message['Message-ID']=make_msgid(domain=sender.split('@')[1])
    if parent:
        message['In-Reply-To']=parent;message['References']=parent
    message.set_content(body)
    if html:message.add_alternative(html,subtype='html')
    total=0
    for meta,data in attachments:
        total+=len(data)
        if total>MAX_ATTACH:raise HTTPException(400,'Attachments exceed the 25 MB limit')
        mime=meta['content_type'].split(';')[0].strip()
        if not re.fullmatch(r'[\w.+-]+/[\w.+-]+',mime):mime='application/octet-stream'
        major,minor=mime.split('/')
        filename=re.sub(r'[\r\n\x00]','',meta['filename'])
        message.add_attachment(data,maintype=major,subtype=minor,filename=filename)
    raw=message.as_bytes()
    if len(raw)>MAX_RAW:raise HTTPException(400,'Encoded email exceeds the Gmail size limit')
    return base64.urlsafe_b64encode(raw).decode(),str(message['Message-ID'])


def download(meta,tenant,user_id,remaining):
    if meta['source']=='gmail_attachment':
        data=gmail_provider.attachment(tenant,meta['blob_url'],user_id)
        if len(data)>remaining:raise HTTPException(400,'Attachments exceed the 25 MB limit')
        return data
    url=meta['blob_url']
    try:
        with httpx.Client(timeout=20,follow_redirects=False) as client:
            for attempt in range(4):
                auth=media_streams.request_auth(url,meta['source'],redirect=attempt>0);headers={}
                if auth and auth[0]=='bearer':headers['Authorization']='Bearer '+auth[1];auth=None
                with client.stream('GET',url,headers=headers,auth=auth) as response:
                    if response.is_redirect:
                        next_url=urljoin(url,response.headers.get('location',''))
                        if next_url==url:raise ValueError()
                        url=next_url;continue
                    response.raise_for_status()
                    if int(response.headers.get('content-length','0'))>remaining:raise HTTPException(400,'Attachments exceed the 25 MB limit')
                    chunks=[];size=0
                    for chunk in response.iter_bytes(65536):
                        size+=len(chunk)
                        if size>remaining:raise HTTPException(400,'Attachments exceed the 25 MB limit')
                        chunks.append(chunk)
                    return b''.join(chunks)
    except (httpx.HTTPError,ValueError):raise HTTPException(502,'Email attachment could not be retrieved') from None
    raise HTTPException(502,'Too many attachment redirects')


@dataclass(frozen=True)
class SendResult:
    ok:bool
    message_id:str|None=None
    thread_id:str|None=None
    uncertain:bool=False
    error:str|None=None


def send(token,raw,thread=None):
    try:
        response=httpx.post('https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
            headers={'Authorization':'Bearer '+token},json=dict(raw=raw,**(dict(threadId=thread) if thread else {})),timeout=15,follow_redirects=False)
        if response.is_success:
            value=response.json()
            if not isinstance(value.get('id'),str) or not value['id']:raise ValueError()
            return SendResult(True,value['id'],value.get('threadId'))
        if 400<=response.status_code<500:
            return SendResult(False,error='Gmail rejected the message; check mailbox access and recipient details')
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):pass
    return SendResult(False,uncertain=True,error='Delivery is unconfirmed. Check Gmail Sent before trying again.')
