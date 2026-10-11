"""Lead evidence for explicit agent requests, with private mailbox isolation."""
import json
from datetime import datetime,timezone
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text
from .database import tenant_session
from .notes import find_lead
from .inbox_reads import MESSAGE_VISIBLE


def load(user,reference):
    with tenant_session(user.tenant_id) as session:
        lead=find_lead(session,user,reference);params=dict(tenant=user.tenant_id,user=user.user_id,work=lead['id'],party=lead['party_id'])
        row=session.execute(text('''SELECT w.id AS "workItemId",w.number,w.party_id AS "partyId",w.created_at,p.name,p.email,p.phone,p.city,
            p.identifiers,p.attributes,l.program,l.source,l.source_label AS "sourceLabel",l.stage,l.stage_label AS "stageLabel",l.description,l.value,
            l.score AS "prevScore",l.heat AS "prevHeat",l.rating,l.score_reason AS "prevScoreReason",l.score_label AS "prevScoreLabel",l.score_desc AS "prevScoreDesc",
            l.nba_headline AS "nbaHeadline",l.nba_why AS "nbaWhy",l.nba_confidence AS "nbaConfidence",l.fee_paid AS "feePaid",l.fee_due AS "feeDue",l.due_date AS "dueDate",
            l.registered_date AS "registeredDate",u.name AS "advisorName" FROM work_item w JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id
            JOIN lead l ON l.work_item_id=w.id AND l.tenant_id=w.tenant_id LEFT JOIN app_user u ON u.party_id=l.advisor_id AND u.tenant_id=w.tenant_id
            WHERE w.tenant_id=:tenant AND w.id=:work AND p.merged_into_party_id IS NULL'''),params).mappings().one_or_none()
        if not row:
            from fastapi import HTTPException
            raise HTTPException(404,'Lead not found')
        result=dict(row)
        result['prevSignals']=[dict(r) for r in session.execute(text('SELECT text,weight,kind FROM lead_score_signal WHERE tenant_id=:tenant AND work_item_id=:work ORDER BY rank LIMIT 12'),params).mappings()]
        # Legacy email activity has no dependable mailbox owner. Use visible messages instead.
        result['recentActivity']=[dict(r) for r in session.execute(text('''SELECT actor_type AS "actorType",actor_name AS "actorName",channel,verb,detail,tag,payload,ts
            FROM activity WHERE tenant_id=:tenant AND work_item_id=:work AND COALESCE(lower(channel),'') NOT IN ('email','gmail','mail')
            AND COALESCE(lower(payload->>'channel'),'') NOT IN ('email','gmail','mail') AND COALESCE(lower(payload->>'kind'),'') NOT IN ('email','gmail','mail')
            AND lower(verb) NOT LIKE '%email%' ORDER BY ts DESC LIMIT 15'''),params).mappings()]
        result['messages']=[dict(r) for r in session.execute(text(f'''SELECT m.channel,m.direction,m.subject,m.body,m.sent_at FROM tw_message m
            JOIN tw_conversation c ON c.id=m.conversation_id AND c.tenant_id=m.tenant_id WHERE m.tenant_id=:tenant AND c.party_id=:party AND {MESSAGE_VISIBLE}
            ORDER BY m.sent_at DESC LIMIT 30'''),params).mappings()]
        result['noteCount']=session.scalar(text("SELECT count(*) FROM activity WHERE tenant_id=:tenant AND work_item_id=:work AND (verb ILIKE '%note%' OR payload->>'kind'='note')"),params)
        now=datetime.now(timezone.utc);result['ageDays']=max(0,round((now-result.pop('created_at')).total_seconds()/86400))
        last=result['recentActivity'][0]['ts'] if result['recentActivity'] else None
        result['daysSinceLastTouch']=max(0,round((now-last).total_seconds()/86400)) if last else None
        return result


def prompt(context):
    def bounded(value):
        if isinstance(value,str):return value[:6000]
        if isinstance(value,dict):return {key:bounded(item) for key,item in value.items()}
        if isinstance(value,list):return [bounded(item) for item in value[:40]]
        return value
    return json.dumps(bounded(jsonable_encoder(context)),ensure_ascii=False)
