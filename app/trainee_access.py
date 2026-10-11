"""Explicit access policy. Payment holds are manual; expiry is checked per request."""
from calendar import monthrange
from datetime import date, datetime, timezone
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator


def six_months(start: datetime) -> datetime:
    month = start.month + 6
    year = start.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, monthrange(year, month)[1]))


class TraineeProfile(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    firstName: str = Field(min_length=1, max_length=100)
    lastName: str = Field(min_length=1, max_length=100)
    dateOfBirth: date
    gender: str = Field(min_length=1, max_length=50)
    nationality: str = Field(min_length=1, max_length=100)
    country: Literal['India', 'US']

    @field_validator('dateOfBirth')
    @classmethod
    def past_birth(cls, value):
        if value >= datetime.now(timezone.utc).date() or value.year < 1900:
            raise ValueError('Date of birth must be in the past, from 1900 onwards')
        return value


def access_restricted(db, user_id):
    return bool(db.execute('''SELECT 1 FROM "TraineeAccessState" WHERE "userId"=%s
        AND ("manualHold" OR "identityBlocked")''', (user_id,)).fetchone())
