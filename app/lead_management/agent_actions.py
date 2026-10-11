"""Existing lead scoring, next-action suggestion and supervised outreach."""
import json
from pathlib import Path
from typing import Literal
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from . import agent_context,agent_provider,agent_runtime

router=APIRouter(prefix='/api/lead-management/agents',tags=['Lead Management agent actions'])
PROMPTS={key:Path(__file__).with_name('agent_'+key+'_prompt.txt').read_text(encoding='utf-8') for key in ('scoring','nba','outreach')}


class Structured(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)


class Signal(Structured):
    text:str=Field(min_length=1,max_length=300)
    weight:str=Field(min_length=1,max_length=40)
    kind:Literal['pos','neg','neu']


class Score(Structured):
    score:int=Field(ge=0,le=100,strict=True)
    scoreLabel:str=Field(min_length=1,max_length=240)
    scoreDesc:str=Field(min_length=1,max_length=1000)
    signals:list[Signal]=Field(min_length=1,max_length=12)


class Nba(Structured):
    nbaLabel:str=Field(min_length=1,max_length=240)
    nbaIcon:Literal['send','clock','mail','star','check','info','money']
    nbaHeadline:str=Field(min_length=1,max_length=1000)
    nbaWhy:str=Field(min_length=1,max_length=2000)
    nbaConfidence:int=Field(ge=0,le=100,strict=True)


class Draft(Structured):
    subject:str=Field(min_length=1,max_length=120)
    body:str=Field(min_length=1,max_length=20000)


def audit(session,user,ctx,key,detail,payload):
    actor=session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND is_system=true LIMIT 1'),dict(tenant=user.tenant_id))
    if not actor:raise HTTPException(503,'System actor is not configured')
    params=dict(tenant=user.tenant_id,work=ctx['workItemId'],party=ctx['partyId'],actor=actor,name={'scoring':'Lead Scoring Agent','nba':'Next-Best-Action Agent','outreach':'Outreach Agent'}[key],
        verb={'scoring':'re-scored','nba':'suggested','outreach':'drafted a follow-up email for'}[key],detail=detail,payload=json.dumps(payload,default=str),tag='need' if key=='outreach' else 'auto')
    session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,verb,detail,tag,icon_key,icon_bg,icon_stroke,payload)
        VALUES (:tenant,:work,:party,'agent',:actor,:name,:verb,:detail,:tag,'star','rgba(0,174,239,.1)','#009BD7',CAST(:payload AS jsonb))'''),params)
    session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
        VALUES (:tenant,'agent',:actor,:action,'work_item',:work,CAST(:payload AS jsonb))'''),dict(params,action={'scoring':'lead_rescored','nba':'nba_suggested','outreach':'outreach_drafted'}[key]))


def execute(user,reference,key):
    agent_provider.configured();ctx=agent_context.load(user,reference)
    steps=['plan','retrieve_context',{'scoring':'score','nba':'suggest','outreach':'draft'}[key],'approval_gate' if key=='outreach' else 'write_back']
    with agent_runtime.running(user.tenant_id,key,{'scoring':'re-scoring ','nba':'suggesting for ','outreach':'drafting for '}[key]+ctx['name'],steps) as run:
        run.done(0,'Lead '+ctx['number']);run.done(1,f"{len(ctx['prevSignals'])} signals, {len(ctx['recentActivity'])} activities")
        schema={'scoring':Score,'nba':Nba,'outreach':Draft}[key]
        result=agent_provider.structured(PROMPTS[key],agent_context.prompt(ctx),schema,'lead_'+key,1600 if key=='scoring' else 1000)
        output=result.output.model_dump();run.done(2,'Result validated')
        with tenant_session(user.tenant_id) as session:
            agent_runtime.enabled(session,user.tenant_id,key)
            params=dict(tenant=user.tenant_id,work=ctx['workItemId'])
            current=session.execute(text('''SELECT l.rating,l.score FROM lead l JOIN work_item w ON w.id=l.work_item_id AND w.tenant_id=l.tenant_id
                JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id WHERE l.tenant_id=:tenant AND l.work_item_id=:work
                AND p.merged_into_party_id IS NULL FOR UPDATE OF l'''),params).mappings().first()
            if not current:raise HTTPException(409,'Lead changed while this agent was running')
            if current['rating']!=ctx['rating']:raise HTTPException(409,'Lead rating changed; run the agent again with the new evidence')
            if key=='scoring':
                session.execute(text('''UPDATE lead SET score=:score,score_label=:scoreLabel,score_desc=:scoreDesc,score_reason=:scoreDesc
                    WHERE tenant_id=:tenant AND work_item_id=:work'''),dict(params,**output))
                session.execute(text('DELETE FROM lead_score_signal WHERE tenant_id=:tenant AND work_item_id=:work'),params)
                for rank,signal in enumerate(output['signals']):session.execute(text('''INSERT INTO lead_score_signal(tenant_id,work_item_id,text,weight,kind,rank)
                    VALUES (:tenant,:work,:text,:weight,:kind,:rank)'''),dict(params,**signal,rank=rank))
                audit(session,user,ctx,key,f"Score {current['score']} → {output['score']} (rating: {ctx['rating']}). {output['scoreDesc']}",dict(before=current['score'],after=output['score'],rating=ctx['rating'],model=result.model))
                response=dict(before=dict(score=current['score'],rating=ctx['rating']),after=output)
            elif key=='nba':
                session.execute(text('''UPDATE lead SET nba_label=:nbaLabel,nba_icon=:nbaIcon,nba_headline=:nbaHeadline,nba_why=:nbaWhy,nba_confidence=:nbaConfidence
                    WHERE tenant_id=:tenant AND work_item_id=:work'''),dict(params,**output))
                audit(session,user,ctx,key,f"{output['nbaLabel']} ({output['nbaConfidence']}% conf). {output['nbaWhy'][:200]}",dict(nbaLabel=output['nbaLabel'],confidence=output['nbaConfidence'],rating=ctx['rating'],model=result.model))
                response=dict(nba=output)
            else:
                approval=session.scalar(text('''INSERT INTO approval(tenant_id,work_item_id,action_type,mode,status,proposed,requested_by)
                    VALUES (:tenant,:work,'send_email','supervised','pending',CAST(:proposed AS jsonb),'outreach') RETURNING id'''),dict(params,proposed=json.dumps(dict(channel='email',**output))))
                audit(session,user,ctx,key,'"'+output['subject']+'" — awaiting your approval.',dict(approvalId=str(approval),model=result.model,subject=ctx['name']))
                response=dict(approvalId=str(approval),draft=output)
        run.done(3,'done')
        return dict(response,runWorkItemId=str(run.id))


@router.post('/scoring/score/{reference}')
def score(reference:str,user:LeadAdmin):return execute(user,reference,'scoring')


@router.post('/nba/suggest/{reference}')
def nba(reference:str,user:LeadAdmin):return execute(user,reference,'nba')


@router.post('/outreach/draft/{reference}',status_code=201)
def outreach(reference:str,user:LeadAdmin):return execute(user,reference,'outreach')


@router.post('/scoring/score-all')
def score_all(user:LeadAdmin):
    agent_provider.configured()
    with tenant_session(user.tenant_id) as session:
        agent_runtime.enabled(session,user.tenant_id,'scoring')
        rows=session.scalars(text("SELECT w.number FROM work_item w JOIN lead l ON l.work_item_id=w.id AND l.tenant_id=w.tenant_id WHERE w.tenant_id=:tenant AND l.rating<>'enrolled' ORDER BY w.created_at DESC"),dict(tenant=user.tenant_id)).all()
    scored=0;failed=0
    for reference in rows:
        try:execute(user,reference,'scoring');scored+=1
        except Exception:failed+=1
    return dict(scored=scored,failed=failed)
