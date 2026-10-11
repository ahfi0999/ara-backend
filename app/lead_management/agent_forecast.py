"""Deterministic pipeline figures with a validated model-written briefing."""
import json
import re
from collections import defaultdict
from datetime import datetime,timedelta,timezone
from decimal import Decimal,ROUND_HALF_UP
from pathlib import Path
from typing import Literal
from fastapi import APIRouter,HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .agent_actions import Structured
from . import agent_provider,agent_runtime

router=APIRouter(prefix='/api/lead-management/agents/forecast',tags=['Lead Management forecast'])
PROMPT=Path(__file__).with_name('agent_forecast_prompt.txt').read_text(encoding='utf-8')
PROB={key:Decimal(value) for key,value in {'new lead':'.05','attempted':'.10','cold':'.05','lukewarm':'.12','warm':'.20','hot':'.45','superhot':'.75','enrolled':'1'}.items()}


def money(value):
    raw=re.sub(r'[₹,\s]','',str(value or ''));match=re.fullmatch(r'(\d+(?:\.\d+)?)(L|Cr|k)?',raw,re.I)
    if not match:return Decimal(0)
    return Decimal(match[1])*{'l':100000,'cr':10000000,'k':1000,'':1}[(match[2] or '').lower()]


def rounded(value):return int(Decimal(value).quantize(Decimal('1'),rounding=ROUND_HALF_UP))


def aggregate(user):
    now=datetime.now(timezone.utc);params=dict(tenant=user.tenant_id)
    with tenant_session(user.tenant_id) as session:
        leads=[dict(r) for r in session.execute(text('''SELECT w.number,p.name,l.program,l.program_id,l.rating,l.score,l.value,l.fee_paid,l.fee_due,l.due_date,
            (SELECT max(ts) FROM activity a WHERE a.tenant_id=:tenant AND a.work_item_id=w.id) AS last_touch
            FROM lead l JOIN work_item w ON w.id=l.work_item_id AND w.tenant_id=l.tenant_id JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id
            WHERE l.tenant_id=:tenant AND p.merged_into_party_id IS NULL'''),params).mappings()]
        enroll=session.execute(text("SELECT count(*) FILTER(WHERE created_at>now()-interval '30 days') AS recent,COALESCE(sum(price_paid),0) AS revenue FROM enrolment WHERE tenant_id=:tenant"),params).mappings().one()
        programs=[dict(r) for r in session.execute(text('''SELECT p.id,p.name,p.price,(SELECT count(*) FROM enrolment e WHERE e.tenant_id=:tenant AND e.program_id=p.id) AS enrolled,
            (SELECT count(*) FROM enrolment e WHERE e.tenant_id=:tenant AND e.program_id=p.id AND e.created_at>now()-interval '30 days') AS recent
            FROM program p WHERE p.tenant_id=:tenant AND p.enabled=true ORDER BY p.name'''),params).mappings()]
        cohorts=[dict(r) for r in session.execute(text('''SELECT c.id AS "cohortId",c.name AS "cohortName",c.seats,c.start_date AS "startDate",c.status,
            (SELECT p.name FROM program_course pc JOIN program p ON p.id=pc.program_id AND p.tenant_id=pc.tenant_id
                WHERE pc.tenant_id=:tenant AND pc.course_id=c.course_id ORDER BY pc.rank,p.name LIMIT 1) AS "programName",
            (SELECT count(DISTINCT party_id) FROM batch_assignment ba WHERE ba.tenant_id=:tenant AND ba.cohort_id=c.id) AS assigned
            FROM cohort c WHERE c.tenant_id=:tenant AND c.enabled=true AND c.status IN ('upcoming','running') ORDER BY c.start_date NULLS LAST LIMIT 12'''),params).mappings()]
    funnel={};by_program=defaultdict(lambda:defaultdict(int));active=[]
    for lead in leads:
        rating=lead['rating'];value=money(lead['value'])
        group=funnel.setdefault(rating,dict(rating=rating,count=0,parsedValueINR=Decimal(0)));group['count']+=1;group['parsedValueINR']+=value
        by_program[lead['program_id']][rating]+=1
        if rating!='enrolled':active.append(lead)
    weighted=sum((group['parsedValueINR']*PROB.get(rating,Decimal('.1')) for rating,group in funnel.items() if rating!='enrolled'),Decimal(0))
    by_program_out=[]
    for program in programs:
        ratings=dict(by_program[program['id']]);price=program['price']
        expected=sum((Decimal(price or 0)*PROB.get(rating,Decimal('.1'))*count for rating,count in ratings.items() if rating!='enrolled'),Decimal(0))
        by_program_out.append(dict(programId=str(program['id']),programName=program['name'],price=float(price) if price is not None else None,leadsByRating=ratings,enrolments=program['enrolled'],enrolmentsLast30d=program['recent'],expectedFromOpenLeadsINR=rounded(expected)))
    for cohort in cohorts:
        cohort['cohortId']=str(cohort['cohortId']);cohort['fillPct']=rounded(Decimal(cohort['assigned'])*100/cohort['seats']) if cohort['seats'] and cohort['seats']>0 else None
        cohort['startDate']=cohort['startDate'].isoformat() if cohort['startDate'] else None
    order={r:i for i,r in enumerate(('superhot','hot','warm','lukewarm','attempted','new lead'))}
    top=sorted(active,key=lambda r:(order.get(r['rating'],6),-(r['score'] if r['score'] is not None else -1)))[:25]
    return dict(generatedAt=now.isoformat(),totals=dict(activeLeads=len(active),enrolledLast30d=enroll['recent'],parsedPipelineINR=rounded(sum((money(r['value']) for r in active),Decimal(0))),weightedPipelineINR=rounded(weighted),
        collectedFeeINR=rounded(sum((Decimal(r['fee_paid'] or 0) for r in leads),Decimal(0))+Decimal(enroll['revenue'])),feeDueINR=rounded(sum((Decimal(r['fee_due'] or 0) for r in active),Decimal(0)))),
        ratingFunnel=[dict(g,parsedValueINR=rounded(g['parsedValueINR'])) for g in funnel.values()],byProgram=by_program_out,cohorts=cohorts,
        atRisk=dict(silent7d=sum(r['rating'] in ('hot','superhot') and (not r['last_touch'] or r['last_touch']<now-timedelta(days=7)) for r in active),
            overdueFees=sum(bool(r['fee_due'] and r['fee_due']>0 and r['due_date'] and r['due_date']<now.date()) for r in active),missingProgram=sum(r['program_id'] is None for r in active)),
        topOpenLeads=[dict(number=r['number'],name=r['name'],program=r['program'],rating=r['rating'],score=r['score'],parsedValueINR=rounded(money(r['value'])),
            daysSinceLastTouch=rounded(Decimal(str((now-r['last_touch']).total_seconds()/86400))) if r['last_touch'] else None) for r in top])


class Risk(Structured):
    title:str=Field(min_length=1,max_length=300)
    detail:str=Field(min_length=1,max_length=2000)
    severity:Literal['low','med','high']


class Opportunity(Structured):
    title:str=Field(min_length=1,max_length=300)
    detail:str=Field(min_length=1,max_length=2000)


class Priority(Structured):
    leadNumber:str=Field(min_length=1,max_length=100)
    reason:str=Field(min_length=1,max_length=1000)


class Narrative(Structured):
    headline:str=Field(min_length=1,max_length=500)
    healthSummary:str=Field(min_length=1,max_length=4000)
    risks:list[Risk]=Field(max_length=8)
    opportunities:list[Opportunity]=Field(max_length=8)
    priorityLeads:list[Priority]=Field(max_length=10)
    monthTargetReadout:str=Field(min_length=1,max_length=500)


@router.post('/run')
def run_forecast(user:LeadAdmin):
    agent_provider.configured()
    with agent_runtime.running(user.tenant_id,'forecast','pipeline forecast',['aggregate','narrate','write_back']) as run:
        numbers=aggregate(user);run.done(0,'Pipeline aggregated')
        result=agent_provider.structured(PROMPT,json.dumps(numbers,ensure_ascii=False),Narrative,'pipeline_forecast',2400)
        narrative=result.output.model_dump();allowed={r['number'] for r in numbers['topOpenLeads']}
        if any(p['leadNumber'] not in allowed for p in narrative['priorityLeads']):raise HTTPException(502,'Forecast referenced a lead outside the supplied evidence')
        run.done(1,'Briefing validated')
        with tenant_session(user.tenant_id) as session:
            agent_runtime.enabled(session,user.tenant_id,'forecast');actor=user_party(session,user)
            row=session.execute(text('''INSERT INTO forecast_snapshot(tenant_id,numbers,narrative,model,tokens_in,tokens_out,generated_by)
                VALUES (:tenant,CAST(:numbers AS jsonb),CAST(:narrative AS jsonb),:model,:input,:output,:actor) RETURNING generated_at'''),
                dict(tenant=user.tenant_id,numbers=json.dumps(numbers),narrative=json.dumps(narrative),model=result.model,input=result.tokens_in,output=result.tokens_out,actor=actor)).one()
            session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
                VALUES (:tenant,'agent',:actor,'forecast_generated','work_item',:id,CAST(:context AS jsonb))'''),
                dict(tenant=user.tenant_id,actor=actor,id=run.id,context=json.dumps(dict(model=result.model,weightedPipelineINR=numbers['totals']['weightedPipelineINR']))))
        run.done(2,'Snapshot saved')
        return dict(generatedAt=row.generated_at,numbers=numbers,narrative=narrative,model=result.model,tokensIn=result.tokens_in,tokensOut=result.tokens_out)
