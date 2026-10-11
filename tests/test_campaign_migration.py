from decimal import Decimal
import pytest
from pydantic import ValidationError
from app.lead_management.campaign_audience import Audience,where
from app.lead_management.campaigns import CreateBody,TriggerPatch


@pytest.mark.parametrize('rule',[
    {'fieldKey':'name);DROP TABLE party;--','operator':'is','value':'x'},
    {'fieldKey':'score','operator':'contains','value':'5'},
    {'fieldKey':'score','operator':'gt','value':'NaN'},
    {'fieldKey':'createdAt','operator':'gt','value':'invalid'},
    {'fieldKey':'name','operator':'between','value':['x']},
    {'fieldKey':'name','operator':'is_any_of','value':[]},
])
def test_bad_audience_filters_fail_closed(rule):
    with pytest.raises(ValidationError):Audience(rules=[rule])


def test_filter_values_are_bound_and_money_is_exact():
    value="x' OR TRUE --"
    predicate,params=where(Audience(combinator='or',rules=[{'fieldKey':'name','operator':'contains','value':value},{'fieldKey':'value','operator':'gte','value':'1234567890.12'}]))
    assert value not in predicate and ' OR ' in predicate
    assert '%'+value+'%' in params.values()
    assert Decimal('1234567890.12') in params.values()
    assert where(Audience())[0]=='TRUE'


@pytest.mark.parametrize('body',[{}, {'enabled':None},{'cooldownHours':-1},{'enabled':'false'}])
def test_invalid_trigger_patch(body):
    with pytest.raises(ValidationError):TriggerPatch(**body)


def test_campaign_schedule_requires_timezone():
    with pytest.raises(ValidationError):CreateBody(name='Fixture',contentSid='HX'+'1'*32,audience={},scheduledAt='2026-10-12T10:00:00')
