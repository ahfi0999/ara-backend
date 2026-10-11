from decimal import Decimal
import pytest
from app.lead_management.lead_reads import format_inr, pipeline_columns


@pytest.mark.parametrize('amount,expected', [(None, '—'), (0, '—'), (1500, '₹2k'),
    (250000, '₹3L'), (10500000, '₹1.1Cr'), (10000000, '₹1Cr'), (Decimal('99.5'), '₹100')])
def test_currency_matches_existing_positive_rounding(amount, expected):
    assert format_inr(amount) == expected


def test_pipeline_groups_without_claiming_external_actions():
    rows = [{'id': 'one', 'rating': 'new lead'}, {'id': 'two', 'rating': 'hot'}]
    columns = pipeline_columns(rows, [{'rating': 'new lead', 'count': 1, 'sum': 1500},
                                      {'rating': 'hot', 'count': 1, 'sum': 0}])
    assert len(columns) == 8
    assert columns[0]['leads'] == [rows[0]]
    assert columns[0]['sum'] == '₹2k'
    assert columns[0]['aiNote'] == '**1** leads in new lead.'
    assert columns[1]['count'] == 0 and columns[1]['aiNote'] is None
    assert columns[5]['leads'] == [rows[1]]
