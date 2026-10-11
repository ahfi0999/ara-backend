"""Lead list and pipeline reads using the same tenant boundary as CRM writes."""
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from fastapi import APIRouter
from sqlalchemy import text

from .database import tenant_session
from .identity import LeadAdmin

router = APIRouter(prefix='/api/lead-management', tags=['Lead Management leads'])
QUERIES = json.loads(Path(__file__).with_name('lead_read_queries.json').read_text(encoding='utf-8'))
RATINGS = [('new lead', 'New lead'), ('attempted', 'Attempted'), ('cold', 'Cold'),
           ('lukewarm', 'Lukewarm'), ('warm', 'Warm'), ('hot', 'Hot'),
           ('superhot', 'Super hot'), ('enrolled', 'Enrolled')]


def format_inr(value):
    amount = Decimal(str(value or 0))
    if not amount.is_finite() or not amount:
        return '—'
    if amount >= 10000000:
        number = str((amount / 10000000).quantize(Decimal('.1'), rounding=ROUND_HALF_UP))
        return '₹' + number.removesuffix('.0') + 'Cr'
    for divisor, suffix in [(100000, 'L'), (1000, 'k'), (1, '')]:
        if amount >= divisor or divisor == 1:
            return '₹' + str((amount / divisor).quantize(Decimal('1'), rounding=ROUND_HALF_UP)) + suffix


def query(session, name, tenant):
    return [dict(row) for row in session.execute(text(QUERIES[name]), {'tenant': tenant}).mappings()]


@router.get('/leads')
def leads(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'leads': query(session, 'leads', user.tenant_id)}


def pipeline_columns(rows, totals):
    totals_by_rating = {row['rating']: row for row in totals}
    columns = []
    for key, label in RATINGS:
        total = totals_by_rating.get(key, {})
        count = total.get('count', 0)
        # A rating count cannot establish that an agent sent a message or ran a job.
        note = f'**{count}** leads in {label.lower()}.' if count else None
        columns.append({'key': key, 'label': label, 'count': count,
                        'sum': format_inr(total.get('sum')), 'aiNote': note,
                        'leads': [row for row in rows if row['rating'] == key]})
    return columns


@router.get('/pipeline')
def pipeline(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows = query(session, 'pipeline', user.tenant_id)
        totals = query(session, 'totals', user.tenant_id)
    return {'columns': pipeline_columns(rows, totals)}
