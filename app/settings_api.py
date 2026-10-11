from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.dialects.postgresql import insert
from .auth import require_permission
from .models import AppSettings, record
from .orm import unit_of_work

router = APIRouter(prefix='/api/lms/settings', tags=['Settings'],
    dependencies=[Depends(require_permission('admin:dashboards'))])


class SettingsBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    # Existing client sends the complete record, including these read-only fields.
    id: int = Field(default=1, ge=1, le=1)
    updatedAt: datetime | None = None
    platformName: str = Field(default='LMS Platform', min_length=1, max_length=200)
    supportEmail: str = Field(default='', max_length=254)
    timezone: str = 'UTC'
    maintenanceMode: bool = False
    maintenanceMessage: str = Field(default='We are currently undergoing scheduled maintenance. Please check back soon.', max_length=5000)
    selfEnrollment: bool = True
    defaultTrainingBatchCapacity: int = Field(default=30, ge=1, le=100000)
    waitlistEnabled: bool = False
    notifyOnEnrollment: bool = True
    notifyOnCompletion: bool = True
    notifyOnTrainingCertificate: bool = True
    adminAlertEmail: str = Field(default='', max_length=254)
    trainingCertificateIssuer: str = Field(default='', max_length=200)
    autoIssueTrainingCertificate: bool = False
    allowedDomains: list[str] = Field(default_factory=list, max_length=100)
    sessionTimeoutMinutes: int = Field(default=1440, ge=1, le=525600)

    @field_validator('timezone')
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('Unknown timezone')
        return value

    @field_validator('supportEmail', 'adminAlertEmail')
    @classmethod
    def valid_email(cls, value):
        if value and ('@' not in value or any(c.isspace() for c in value)):
            raise ValueError('Invalid email address')
        return value

    @field_validator('allowedDomains')
    @classmethod
    def valid_domains(cls, value):
        import re
        if any(not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?', x) for x in value):
            raise ValueError('Invalid domain')
        return list(dict.fromkeys(x.lower() for x in value))


@router.get('')
def get_settings():
    with unit_of_work() as db:
        value = db.get(AppSettings, 1)
        # A read of an unconfigured installation doesn't need to write a row.
        return record(value) if value else SettingsBody().model_dump()


@router.put('')
def update_settings(body: SettingsBody):
    changes = body.model_dump(exclude_unset=True, exclude={'id', 'updatedAt'})
    defaults = SettingsBody().model_dump(exclude={'id', 'updatedAt'})
    with unit_of_work() as db:
        from sqlalchemy import func
        statement = insert(AppSettings).values(id=1, **{**defaults, **changes})
        value = db.scalars(statement.on_conflict_do_update(index_elements=[AppSettings.id],
            set_={**changes, 'updatedAt': func.now()}).returning(AppSettings)).one()
        return record(value)
