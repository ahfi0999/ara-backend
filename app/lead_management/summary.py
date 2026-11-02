"""Existing CRM dashboard aggregates, always inside a tenant-scoped transaction."""
import json
from pathlib import Path
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin

router=APIRouter(prefix='/api/lead-management',tags=['Lead Management summary'])
QUERIES=json.loads(Path(__file__).with_name('summary_queries.json').read_text(encoding='utf-8'))


@router.get('/summary')
def summary(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        data={key:[dict(row) for row in session.execute(text(sql)).mappings()] for key,sql in QUERIES.items()}
    return {'overall':data['overall'][0],'byStage':data['byStage'],'cases':data['cases'][0]}


@router.get('/dashboard-alerts')
def dashboard_alerts(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows = session.execute(text('''SELECT t.id,t.title,t.due_at AS "dueAt",
            wi.number AS "leadNumber",count(*) OVER() AS total
            FROM lead_task t JOIN work_item wi ON wi.id=t.work_item_id AND wi.tenant_id=t.tenant_id
            WHERE t.tenant_id=:tenant AND t.kind='follow_up' AND t.status='open' AND t.due_at<now()
            AND EXISTS (SELECT 1 FROM party_role pr WHERE pr.tenant_id=t.tenant_id
                AND pr.party_id=wi.party_id AND pr.role='lead' AND pr.valid_to IS NULL)
            ORDER BY t.due_at,t.id LIMIT 5'''), {'tenant': user.tenant_id}).mappings().all()
    return {'count': rows[0]['total'] if rows else 0, 'items': [
        {'title': r['title'], 'dueAt': r['dueAt'], 'leadNumber': r['leadNumber']} for r in rows]}


@router.get('/lms-attendance')
def lms_attendance(user: LeadAdmin, email: str = Query(min_length=3, max_length=254)):
    with tenant_session(user.tenant_id) as session:
        params = {'tenant': user.tenant_id, 'email': email.strip().lower()}
        parties = session.execute(text('''SELECT p.id FROM party p
            WHERE p.tenant_id=:tenant AND lower(p.email)=:email AND EXISTS (
              SELECT 1 FROM party_role pr WHERE pr.tenant_id=p.tenant_id AND pr.party_id=p.id
              AND pr.role='learner' AND pr.valid_to IS NULL) LIMIT 2'''), params).mappings().all()
        if len(parties) > 1:
            raise HTTPException(409, 'Multiple CRM learners match this email. Resolve the identity match before viewing attendance.')
        if not parties:
            return {'matched': False, 'counts': {}, 'percentage': None}
        params['party'] = parties[0]['id']
        counts = dict(session.execute(text('''SELECT
            count(*) FILTER (WHERE a.status='present') AS present,
            count(*) FILTER (WHERE a.status='late') AS late,
            count(*) FILTER (WHERE a.status='absent') AS absent,
            count(*) FILTER (WHERE a.status='excused') AS excused
            FROM attendance a JOIN batch_session s ON s.id=a.batch_session_id AND s.tenant_id=a.tenant_id
            WHERE a.tenant_id=:tenant AND a.party_id=:party AND s.status='delivered'
            AND s.session_date<=CURRENT_DATE'''), params).mappings().one())
    denominator = counts['present'] + counts['late'] + counts['absent']
    return {'matched': True, 'counts': counts,
        'percentage': round((counts['present'] + counts['late']) / denominator * 100) if denominator else None}
