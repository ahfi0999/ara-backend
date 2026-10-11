"""Tenant-scoped duplicate detection and candidate review."""
from typing import Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party

router=APIRouter(prefix='/api/lead-management/parties',tags=['Lead Management duplicate records'])


def admin(user):
    if user.role!='admin':raise HTTPException(403,'Admin only')


def scan(session,tenant):
    rules=session.execute(text('SELECT id,kind,config FROM party_match_rule WHERE tenant_id=:tenant AND enabled=true ORDER BY id'),dict(tenant=tenant)).mappings().all()
    counts={};total=0
    prefix='''INSERT INTO party_duplicate_candidate(tenant_id,party_a_id,party_b_id,matched_by_rule_id,score,evidence,status) '''
    suffix=""" ON CONFLICT(tenant_id,party_a_id,party_b_id) WHERE status='pending' DO NOTHING RETURNING id"""
    active=''' AND pa.tenant_id=:tenant AND pb.tenant_id=:tenant AND NOT pa.is_merged AND NOT pb.is_merged AND NOT pa.is_system AND NOT pb.is_system'''
    for rule in rules:
        kind=rule['kind'];params=dict(tenant=tenant,rule=rule['id']);query=None
        if kind=='exact_external_id':
            query='''SELECT DISTINCT CAST(:tenant AS uuid),a.party_id,b.party_id,CAST(:rule AS uuid),100,
                jsonb_build_object('system',a.system,'external_id',a.external_id),'pending'
                FROM party_external_id a JOIN party_external_id b ON a.system=b.system AND a.external_id=b.external_id
                JOIN party pa ON pa.id=a.party_id JOIN party pb ON pb.id=b.party_id
                WHERE a.party_id<b.party_id AND a.tenant_id=:tenant AND b.tenant_id=:tenant'''+active
        elif kind in ('exact_email','e164_phone'):
            params['score']=90 if kind=='exact_email' else 85
            condition="a.kind='email'" if kind=='exact_email' else "a.kind IN ('phone','whatsapp')"
            query=f'''SELECT DISTINCT CAST(:tenant AS uuid),a.party_id,b.party_id,CAST(:rule AS uuid),:score,
                jsonb_build_object('kind',a.kind,'value',a.value),'pending'
                FROM contact_point a JOIN contact_point b ON a.value=b.value AND a.kind=b.kind
                JOIN party pa ON pa.id=a.party_id JOIN party pb ON pb.id=b.party_id
                WHERE a.party_id<b.party_id AND a.tenant_id=:tenant AND b.tenant_id=:tenant
                AND a.valid_to IS NULL AND b.valid_to IS NULL AND {condition}'''+active
        elif kind=='fuzzy_name_city':
            threshold=(rule['config'] or {}).get('pg_trgm_threshold',0.7)
            if not isinstance(threshold,(int,float)) or not 0<=threshold<=1:threshold=0.7
            params['threshold']=threshold
            query='''SELECT DISTINCT CAST(:tenant AS uuid),pa.id,pb.id,CAST(:rule AS uuid),CAST(similarity(pa.name,pb.name)*100 AS numeric(5,2)),
                jsonb_build_object('a_name',pa.name,'b_name',pb.name,'city',pa.city,'similarity',similarity(pa.name,pb.name)),'pending'
                FROM party pa JOIN party pb ON pa.id<pb.id AND lower(pa.city)=lower(pb.city)
                AND similarity(pa.name,pb.name)>=:threshold WHERE pa.kind='person' AND pb.kind='person' '''+active
        inserted=len(session.execute(text(prefix+query+suffix),params).all()) if query else 0
        counts[kind]=counts.get(kind,0)+inserted;total+=inserted
    return dict(inserted=total,ruleBreakdown=counts)


@router.post('/duplicates/scan')
def scan_duplicates(user:LeadAdmin):
    admin(user)
    with tenant_session(user.tenant_id) as session:
        session.execute(text('SELECT pg_advisory_xact_lock(hashtext(:tenant),7093)'),dict(tenant=user.tenant_id))
        return dict(ok=True,**scan(session,user.tenant_id))


@router.get('/duplicates')
def candidates(user:LeadAdmin,status:Literal['pending','confirmed','dismissed','merged']='pending',ruleKind:str|None=None):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text('''SELECT c.id,c.status,c.score,c.evidence,c.detected_at AS "detectedAt",
            c.party_a_id AS "partyAId",pa.name AS "partyAName",pa.email AS "partyAEmail",
            c.party_b_id AS "partyBId",pb.name AS "partyBName",pb.email AS "partyBEmail",mr.name AS "ruleName",mr.kind AS "ruleKind"
            FROM party_duplicate_candidate c JOIN party pa ON pa.id=c.party_a_id AND pa.tenant_id=c.tenant_id
            JOIN party pb ON pb.id=c.party_b_id AND pb.tenant_id=c.tenant_id
            LEFT JOIN party_match_rule mr ON mr.id=c.matched_by_rule_id AND mr.tenant_id=c.tenant_id
            WHERE c.tenant_id=:tenant AND c.status=:status AND (CAST(:kind AS text) IS NULL OR mr.kind=:kind)
            ORDER BY c.detected_at DESC LIMIT 500'''),dict(tenant=user.tenant_id,status=status,kind=ruleKind or None)).mappings().all()
        return dict(candidates=[dict(row) for row in rows])


@router.post('/duplicates/{candidate_id}/dismiss')
def dismiss(candidate_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        actor=user_party(session,user)
        session.execute(text("UPDATE party_duplicate_candidate SET status='dismissed',resolved_at=now(),resolved_by_party_id=:actor WHERE tenant_id=:tenant AND id=:id AND status='pending'"),dict(tenant=user.tenant_id,id=candidate_id,actor=actor))
    return dict(ok=True)
