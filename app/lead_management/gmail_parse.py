"""Flatten Gmail MIME and retain the existing CRM mailbox import filters."""
import base64
import html
import re
from datetime import datetime,timezone
from email.utils import getaddresses
from .gmail_send_provider import email_address


def addresses(value):
    return [(name,email_address(email)) for name,email in getaddresses([value or '']) if email_address(email)]


def plain_html(value):
    value=re.sub(r'<(style|script)\b[^>]*>.*?</\1>','',value,flags=re.I|re.S)
    value=re.sub(r'<br\s*/?>|</(?:p|div|tr|li|h[1-6])>','\n',value,flags=re.I)
    return html.unescape(re.sub(r'<[^>]+>','',value)).strip()


def parse(message,mailbox,internal_domain):
    payload=message.get('payload') or {};headers={str(h.get('name','')).lower():str(h.get('value','')) for h in payload.get('headers',[])}
    sender=addresses(headers.get('from'));name,from_addr=sender[0] if sender else ('','')
    to=[e for _,e in addresses(headers.get('to'))];cc=[e for _,e in addresses(headers.get('cc'))]
    acc=dict(text='',html=None,attachments=[]);visited=0
    def walk(part,depth=0):
        nonlocal visited
        visited+=1
        if depth>30 or visited>1000:raise ValueError('MIME structure exceeds limit')
        body=part.get('body') or {};mime=str(part.get('mimeType','')).lower();filename=part.get('filename');attachment=body.get('attachmentId')
        if filename and attachment:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,512}',str(attachment)):raise ValueError('Invalid attachment id')
            acc['attachments'].append(dict(filename=str(filename)[:1000],attachmentId=attachment,content_type=mime or 'application/octet-stream',size_bytes=max(0,int(body.get('size') or 0))))
            return
        if mime in ('text/plain','text/html') and body.get('data'):
            data=str(body['data'])
            if len(data)>12*1024*1024:raise ValueError('Message body exceeds limit')
            decoded=base64.urlsafe_b64decode(data+'='*(-len(data)%4)).decode('utf-8',errors='replace')
            key='text' if mime=='text/plain' else 'html'
            if not acc[key]:acc[key]=decoded
        for child in part.get('parts') or []:walk(child,depth+1)
    walk(payload)
    participants=[email for email in [from_addr,*to,*cc] if email]
    domain=internal_domain.lower().strip();mailbox=mailbox.lower()
    counterparty=next((e for e in participants if e!=mailbox and (not domain or not e.endswith('@'+domain))),None)
    other=next((e for e in participants if e!=mailbox),None)
    try:sent=datetime.fromtimestamp(int(message['internalDate'])/1000,timezone.utc)
    except (KeyError,ValueError,TypeError,OverflowError,OSError):sent=datetime.now(timezone.utc)
    return dict(provider_id=message['id'],thread=message.get('threadId'),rfc=headers.get('message-id'),parent=headers.get('in-reply-to'),
        direction='outbound' if from_addr==mailbox else 'inbound',from_addr=from_addr,from_name=name or None,to=to,cc=cc,
        subject=headers.get('subject') or '(no subject)',body=acc['text'] or plain_html(acc['html'] or ''),html=acc['html'],attachments=acc['attachments'][:25],
        sent=sent,labels=message.get('labelIds') or [],counterparty=counterparty,other=other,bulk='list-unsubscribe' in headers)


def skip(parsed,counterparty,known,mode='known_contacts',bulk=False):
    labels=set(parsed['labels'])
    if labels.intersection({'SPAM','TRASH','DRAFT'}):return True
    if not counterparty:return True
    if not bulk:
        if labels.intersection({'CATEGORY_PROMOTIONS','CATEGORY_SOCIAL','CATEGORY_UPDATES','CATEGORY_FORUMS'}) or parsed['bulk']:return True
        if re.match(r'^(?:no-?reply|do-?not-?reply|notifications?[-.@]|notify@|bounce|mailer-daemon@|postmaster@|support@(?:slack|google|facebookmail|vimeo)\.)',counterparty,re.I):return True
    return mode!='all' and not known
