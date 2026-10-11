"""Tenant-scoped, redacted context for editable inbox reply drafts."""
import json
from datetime import date, datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

from .database import tenant_session
from .identity import LeadAdmin
from .inbox_reads import EMAIL_SCOPE, MESSAGE_VISIBLE, parameters
from .views import user_party
from . import inbox_ai_provider as provider

router = APIRouter(prefix='/api/lead-management/twilio', tags=['Lead Management inbox'])
DRAFTABLE = ('sms', 'whatsapp', 'web', 'email')


class DraftRequest(BaseModel):
    channel: str | None = None


def iso(value):
    if value is None: return None
    if isinstance(value, datetime): return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date): return value.isoformat()
    return str(value)


def load_context(session, user, conversation_id, requested):
    params = parameters(user, id=conversation_id)
    row = session.execute(text(f'''SELECT c.channel,p.id AS party_id,p.name,p.email,p.phone,p.city,latest.*
        FROM tw_conversation c JOIN party p ON p.id=c.party_id AND p.tenant_id=c.tenant_id
        LEFT JOIN LATERAL(SELECT w.id AS work_item_id,l.program,COALESCE(l.source_label,l.source) AS source,
            COALESCE(l.stage_label,l.stage) AS stage,l.lead_status AS "leadStatus",l.rating,l.delivery_mode AS "deliveryMode",
            l.description,l.value AS "valueContext",l.next_followup_at AS "nextFollowupAt",l.demo_attended_at AS "demoAttendedAt",
            l.visited_date AS "visitedDate",l.visiting_date AS "visitingDate",l.score AS "previousScore",
            l.score_reason AS "previousScoreReason",l.nba_headline AS "previousNextAction",au.name AS "advisorName"
            FROM work_item w LEFT JOIN lead l ON l.work_item_id=w.id AND l.tenant_id=w.tenant_id
            LEFT JOIN app_user au ON au.party_id=l.advisor_id AND au.tenant_id=w.tenant_id
            WHERE w.tenant_id=:tenant AND w.party_id=p.id AND w.type='lead' ORDER BY w.created_at DESC LIMIT 1) latest ON TRUE
        WHERE c.tenant_id=:tenant AND c.id=:id AND {EMAIL_SCOPE}'''), params).mappings().first()
    if not row: raise HTTPException(404, 'Conversation not found')
    channel = requested if requested in DRAFTABLE else row['channel']
    if channel not in DRAFTABLE: raise HTTPException(400, 'This channel does not support reply drafts')
    identifiers = (row['name'], row['email'], row['phone'])
    def clean(value, limit=1200): return provider.redact(value, identifiers, limit)
    def optional(value, limit=1200): return clean(value, limit) if value is not None else None
    params.update(party=row['party_id'], work=row['work_item_id'])
    history = session.execute(text(f'''SELECT m.channel,m.direction,m.kind,m.subject,m.body,m.sent_at
        FROM tw_message m JOIN tw_conversation c ON c.id=m.conversation_id AND c.tenant_id=m.tenant_id
        WHERE m.tenant_id=:tenant AND c.party_id=:party AND (COALESCE(BTRIM(m.body),'')<>'' OR COALESCE(BTRIM(m.subject),'')<>'')
        AND {MESSAGE_VISIBLE} ORDER BY m.sent_at DESC LIMIT 60'''), params).mappings().all()
    if not history: raise HTTPException(400, 'This conversation has no messages to draft from')
    conversations = [dict(channel=m['channel'], direction=m['direction'], kind=m['kind'] or 'message',
        subject=optional(m['subject'], 240), body=clean(m['body']), sentAt=iso(m['sent_at'])) for m in reversed(history)]
    # Email activity has no mailbox foreign key. Its text cannot safely be
    # attributed to a visible account; visible email messages above supply it.
    activities = session.execute(text('''SELECT actor_name,channel,verb,detail,tag,ts FROM activity
        WHERE tenant_id=:tenant AND (party_id=:party OR work_item_id=:work)
        AND COALESCE(lower(channel),'') NOT IN ('email','gmail','mail')
        AND COALESCE(lower(payload->>'channel'),'') NOT IN ('email','gmail','mail')
        AND COALESCE(lower(payload->>'kind'),'') NOT IN ('email','gmail','mail')
        AND lower(verb) NOT LIKE '%email%' ORDER BY ts DESC LIMIT 30'''), params).mappings().all()
    tasks = session.execute(text('''SELECT t.kind,t.title,t.notes,t.due_at,t.status,au.name AS assignee
        FROM lead_task t LEFT JOIN app_user au ON au.party_id=t.assignee_party_id AND au.tenant_id=t.tenant_id
        WHERE t.tenant_id=:tenant AND t.work_item_id=:work ORDER BY (t.status='open') DESC,t.due_at ASC LIMIT 20'''), params).mappings().all() if row['work_item_id'] else []
    signals = session.execute(text('''SELECT text,weight,kind FROM lead_score_signal WHERE tenant_id=:tenant
        AND work_item_id=:work ORDER BY rank LIMIT 12'''), params).mappings().all() if row['work_item_id'] else []
    enrollment = session.execute(text('''SELECT e.status,pg.name AS program,e.registered_date,
        COALESCE((SELECT array_agg(DISTINCT co.name ORDER BY co.name) FROM course_assignment ca
            JOIN course co ON co.id=ca.course_id AND co.tenant_id=ca.tenant_id WHERE ca.tenant_id=:tenant AND ca.enrolment_id=e.id),'{}') AS courses,
        COALESCE((SELECT array_agg(DISTINCT ch.code ORDER BY ch.code) FROM batch_assignment ba
            JOIN cohort ch ON ch.id=ba.cohort_id AND ch.tenant_id=ba.tenant_id WHERE ba.tenant_id=:tenant AND ba.enrolment_id=e.id AND ch.code IS NOT NULL),'{}') AS batches
        FROM enrolment e LEFT JOIN program pg ON pg.id=e.program_id AND pg.tenant_id=e.tenant_id
        WHERE e.tenant_id=:tenant AND e.party_id=:party ORDER BY e.created_at DESC LIMIT 1'''), params).mappings().first()
    profile = {key: optional(row[key]) for key in ('program','city','source','stage','leadStatus','rating','deliveryMode','advisorName')}
    profile.update({key: optional(row[key], limit) for key, limit in (('description',1200),('valueContext',300),('previousScoreReason',500),('previousNextAction',500))})
    profile.update({key: iso(row[key])[:10] if row[key] else None for key in ('nextFollowupAt','demoAttendedAt','visitedDate','visitingDate')})
    profile['previousScore'] = row['previousScore']
    return dict(channel=channel, salesProfile=profile, conversationHistory=conversations,
        activityHistory=[dict(actorName=optional(a['actor_name'],120),channel=a['channel'],verb=clean(a['verb'],160),
            detail=optional(a['detail'],500),tag=optional(a['tag'],100),timestamp=iso(a['ts'])) for a in activities],
        tasks=[dict(kind=t['kind'],title=clean(t['title'],240),notes=optional(t['notes'],500),dueAt=iso(t['due_at']),
            status=t['status'],assigneeName=optional(t['assignee'])) for t in tasks],
        scoreSignals=[dict(text=clean(s['text'],300),weight=str(s['weight']),kind=s['kind']) for s in signals],
        enrollment=dict(status=enrollment['status'],program=optional(enrollment['program']),registeredDate=iso(enrollment['registered_date']),
            courseNames=[clean(v) for v in enrollment['courses']],batchCodes=[clean(v) for v in enrollment['batches']]) if enrollment else None)


@router.post('/conversations/{conversation_id}/ai-draft')
def draft(conversation_id: UUID, user: LeadAdmin, body: DraftRequest | None = None):
    if not provider.enabled(): raise HTTPException(404, 'AI reply assist is not enabled here')
    with tenant_session(user.tenant_id) as session:
        context = load_context(session, user, conversation_id, ((body.channel if body else '') or '').strip().lower())
    try:
        result = provider.draft_reply(context)
    except Exception:
        # Provider diagnostics may contain private data; never expose or log them.
        raise HTTPException(503, 'AI reply service is temporarily unavailable. Please write the reply manually and try again later.') from None
    with tenant_session(user.tenant_id) as session:
        audit = dict(channel=context['channel'],messagesUsed=len(context['conversationHistory']),activitiesUsed=len(context['activityHistory']),
            tasksUsed=len(context['tasks']),confidence=result.confidence,provider='openai',model=provider.model())
        session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
            VALUES (:tenant,'user',:actor,'inbox_reply_drafted','tw_conversation',:id,CAST(:context AS jsonb))'''),
            parameters(user,id=conversation_id,actor=user_party(session,user),context=json.dumps(audit)))
    return dict(draft=dict(**result.model_dump(),generatedAt=datetime.now(timezone.utc).isoformat()))
