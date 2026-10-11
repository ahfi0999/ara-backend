import pytest
from pydantic import ValidationError
from fastapi import HTTPException
from app.lead_management.learner_fees import FeePatch
from app.lead_management.learner_assignments import CoursesBody,AssignmentStatus
from app.lead_management.events import EventCreate,ResponseBody


@pytest.mark.parametrize('model,body',[
    (FeePatch,{}),(FeePatch,{'feePaid':'-1'}),(FeePatch,{'feeQuoted':'NaN'}),
    (FeePatch,{'paymentProofs':None}),(FeePatch,{'dueDate':'2026-02-30'}),
    (CoursesBody,{}),(CoursesBody,{'courseIds':[]}),(AssignmentStatus,{'status':'bad'}),
    (EventCreate,{'title':'Fixture','startAt':'2026-10-12T11:00:00Z','endAt':'2026-10-12T10:00:00Z'}),
    (ResponseBody,{'rsvp':'pending'}),
])
def test_invalid_inputs_rejected_before_database_write(model,body):
    with pytest.raises(ValidationError):model.model_validate(body)


def test_receipt_limit_and_notes_compatibility():
    with pytest.raises(HTTPException) as error:
        FeePatch(paymentProofs=['a'*6500001])
    assert error.value.status_code==413
    fee=FeePatch(feePaid='',feeNotes='a'*2100,paymentProofs=['  ',' https://example.test/receipt '])
    assert fee.feePaid is None and len(fee.feeNotes)==2000
    assert fee.paymentProofs==['https://example.test/receipt']
