import re
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update, text, func, or_
from sqlalchemy.exc import IntegrityError
from .auth import require_permission
from .models import EmailAccount, EmailLog, record
from .orm import unit_of_work

router = APIRouter(prefix='/api/lms', tags=['Email administration'],
    dependencies=[Depends(require_permission('admin:dashboards'))])


def account_record(account):
    return {key: getattr(account, key) for key in ('id','label','email','isDefault','imapHost','imapPort','smtpHost','smtpPort')}


class AccountBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    label: str = Field(min_length=1, max_length=200)
    email: str = Field(max_length=254)
    appPassword: str = Field(min_length=1, max_length=1000, repr=False)
    imapHost: str = Field(default='imap.gmail.com', min_length=1, max_length=253)
    imapPort: int = Field(default=993, ge=1, le=65535)
    smtpHost: str = Field(default='smtp.gmail.com', min_length=1, max_length=253)
    smtpPort: int = Field(default=587, ge=1, le=65535)
    isDefault: bool = False

    @field_validator('email')
    @classmethod
    def email_address(cls, value):
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
            raise ValueError('Invalid email')
        return value.lower()

    @field_validator('appPassword')
    @classmethod
    def password(cls, value):
        value = re.sub(r'\s+', '', value)
        if not value:
            raise ValueError('Password is required')
        return value


class AccountPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    label: str | None = Field(default=None, min_length=1, max_length=200)
    appPassword: str | None = Field(default=None, min_length=1, max_length=1000, repr=False)
    isDefault: bool | None = None

    @field_validator('appPassword')
    @classmethod
    def password(cls, value):
        return AccountBody.password(value) if value is not None else None


@router.get('/email-accounts')
def list_accounts():
    with unit_of_work() as db:
        return [account_record(a) for a in db.scalars(select(EmailAccount).order_by(EmailAccount.createdAt)).all()]


@router.post('/email-accounts', status_code=201)
def create_account(body: AccountBody):
    try:
        with unit_of_work() as db:
            # Serializes competing default changes across all workers.
            db.execute(text('SELECT pg_advisory_xact_lock(70819001)'))
            if body.isDefault:
                db.execute(update(EmailAccount).values(isDefault=False))
            value = EmailAccount(**body.model_dump())
            db.add(value)
            db.flush()
            return account_record(value)
    except IntegrityError:
        raise HTTPException(409, 'An email account with this address already exists') from None


@router.patch('/email-accounts/{account_id}')
def update_account(account_id: int, body: AccountPatch):
    with unit_of_work() as db:
        db.execute(text('SELECT pg_advisory_xact_lock(70819001)'))
        account = db.get(EmailAccount, account_id)
        if account is None:
            raise HTTPException(404, 'Email account not found')
        if body.isDefault:
            db.execute(update(EmailAccount).values(isDefault=False))
        for key, value in body.model_dump(exclude_none=True, exclude_unset=True).items():
            setattr(account, key, value)
        db.flush()
        return account_record(account)


@router.delete('/email-accounts/{account_id}')
def delete_account(account_id: int):
    with unit_of_work() as db:
        db.execute(text('SELECT pg_advisory_xact_lock(70819001)'))
        value = db.get(EmailAccount, account_id)
        if value is None:
            raise HTTPException(404, 'Email account not found')
        db.delete(value)
    return {'ok': True}


@router.get('/email-logs')
def logs(page: Annotated[int, Query(ge=1)] = 1, limit: Annotated[int, Query(ge=1, le=100)] = 20,
         status: Literal['SENT','FAILED','ALL'] = 'ALL', search: Annotated[str, Query(max_length=200)] = '',
         template: Annotated[str, Query(max_length=200)] = ''):
    filters = []
    if status != 'ALL':
        filters.append(EmailLog.status == status)
    if template:
        filters.append(EmailLog.template == template)
    if search:
        filters.append(or_(*(column.icontains(search, autoescape=True) for column in (EmailLog.to,EmailLog.subject,EmailLog.sentBy))))
    with unit_of_work() as db:
        values = db.scalars(select(EmailLog).where(*filters).order_by(EmailLog.createdAt.desc()).offset((page-1)*limit).limit(limit)).all()
        total = db.scalar(select(func.count()).select_from(EmailLog).where(*filters))
        sent = db.scalar(select(func.count()).select_from(EmailLog).where(EmailLog.status=='SENT'))
        failed = db.scalar(select(func.count()).select_from(EmailLog).where(EmailLog.status=='FAILED'))
        return {'result': 'success', 'logs': [record(v) for v in values], 'total': total,
            'sentCount': sent, 'failedCount': failed, 'page': page, 'limit': limit}
