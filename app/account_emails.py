"""Emails about a person's own account: set up, reset, password changed, verify email.

One layout for all of them (white card, brand-blue button). Sent through mail_transport, which
saves them as files when EMAIL_CAPTURE_DIR is set (local testing) instead of sending.
"""
import html
import re
from datetime import timedelta, timezone

from .config import get_settings

BRAND = 'ARA Solutions'
BLUE, RED, INK, MUTED, LINE = '#011A6E', '#E8213A', '#101C30', '#5B6577', '#E6EAF0'
IST = timezone(timedelta(hours=5, minutes=30))


def _support_email():
    return get_settings().support_email.strip()


def layout(title, preview, paragraphs, button, notes):
    base = get_settings().app_base_url.rstrip('/')
    support = html.escape(_support_email())
    help_line = f'Need help? Write to <a href="mailto:{support}" style="color:{MUTED}">{support}</a><br>' if support else ''
    body = ''.join(f'<p style="margin:0 0 16px;font-size:15px;line-height:24px;color:{INK}">{p}</p>' for p in paragraphs)
    small = ''.join(f'<p style="margin:0 0 10px;font-size:13px;line-height:20px;color:{MUTED}">{p}</p>' for p in notes)
    label, href = button
    logo = (f'<img src="{html.escape(base, quote=True)}/email/ara-logo.png" width="180" height="79" alt="{BRAND}" '
            'style="display:block;border:0;width:180px;height:auto">') if base else \
        f'<span style="font-size:18px;font-weight:700;color:{BLUE}">{BRAND}</span>'
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>{html.escape(title)}</title></head>
<body style="margin:0;padding:0;background:#F3F5F9">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{html.escape(preview)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F3F5F9">
<tr><td align="center" style="padding:32px 16px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px">
    <tr><td style="background:#FFFFFF;border:1px solid {LINE};border-radius:14px;overflow:hidden">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
        <tr><td style="height:4px;background:{BLUE};border-bottom:2px solid {RED};font-size:0;line-height:0">&nbsp;</td></tr>
        <tr><td style="padding:28px 36px 8px;font-family:Arial,Helvetica,sans-serif">{logo}</td></tr>
        <tr><td style="padding:20px 36px 8px;font-family:Arial,Helvetica,sans-serif">
          <h1 style="margin:0 0 18px;font-size:22px;line-height:30px;font-weight:700;color:{INK}">{html.escape(title)}</h1>
          {body}
        </td></tr>
        <tr><td style="padding:6px 36px 26px;font-family:Arial,Helvetica,sans-serif">
          <table role="presentation" cellpadding="0" cellspacing="0"><tr><td style="border-radius:8px;background:{BLUE}">
            <a href="{html.escape(href, quote=True)}" style="display:inline-block;padding:13px 26px;font-size:15px;font-weight:700;color:#FFFFFF;text-decoration:none;border-radius:8px">{html.escape(label)}</a>
          </td></tr></table>
        </td></tr>
        <tr><td style="padding:0 36px 28px;font-family:Arial,Helvetica,sans-serif">
          <div style="border-top:1px solid {LINE};padding-top:18px">{small}</div>
        </td></tr>
      </table>
    </td></tr>
    <tr><td style="padding:20px 8px 0;font-family:Arial,Helvetica,sans-serif;font-size:12px;line-height:19px;color:{MUTED};text-align:center">
      {help_line}You are getting this email because you have an account on the {BRAND} learning portal.
    </td></tr>
  </table>
</td></tr></table>
</body></html>'''


def plain_text(page):
    text = re.sub(r'(?s)<div style="display:none.*?</div>', '', page)
    text = re.sub(r'(?s)<head>.*?</head>', '', text)
    text = re.sub(r'<a href="(https?://[^"]+)"[^>]*>(.*?)</a>', r'\2: \1', text)
    text = re.sub(r'<br\s*/?>|</p>|</h1>|</tr>', '\n', text)
    text = html.unescape(re.sub(r'<[^>]+>', '', text))
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip())


def render(kind, row, link=''):
    """(subject, html) for one of: account_setup, password_reset, password_changed, verify_email."""
    who = f"<strong>{html.escape(row['email'])}</strong>"
    hello = f"Hi {html.escape((row.get('name') or '').split(' ')[0])}," if row.get('name') and '@' not in row['name'] \
        else 'Hi there,'
    base = get_settings().app_base_url.rstrip('/')
    if kind == 'account_setup':
        return f'Set up your {BRAND} account', layout(
            'Your learning account is ready', 'Your learning account is ready. Set a password to sign in.',
            [hello, f'An administrator has created your account on the {BRAND} learning portal. '
                    'Set a password to sign in and start your courses.', f'You will sign in with {who}.'],
            ('Set your password', link),
            ['This link works for 7 days and only once. If it has expired, use "Forgot password" on the sign-in page.',
             'If you were not expecting this email, you can ignore it.'])
    if kind == 'password_reset':
        return f'Reset your {BRAND} password', layout(
            'Reset your password', 'Use this link to choose a new password. It expires in 1 hour.',
            [hello, f'We received a request to reset the password for {who}. Choose a new password with the button below.'],
            ('Choose a new password', link),
            ['This link works for 1 hour and only once.',
             'If you did not ask for this, ignore this email. Your password stays the same.'])
    if kind == 'verify_email':
        return 'Confirm your email address', layout(
            'Confirm your email address', 'Confirm this is your email address.',
            [hello, f'Confirm that {who} is your email address for the {BRAND} learning portal.'],
            ('Confirm my email', link),
            ['This link works for 3 days.', 'If you did not ask for this, you can ignore this email.'])
    if kind == 'password_changed':
        from .identity_local import now
        when = now().astimezone(IST)
        stamp = f"{when.day} {when:%b %Y} at {when:%I:%M %p}".replace(' 0', ' ') + ' IST'
        return f'Your {BRAND} password was changed', layout(
            'Your password was changed', 'If this was you, there is nothing to do.',
            [hello, f'The password for {who} was changed on {stamp}. You have been signed out on your other devices.',
             'If this was you, there is nothing else to do.'],
            ('Reset my password', f'{base}/forgot-password' if base else 'mailto:' + _support_email()),
            [f'<strong style="color:{INK}">Was this not you?</strong> Reset your password right away and tell your administrator.'])
    raise ValueError(kind)


def send_account_email(kind, row, link=''):
    from .mail_transport import send_system_html
    subject, page = render(kind, row, link)
    send_system_html(row['email'], subject, page, plain_text(page))
    return True
