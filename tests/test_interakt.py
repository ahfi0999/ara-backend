from unittest.mock import patch
from decimal import Decimal
from datetime import date
import httpx
import pytest
from pydantic import ValidationError
from app.lead_management.interakt import build_payload,sync_lead,ConfigBody,SyncBody
from app.lead_management.lead_create import LeadCreate


def test_sync_payload_omits_empty_traits_and_retains_zero_and_stable_id():
    lead={'number':'LEAD-1','phone':'9876543210','phoneCountryCode':'+91','feePaid':Decimal('0'),'feeDue':Decimal('10.25'),'email':None,'score':0,'rating':'Hot','source':'Web','dueDate':date(2026,10,15)}
    result=build_payload(lead)
    assert result['userId']=='LEAD-1' and result['phoneNumber']=='9876543210'
    assert result['traits']['fee_paid']==0 and result['traits']['fee_due']==10.25
    assert result['traits']['lead_score']==0 and 'email' not in result['traits']
    assert result['traits']['due_date']=='2026-10-15' and result['tags']==['lead','hot','web']


def test_provider_request_uses_existing_basic_key_and_never_logs_exception_key():
    with patch('app.lead_management.interakt.httpx.Client') as client:
        assert sync_lead('fixture-key',{'number':'LEAD-1','phone':None})['status']=='skipped'
        client.assert_not_called()
        connection=client.return_value.__enter__.return_value
        connection.post.return_value.is_success=True
        assert sync_lead('fixture-key',{'number':'LEAD-1','phone':'123'})['status']=='synced'
        assert connection.post.call_args.kwargs['headers']['Authorization']=='Basic fixture-key'
        connection.post.side_effect=httpx.ConnectError('fixture-key secret')
        outcome=sync_lead('fixture-key',{'number':'LEAD-1','phone':'123'})
        assert outcome['status']=='failed' and 'fixture-key' not in outcome['error']


@pytest.mark.parametrize('model,body',[
    (ConfigBody,{'enabled':'false'}),(SyncBody,{'ids':[]}),(SyncBody,{'ids':['x']*201}),
    (LeadCreate,{'name':' '}),(LeadCreate,{'name':'Test','value':'bad'}),
    (LeadCreate,{'name':'Test','score':101}),(LeadCreate,{'name':'Test','leadStatus':'unknown'}),
    (LeadCreate,{'name':'Test','tenant_id':'forged'}),
])
def test_invalid_payloads(model,body):
    with pytest.raises(ValidationError):model.model_validate(body)
