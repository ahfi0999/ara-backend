"""Snapshot-grounded CRM assistant. Suggested actions never execute implicitly."""
import json
import re
from datetime import datetime,timezone
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import Field,ConfigDict
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .agent_reads import owned
from .agent_actions import Structured
from . import agent_provider,agent_context

router=APIRouter(prefix='/api/lead-management/agents',tags=['Lead Management assistant'])
PROMPT=Path(__file__).with_name('agent_edify_prompt.txt').read_text(encoding='utf-8')


def snapshot(user,question):
    params=dict(tenant=user.tenant_id,user=user.user_id)
    active="EXISTS(SELECT 1 FROM party_role pr WHERE pr.tenant_id=:tenant AND pr.party_id=w.party_id AND pr.role='lead' AND pr.valid_to IS NULL)"
    with tenant_session(user.tenant_id) as session:
        def rows(sql):return [dict(r) for r in session.execute(text(sql),params).mappings()]
        totals=rows(f'''SELECT
            (SELECT count(*) FROM lead l JOIN work_item w ON w.id=l.work_item_id AND w.tenant_id=l.tenant_id WHERE l.tenant_id=:tenant AND {active}) AS "activeLeads",
            (SELECT count(*) FROM party_role WHERE tenant_id=:tenant AND role='learner' AND valid_to IS NULL) AS "enrolledLearners",
            (SELECT count(*) FROM support_case WHERE tenant_id=:tenant AND status NOT IN ('closed','resolved','cancelled')) AS "openCases",
            (SELECT count(*) FROM support_case WHERE tenant_id=:tenant AND due_at<now() AND status NOT IN ('closed','resolved','cancelled')) AS "overdueCases",
            (SELECT count(*) FROM approval WHERE tenant_id=:tenant AND status='pending') AS "pendingApprovals",
            (SELECT count(*) FROM agent_run WHERE tenant_id=:tenant AND live=true) AS "liveAgents"''')[0]
        result=dict(generatedAt=datetime.now(timezone.utc).isoformat(),user=rows('SELECT id,name,email FROM app_user WHERE tenant_id=:tenant AND id=:user')[0],totals=totals,groups=[])
        result['ratingFunnel']=rows(f'''SELECT l.rating,count(*) AS count FROM lead l JOIN work_item w ON w.id=l.work_item_id AND w.tenant_id=l.tenant_id
            WHERE l.tenant_id=:tenant AND {active} GROUP BY l.rating''')
        result['topLeads']=rows(f'''SELECT w.number,p.name,l.rating,l.score,l.program,p.city,l.value,u.name AS "advisorName",
            round(extract(epoch FROM(now()-(SELECT max(ts) FROM activity a WHERE a.tenant_id=:tenant AND a.work_item_id=w.id)))/86400) AS "daysSinceLastTouch"
            FROM lead l JOIN work_item w ON w.id=l.work_item_id AND w.tenant_id=l.tenant_id JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id
            LEFT JOIN app_user u ON u.party_id=l.advisor_id AND u.tenant_id=l.tenant_id WHERE l.tenant_id=:tenant AND {active}
            ORDER BY CASE l.rating WHEN 'superhot' THEN 0 WHEN 'hot' THEN 1 WHEN 'warm' THEN 2 WHEN 'lukewarm' THEN 3 WHEN 'attempted' THEN 4 WHEN 'new lead' THEN 5 ELSE 6 END,l.score DESC NULLS LAST LIMIT 25''')
        result['recentLearners']=rows('''SELECT e.party_id AS "partyId",p.name,pr.name AS program,e.created_at AS "enrolledAt",e.price_paid::text AS "pricePaid"
            FROM enrolment e JOIN party p ON p.id=e.party_id AND p.tenant_id=e.tenant_id LEFT JOIN program pr ON pr.id=e.program_id AND pr.tenant_id=e.tenant_id
            WHERE e.tenant_id=:tenant ORDER BY e.created_at DESC LIMIT 10''')
        result['casesSummary']=dict(byStatus={r['status']:r['count'] for r in rows('SELECT status,count(*) AS count FROM support_case WHERE tenant_id=:tenant GROUP BY status')},
            byCategory={r['category']:r['count'] for r in rows('SELECT category,count(*) AS count FROM support_case WHERE tenant_id=:tenant GROUP BY category')},
            recent=rows('''SELECT w.number,c.subject,c.status,c.priority,u.name AS assignee,c.created_at AS "createdAt" FROM support_case c
                JOIN work_item w ON w.id=c.work_item_id AND w.tenant_id=c.tenant_id LEFT JOIN app_user u ON u.party_id=w.assignee_id AND u.tenant_id=c.tenant_id
                WHERE c.tenant_id=:tenant AND c.status NOT IN ('closed','resolved','cancelled') ORDER BY c.created_at DESC LIMIT 10'''))
        result['cohorts']=rows('''SELECT c.name,c.status,c.seats,c.start_date AS "startDate",
            (SELECT p.name FROM program_course pc JOIN program p ON p.id=pc.program_id AND p.tenant_id=pc.tenant_id WHERE pc.tenant_id=:tenant AND pc.course_id=c.course_id ORDER BY pc.rank,p.name LIMIT 1) AS "programName",
            (SELECT count(DISTINCT ba.party_id) FROM batch_assignment ba WHERE ba.tenant_id=:tenant AND ba.cohort_id=c.id) AS assigned
            FROM cohort c WHERE c.tenant_id=:tenant AND c.enabled=true ORDER BY c.start_date NULLS LAST LIMIT 12''')
        result['programs']=rows(f'''SELECT p.id,p.name,p.price,p.enabled,
            (SELECT count(*) FROM lead l JOIN work_item w ON w.id=l.work_item_id AND w.tenant_id=l.tenant_id WHERE l.tenant_id=:tenant AND l.program_id=p.id AND {active}) AS "activeLeads",
            (SELECT count(*) FROM enrolment e WHERE e.tenant_id=:tenant AND e.program_id=p.id) AS enrolments FROM program p WHERE p.tenant_id=:tenant ORDER BY p.name''')
        result['users']=rows('SELECT id,name,email,role,active FROM app_user WHERE tenant_id=:tenant ORDER BY created_at LIMIT 50')
        result['recentAgentRuns']=rows('''SELECT r.agent_key AS "agentKey",a.name AS "agentName",r.status,r.target,r.started_at AS "startedAt"
            FROM agent_run r JOIN agent a ON a.tenant_id=r.tenant_id AND a.key=r.agent_key WHERE r.tenant_id=:tenant ORDER BY r.started_at DESC LIMIT 12''')
        result['approvals']=rows('''SELECT a.id,a.action_type AS "actionType",a.status,p.name AS "partyName",a.created_at AS "createdAt" FROM approval a
            LEFT JOIN work_item w ON w.id=a.work_item_id AND w.tenant_id=a.tenant_id LEFT JOIN party p ON p.id=w.party_id AND p.tenant_id=a.tenant_id
            WHERE a.tenant_id=:tenant ORDER BY a.created_at DESC LIMIT 10''')
        forecast=rows('SELECT narrative FROM forecast_snapshot WHERE tenant_id=:tenant ORDER BY generated_at DESC LIMIT 1')
        result['forecastNarrative']=forecast[0]['narrative'] if forecast else None
    match=re.search(r'\bLEAD-\d+\b',question,re.I)
    reference=match[0].upper() if match else next((r['number'] for r in result['topLeads'] if r['name'] and r['name'].lower() in question.lower()),None)
    result['deepLead']=None
    if reference:
        try:result['deepLead']=agent_context.prompt(agent_context.load(user,reference))
        except HTTPException as exc:
            if exc.status_code!=404:raise
    return jsonable_encoder(result)


class Citation(Structured):
    kind:Literal['lead','learner','case','program','cohort','user','agent']
    ref:str=Field(min_length=1,max_length=100)
    label:str=Field(min_length=1,max_length=300)


class Suggestion(Structured):
    action:Literal['draft_outreach','rescore_lead','refresh_nba','rescore_all','run_forecast']
    leadNumber:str|None=None
    label:str=Field(min_length=1,max_length=300)
    rationale:str=Field(min_length=1,max_length=2000)


class Answer(Structured):
    answer:str=Field(min_length=1,max_length=20000)
    citations:list[Citation]=Field(default_factory=list,max_length=20)
    suggestedAction:Suggestion|None=None


def grounded(output,data):
    allowed=dict(lead={r['number'] for r in data['topLeads']},learner={r['partyId'] for r in data['recentLearners']},
        case={r['number'] for r in data['casesSummary']['recent']},program={r['id'] for r in data['programs']},user={r['id'] for r in data['users']},
        agent={r['agentKey'] for r in data['recentAgentRuns']},cohort=set())
    citations=[c.model_dump() for c in output.citations if c.ref in allowed[c.kind]][:8]
    suggestion=output.suggestedAction
    if suggestion and suggestion.action in ('draft_outreach','rescore_lead','refresh_nba') and suggestion.leadNumber not in allowed['lead']:suggestion=None
    action=suggestion.model_dump() if suggestion else None
    if action and action['action'] in ('rescore_all','run_forecast'):action.pop('leadNumber',None)
    return dict(answer=output.answer,citations=citations,suggestedAction=action)


class Question(Structured):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    question:str=Field(min_length=1,max_length=1000)
    sessionId:UUID|None=None


@router.post('/fiona/ask')
@router.post('/edify/ask', include_in_schema=False)
def ask(body:Question,user:LeadAdmin):
    # Reject someone else's session before building context or making a paid call.
    if body.sessionId:
        with tenant_session(user.tenant_id) as session:owned(session,user,body.sessionId)
    agent_provider.configured()
    data=snapshot(user,body.question)
    result=agent_provider.structured(PROMPT,'Question: '+body.question+'\nCRM snapshot:\n'+json.dumps(data,ensure_ascii=False),Answer,'edify_answer',1500)
    answer=grounded(result.output,data)
    with tenant_session(user.tenant_id) as session:
        actor=user_party(session,user);sid=body.sessionId
        if sid:
            owned(session,user,sid)
            session.execute(text('UPDATE edify_chat_session SET last_at=now() WHERE tenant_id=:tenant AND id=:id AND user_id=:actor'),dict(tenant=user.tenant_id,id=sid,actor=actor))
        else:
            sid=session.scalar(text('INSERT INTO edify_chat_session(tenant_id,user_id,title,last_at) VALUES (:tenant,:actor,:title,now()) RETURNING id'),dict(tenant=user.tenant_id,actor=actor,title=body.question[:60]))
        row=session.execute(text('''INSERT INTO edify_chat_message(tenant_id,user_id,session_id,question,answer,citations,suggested,model,tokens_in,tokens_out)
            VALUES (:tenant,:actor,:sid,:question,:answer,CAST(:citations AS jsonb),CAST(:suggested AS jsonb),:model,:input,:output) RETURNING id,asked_at'''),
            dict(tenant=user.tenant_id,actor=actor,sid=sid,question=body.question,answer=answer['answer'],citations=json.dumps(answer['citations']),
                suggested=json.dumps(answer['suggestedAction']) if answer['suggestedAction'] else None,model=result.model,input=result.tokens_in,output=result.tokens_out)).one()
        session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
            VALUES (:tenant,'user',:actor,'edify_asked','edify_chat_message',:id,CAST(:context AS jsonb))'''),
            dict(tenant=user.tenant_id,actor=actor,id=row.id,context=json.dumps(dict(sessionId=str(sid),model=result.model,tokensIn=result.tokens_in,tokensOut=result.tokens_out))))
    return dict(messageId=row.id,sessionId=sid,question=body.question,askedAt=row.asked_at,**answer)
