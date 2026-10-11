"""Atomic duplicate merge; relationship conflicts cannot commit a partial merge."""
import json
from pathlib import Path
from uuid import UUID
from fastapi import APIRouter,HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel,ConfigDict,Field,model_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .notes import activity
from .parties import admin

router=APIRouter(prefix='/api/lead-management/parties',tags=['Lead Management duplicate records'])
EDGES=[tuple(edge) for edge in json.loads(Path(__file__).with_name('party_merge_edges.json').read_text())]
# These are historical identities, not current ownership. Preserve both ends.
HISTORICAL={('party_merge_log','winner_party_id'),('party_merge_log','loser_party_id'),
    ('party_merge_log','merged_by_party_id'),('party_duplicate_candidate','party_a_id'),('party_duplicate_candidate','party_b_id')}
EDGE_SQL='''SELECT relation.relname,a.attname FROM pg_constraint con JOIN pg_class relation ON relation.oid=con.conrelid JOIN pg_attribute a
    ON a.attrelid=con.conrelid AND a.attnum=ANY(con.conkey)
    WHERE con.contype='f' AND con.confrelid='public.party'::regclass ORDER BY 1,2'''


class MergeBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    winnerId:UUID
    loserId:UUID
    candidateId:UUID|None=None
    note:str|None=Field(default=None,max_length=20000)

    @model_validator(mode='after')
    def different(self):
        if self.winnerId==self.loserId:raise ValueError('Winner and loser must differ')
        return self


def merge(session,user,body):
    params=dict(tenant=user.tenant_id,winner=body.winnerId,loser=body.loserId)
    # Fail closed if a migration adds a relationship that has not been reviewed.
    if set(map(tuple,session.execute(text(EDGE_SQL)).all()))!=set(EDGES):raise HTTPException(409,'Party relationships changed; merge mapping needs review')
    session.execute(text('SELECT pg_advisory_xact_lock(hashtext(:tenant),7093)'),params)
    rows=session.execute(text('SELECT * FROM party WHERE tenant_id=:tenant AND id IN (:winner,:loser) ORDER BY id FOR UPDATE'),params).mappings().all()
    if len(rows)!=2:raise HTTPException(404,'One or both parties were not found')
    if any(row['is_merged'] or row['is_system'] for row in rows):raise HTTPException(409,'Merged or system parties cannot be merged')
    if rows[0]['kind']!=rows[1]['kind']:raise HTTPException(409,'Party kinds must match')
    related=session.scalar(text('''WITH RECURSIVE ancestors AS (
        SELECT id,parent_party_id FROM party WHERE tenant_id=:tenant AND id=:winner
        UNION SELECT p.id,p.parent_party_id FROM party p JOIN ancestors a ON p.id=a.parent_party_id WHERE p.tenant_id=:tenant)
        SELECT 1 FROM ancestors WHERE id=:loser LIMIT 1'''),params)
    if related:raise HTTPException(409,'Resolve the parent relationship before merging these parties')
    accounts=session.execute(text('SELECT id FROM app_user WHERE tenant_id=:tenant AND party_id IN (:winner,:loser) FOR UPDATE'),params).all()
    if len(accounts)>1:raise HTTPException(409,'Both parties have login accounts; resolve their identities before merging')
    actor=user_party(session,user)
    if body.candidateId:
        candidate=session.execute(text('SELECT party_a_id,party_b_id,status FROM party_duplicate_candidate WHERE tenant_id=:tenant AND id=:candidate FOR UPDATE'),{**params,'candidate':body.candidateId}).mappings().first()
        if not candidate or {candidate['party_a_id'],candidate['party_b_id']}!={body.winnerId,body.loserId} or candidate['status']!='pending':raise HTTPException(409,'Duplicate candidate does not match this pending pair')
    # Never silently discard different consent decisions or business histories.
    conflict=session.scalar(text('''SELECT 1 FROM party_consent w JOIN party_consent l ON w.channel=l.channel
        WHERE w.tenant_id=:tenant AND l.tenant_id=:tenant AND w.party_id=:winner AND l.party_id=:loser
        AND w.valid_to IS NULL AND l.valid_to IS NULL AND w.opt_in<>l.opt_in LIMIT 1'''),params)
    if conflict:raise HTTPException(409,'Resolve conflicting consent choices before merging')
    for table,column in [('learner_profile',None),('attendance','batch_session_id'),('campaign_recipient','campaign_id'),('tw_conversation','channel')]:
        match=f' AND w."{column}"=l."{column}"' if column else ''
        conflict=session.scalar(text(f'''SELECT 1 FROM "{table}" w JOIN "{table}" l ON w.tenant_id=l.tenant_id {match}
            WHERE w.tenant_id=:tenant AND w.party_id=:winner AND l.party_id=:loser LIMIT 1'''),params)
        if conflict:raise HTTPException(409,f'Both parties have overlapping {table.replace("_"," ")} records; resolve these before merging')
    reparented={};removed={}
    # Existing merge precedence: winner's primary contact/affiliation wins.
    session.execute(text('''UPDATE contact_point l SET is_primary=false WHERE l.tenant_id=:tenant AND l.party_id=:loser AND l.is_primary
        AND EXISTS(SELECT 1 FROM contact_point w WHERE w.tenant_id=:tenant AND w.party_id=:winner AND w.kind=l.kind AND w.is_primary)'''),params)
    session.execute(text('''UPDATE party_affiliation l SET is_primary=false WHERE l.tenant_id=:tenant AND l.person_party_id=:loser AND l.is_primary AND l.valid_to IS NULL
        AND EXISTS(SELECT 1 FROM party_affiliation w WHERE w.tenant_id=:tenant AND w.person_party_id=:winner AND w.is_primary AND w.valid_to IS NULL)'''),params)
    deleted=session.execute(text('''DELETE FROM party_affiliation WHERE tenant_id=:tenant AND
        ((person_party_id=:winner AND org_party_id=:loser) OR (person_party_id=:loser AND org_party_id=:winner)) RETURNING *'''),params).mappings().all()
    if deleted:removed['party_affiliation']=[dict(row) for row in deleted]
    session.execute(text('''UPDATE party_consent l SET valid_to=CURRENT_DATE,updated_at=now() WHERE l.tenant_id=:tenant AND l.party_id=:loser AND l.valid_to IS NULL
        AND EXISTS(SELECT 1 FROM party_consent w WHERE w.tenant_id=:tenant AND w.party_id=:winner AND w.channel=l.channel AND w.valid_to IS NULL)'''),params)
    # Keep removed duplicate link rows in the audit snapshot, not just a count.
    for table,owner,columns in [('party_role','party_id',['role','valid_from']),('party_external_id','party_id',['system','external_id']),
        ('course_assignment','party_id',['course_id']),('batch_assignment','party_id',['cohort_id']),('leave_day','user_id',['date']),('calendar_invitee','user_id',['event_id'])]:
        scope='l.tenant_id=:tenant' if table!='calendar_invitee' else 'EXISTS(SELECT 1 FROM calendar_event e WHERE e.id=l.event_id AND e.tenant_id=:tenant)'
        winner_scope='w.tenant_id=:tenant AND ' if table!='calendar_invitee' else ''
        match=' AND '.join(f'w."{column}"=l."{column}"' for column in columns)
        deleted=session.execute(text(f'''DELETE FROM "{table}" l WHERE {scope} AND l."{owner}"=:loser
            AND EXISTS(SELECT 1 FROM "{table}" w WHERE {winner_scope} w."{owner}"=:winner AND {match}) RETURNING l.*'''),params).mappings().all()
        if deleted:removed[table]=[dict(row) for row in deleted];reparented[table+'_deleted_dupes']=len(deleted)
    # Avoid creating a self-parent when a child becomes the surviving record.
    session.execute(text('UPDATE party SET parent_party_id=NULL WHERE tenant_id=:tenant AND id=:winner AND parent_party_id=:loser'),params)
    for table,column in EDGES+[('activity','party_id')]:
        if (table,column) in HISTORICAL:continue
        scope='t.tenant_id=:tenant' if table!='calendar_invitee' else 'EXISTS(SELECT 1 FROM calendar_event e WHERE e.id=t.event_id AND e.tenant_id=:tenant)'
        count=session.execute(text(f'UPDATE "{table}" t SET "{column}"=:winner WHERE {scope} AND t."{column}"=:loser'),params).rowcount
        if count:reparented[f'{table}.{column}']=count
    session.execute(text('UPDATE party SET is_merged=true,merged_into_party_id=:winner,merged_at=now() WHERE tenant_id=:tenant AND id=:loser'),params)
    actor=body.winnerId if actor==body.loserId else actor
    session.execute(text('''UPDATE party_duplicate_candidate SET status='merged',resolved_at=now(),resolved_by_party_id=:actor
        WHERE tenant_id=:tenant AND party_a_id=LEAST(CAST(:winner AS uuid),CAST(:loser AS uuid))
        AND party_b_id=GREATEST(CAST(:winner AS uuid),CAST(:loser AS uuid)) AND status='pending' '''),{**params,'actor':actor})
    loser=next(dict(row) for row in rows if row['id']==body.loserId)
    snapshot=json.dumps(jsonable_encoder(dict(loser=loser,reparented=reparented,removedDuplicateLinks=removed)))
    log=session.scalar(text('''INSERT INTO party_merge_log(tenant_id,winner_party_id,loser_party_id,merged_by_party_id,snapshot,note)
        VALUES (:tenant,:winner,:loser,:actor,CAST(:snapshot AS jsonb),:note) RETURNING id'''),{**params,'actor':actor,'snapshot':snapshot,'note':body.note})
    activity(session,user,dict(id=None,party_id=body.winnerId),'Party merged',f'Merged party {body.loserId} into this record.',dict(loserId=str(body.loserId),mergeLogId=str(log),reparented=reparented))
    return dict(ok=True,logId=log,reparented=reparented)


@router.post('/merge')
def merge_parties(body:MergeBody,user:LeadAdmin):
    admin(user)
    try:
        with tenant_session(user.tenant_id) as session:return merge(session,user,body)
    except IntegrityError:
        # Catch only after the transaction context has rolled back every write.
        raise HTTPException(409,'Linked records conflict; no merge changes were saved') from None
