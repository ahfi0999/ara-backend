from datetime import date
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.lead_management.batch_board import MaterializeBody,SessionPatch,AttendanceBody,scheduled_dates,percent


def test_materialization_clamps_to_cohort_and_preserves_weekdays():
    row={'days_of_week':['MON','wed'],'start_date':date(2026,10,5),'end_date':date(2026,10,14)}
    body=MaterializeBody.model_validate({'from':'2026-10-01','to':'2026-10-31'})
    assert scheduled_dates(row,body)==[date(2026,10,5),date(2026,10,7),date(2026,10,12),date(2026,10,14)]
    assert scheduled_dates(row,MaterializeBody.model_validate({'from':'2026-10-20'}))==[]
    assert percent(1,8)==13 and percent(0,0) is None


def test_schedule_requires_weekdays_and_anchor():
    with pytest.raises(HTTPException):scheduled_dates({'days_of_week':[]},MaterializeBody())
    with pytest.raises(HTTPException):scheduled_dates({'days_of_week':['mon'],'start_date':None},MaterializeBody())


@pytest.mark.parametrize('body',[
    {'status':None},{'status':'finished'},{'recordingPublishedAt':123},
    {'recordingPublishedAt':'2026-10-12T10:00:00'}, {'tenant_id':'forged'},
])
def test_invalid_session_edit(body):
    with pytest.raises(ValidationError):SessionPatch.model_validate(body)


def test_publication_accepts_explicit_iso_or_clear_or_now():
    assert SessionPatch(recordingPublishedAt=True).recordingPublishedAt is True
    assert SessionPatch(recordingPublishedAt=False).recordingPublishedAt is False
    assert SessionPatch(recordingPublishedAt='2026-10-12T10:00:00Z').recordingPublishedAt.tzinfo is not None
    mark={'partyId':'00000000-0000-0000-0000-000000000001','status':'present'}
    with pytest.raises(ValidationError):AttendanceBody(marks=[mark,mark])
