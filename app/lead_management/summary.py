"""Existing CRM dashboard aggregates, always inside a tenant-scoped transaction."""
import json
from pathlib import Path
from fastapi import APIRouter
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
