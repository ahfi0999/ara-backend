import logging
import re
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update
from .auth import Principal, require_permission
from .models import EmailAccount, EmailLog
from .orm import unit_of_work
from .mail_transport import send_message, smtp_connection

router = APIRouter(prefix='/api/lms', tags=['Mail'], dependencies=[Depends(require_permission('admin:dashboards'))])
logger = logging.getLogger(__name__)


class SendBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    to: str = Field(max_length=254)
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(min_length=1, max_length=1000000)
    template: str | None = Field(default=None, max_length=200)
    accountId: int | None = Field(default=None, gt=0)
    inReplyTo: str | None = Field(default=None, max_length=998)

    @field_validator('to')
    @classmethod
    def valid_address(cls, value):
        if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', value):
            raise ValueError('Invalid recipient')
        return value

    @field_validator('subject','inReplyTo')
    @classmethod
    def single_line(cls, value):
        if value and ('\r' in value or '\n' in value):
            raise ValueError('Header must be one line')
        return value


def deliver(body, principal, system_only=False):
    with unit_of_work() as db:
        account = None if system_only else db.scalar(select(EmailAccount).where(
            EmailAccount.id == body.accountId if body.accountId else EmailAccount.isDefault.is_(True)))
        if body.accountId and account is None and not system_only:
            raise HTTPException(404, 'Email account not found')
        # Reserve the audit record before external delivery. Never retry a send on a log error.
        log = EmailLog(to=body.to, subject=body.subject, body=body.body, template=body.template,
            sentBy=principal.subject, status='FAILED', error='Delivery not yet confirmed')
        db.add(log)
        db.flush()
        log_id = log.id
    try:
        send_message(account, body.to, body.subject, body.body, body.inReplyTo)
    except HTTPException as exc:
        with unit_of_work() as db:
            db.execute(update(EmailLog).where(EmailLog.id == log_id).values(error=exc.detail))
        raise
    try:
        with unit_of_work() as db:
            db.execute(update(EmailLog).where(EmailLog.id == log_id).values(status='SENT', error=None))
    except Exception:
        logger.error('Mail delivered but delivery log update failed; do not automatically resend')
    return {'result': 'success'}


@router.post('/emails/send')
def send(body: SendBody, principal: Annotated[Principal, Depends(require_permission('admin:dashboards'))]):
    return deliver(body, principal)


@router.post('/email-logs/{log_id}/resend')
def resend(log_id: int, principal: Annotated[Principal, Depends(require_permission('admin:dashboards'))]):
    with unit_of_work() as db:
        log = db.get(EmailLog, log_id)
        if log is None:
            raise HTTPException(404, 'Log not found')
        body = SendBody(to=log.to, subject=log.subject, body=log.body, template=log.template)
    return deliver(body, principal, system_only=True)


@router.get('/emails/test-smtp')
def test_smtp():
    with unit_of_work() as db:
        account = db.scalar(select(EmailAccount).where(EmailAccount.isDefault.is_(True)))
        if account is None:
            raise HTTPException(404, 'No email account configured')
    with smtp_connection(account):
        pass
    return {'ok': True, 'email': account.email, 'host': account.smtpHost, 'port': account.smtpPort}
