"""Learner board, aggregates and record reads with original response contracts."""
import json
from pathlib import Path
from uuid import UUID
from fastapi import APIRouter, HTTPException
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin

router=APIRouter(prefix='/api/lead-management/learners',tags=['Lead Management learners'])
QUERIES=json.loads(Path(__file__).with_name('learner_queries.json').read_text(encoding='utf-8'))


def query(session,key,user,party=None):
    return [dict(row) for row in session.execute(text(QUERIES[key]),{'tenant':user.tenant_id,'party':party}).mappings()]


@router.get('')
def learners(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=query(session,'list',user)
        for row in rows:
            row['attributes']=row['attributes'] or {}
            row['courseModules']=row['courseModules'] or []
            row['status']='In batch' if row['activeBatches']>0 else 'Assigned' if row['activeCourses']>0 else 'Enrolled'
            row['primaryEnrolment']={'id':row['enrolmentId'],'programId':row['programId'],'programName':row['programName'],
                                     'status':row['enrolmentStatus']} if row['enrolmentId'] else None
        return {'learners':rows}


@router.get('/summary')
def learner_summary(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'summary':query(session,'summary',user)[0]}


@router.get('/{party_id}')
def learner_record(party_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        party=query(session,'partyR',user,party_id)
        if not party:
            raise HTTPException(404,'Learner not found')
        origin=query(session,'originLead',user,party_id)
        return {'party':party[0],'enrolments':query(session,'enrolments',user,party_id),
                'courseAssignments':query(session,'courseAssignments',user,party_id),
                'assignments':query(session,'batchAssignments',user,party_id),
                'timeline':query(session,'timeline',user,party_id),'originLead':origin[0] if origin else None}
