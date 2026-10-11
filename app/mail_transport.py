"""Mail provider adapters. Tests mock these; migration checks never send mail."""
from contextlib import contextmanager
from email.message import EmailMessage
import html
import smtplib
import ssl
import httpx
from fastapi import HTTPException
from .config import get_settings


def html_body(body):
    return '<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.6">' + html.escape(body).replace('\n', '<br/>') + '</div>'


@contextmanager
def smtp_connection(account):
    client = None
    try:
        context = ssl.create_default_context()
        if account.smtpPort == 465:
            client = smtplib.SMTP_SSL(account.smtpHost, account.smtpPort, timeout=20, context=context)
        else:
            client = smtplib.SMTP(account.smtpHost, account.smtpPort, timeout=20)
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        client.login(account.email, ''.join(account.appPassword.split()))
        yield client
    except (OSError, smtplib.SMTPException):
        raise HTTPException(503, 'Mail server unavailable or credentials rejected') from None
    finally:
        if client:
            try:
                client.quit()
            except (OSError, smtplib.SMTPException):
                client.close()


def send_message(account, to, subject, body, in_reply_to=None):
    if account:
        message = EmailMessage()
        message['From'] = account.email
        message['To'] = to
        message['Subject'] = subject
        if in_reply_to:
            message['In-Reply-To'] = in_reply_to
            message['References'] = in_reply_to
        message.set_content(body)
        message.add_alternative(html_body(body), subtype='html')
        with smtp_connection(account) as client:
            refused = client.send_message(message)
            if refused:
                raise HTTPException(503, 'Recipient was rejected by the mail server')
        return
    send_system_html(to, subject, html_body(body))


def send_system_html(to, subject, html):
    settings = get_settings()
    if not settings.resend_api_key or not settings.email_from:
        raise HTTPException(503, 'System email is not configured')
    try:
        response = httpx.post('https://api.resend.com/emails',
            headers={'Authorization': 'Bearer ' + settings.resend_api_key},
            json={'from': settings.email_from, 'to': [to], 'subject': subject, 'html': html}, timeout=20)
        response.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, 'Email provider did not confirm delivery') from None
