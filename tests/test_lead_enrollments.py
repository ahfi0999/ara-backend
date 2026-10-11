from datetime import date
from decimal import Decimal
import pytest
from app.lead_management.enrollments import payment_health,fee_due,percentage


@pytest.mark.parametrize('quoted,paid,due,expected',[
    ('100','100',date(2026,10,1),'paid_in_full'),('100','10',None,'on_track'),
    ('100','10',date(2026,10,9),'critical'),('100','20',date(2026,10,9),'overdue'),
    ('100','0',date(2026,10,10),'due_soon'),('100','0',date(2026,10,17),'due_soon'),
    ('100','0',date(2026,10,18),'on_track'),
])
def test_payment_health_boundaries(quoted,paid,due,expected):
    assert payment_health(quoted,paid,due,date(2026,10,10))==expected


def test_money_difference_and_percentage_are_exact():
    assert fee_due('1000.33','200.11')=='800.22'
    assert fee_due('100','200')=='0'
    assert fee_due(None,'200') is None
    assert percentage(Decimal('1'),Decimal('8'))==13
