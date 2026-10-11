from unittest.mock import patch
import httpx
import pytest
from pydantic import ValidationError
from app.lead_management.cases import CaseCreate,CasePatch,CloseBody,enrich,state
from app.lead_management.notifications import rule_matches,render_template,post_to_slack


@pytest.mark.parametrize('model,body',[
    (CaseCreate,{'name':'X','email':'bad','phone':'123','subject':'Help'}),
    (CaseCreate,{'name':'X','email':'x@example.test','phone':'123','subject':'Help','requesterKind':'learner'}),
    (CasePatch,{'subject':' '}),(CasePatch,{'status':None}),(CasePatch,{'priority':1.5}),
    (CasePatch,{'dueAt':'2026-10-12T10:00:00'}),(CasePatch,{'preventable':'false'}),
    (CasePatch,{'tenant_id':'forged'}),(CloseBody,{'resolution':' '}),
])
def test_invalid_case_payload(model,body):
    with pytest.raises(ValidationError):model.model_validate(body)


def test_case_aliases_and_state():
    assert CaseCreate(name=' X ',email='x@example.test',phone='123',subject='Help').requesterName=='X'
    assert state('resolved')=='closed_won' and state('pending')=='in_progress'


def test_notification_filters_fail_closed_and_render_existing_link():
    assert rule_matches({'source':['web','manual'],'priority_lte':2},{'source':'web','priority':1})
    assert not rule_matches({'priority_lte':2},{})
    assert not rule_matches({'priority_lte':2},{'priority':'bad'})
    result=render_template('{{number}} {{missing}}','case.opened',{'number':'CSE-10'})
    assert result['text']=='CSE-10 —'
    assert result['blocks'][1]['elements'][0]['url'].endswith('/cases/CSE-10')


def test_slack_delivery_rejects_arbitrary_hosts_and_hides_secret_errors():
    with patch('app.lead_management.notifications.httpx.Client') as client:
        assert not post_to_slack('https://example.test/services/private',{})['ok']
        client.assert_not_called()
        client.return_value.__enter__.return_value.post.side_effect=httpx.ConnectError('secret webhook value')
        result=post_to_slack('https://hooks.slack.com/services/fixture',{})
        assert result['httpStatus']==0 and 'secret' not in result['response']
