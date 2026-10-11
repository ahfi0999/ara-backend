from decimal import Decimal
import pytest
from app.lead_management.agent_forecast import money
from app.lead_management.agent_edify import Answer,grounded


@pytest.mark.parametrize('value,expected', [('149000',149000),('₹1.49L',149000),('1Cr',10000000),('₹ 25,000',25000),('2.5k',2500),(None,0),('NaN',0),('unknown',0)])
def test_forecast_parses_actual_database_and_display_prices(value,expected):
    assert money(value)==Decimal(expected)


def test_assistant_drops_unseen_references_and_keeps_actions_as_data():
    data=dict(topLeads=[dict(number='LEAD-1')],recentLearners=[],casesSummary=dict(recent=[]),programs=[],users=[],recentAgentRuns=[])
    output=Answer(answer='Check LEAD-1',citations=[dict(kind='lead',ref='LEAD-1',label='Lead'),dict(kind='user',ref='unknown',label='Unknown')],
        suggestedAction=dict(action='rescore_lead',leadNumber='LEAD-1',label='Rescore',rationale='Refresh score'))
    result=grounded(output,data)
    assert len(result['citations'])==1 and result['suggestedAction']['leadNumber']=='LEAD-1'
