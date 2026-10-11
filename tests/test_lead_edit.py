import pytest
from pydantic import ValidationError
from app.lead_management.lead_edit import LeadPatch, compose_phone
from app.lead_management.triggers import condition_matches


@pytest.mark.parametrize('cc,phone,expected',[
    ('+91','9876543210','+919876543210'),('+91','919876543210','+919876543210'),
    ('+91','9199887766','+919199887766'),(None,'+15551234567','+15551234567'),
    (None,'9876543210','+919876543210'),(None,'123',None),('+91',None,None),
])
def test_canonical_phone_without_duplicate_country_prefix(cc,phone,expected):
    assert compose_phone(cc,phone)==expected


@pytest.mark.parametrize('body',[
    {'score':101},{'score':1.5},{'name':None},{'value':'₹1L'},
    {'feePaid':'NaN'},{'leadStatus':'invalid'},{'rating':None},
    {'advisorId':'not-a-uuid'},{'phoneCountryCode':'invalid'},
    {'nextFollowupAt':'not-a-date'},{'tenant_id':'forged'},
])
def test_invalid_patch_is_rejected_before_any_write(body):
    with pytest.raises(ValidationError):LeadPatch.model_validate(body)


def test_normalizes_existing_wire_values():
    parsed=LeadPatch.model_validate({'deliveryMode':'offline','leadStatus':'Demo Attended','programId':'','value':149000})
    assert parsed.deliveryMode=='classroom' and parsed.leadStatus=='demo_attended'
    assert parsed.programId is None and parsed.value=='149000'


def test_trigger_conditions_match_existing_string_semantics():
    assert condition_matches({}, {'type':'lead.created'})
    assert condition_matches({'to':'hot'}, {'to':'hot'})
    assert not condition_matches({'to':'hot'}, {'to':'cold'})
    assert condition_matches({'missing':None}, {})
    assert condition_matches({'flag':True}, {'flag':'true'})
