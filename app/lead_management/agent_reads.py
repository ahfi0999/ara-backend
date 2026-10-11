"""Existing agent dashboards, settings and owner-scoped assistant history."""
import json
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party

router=APIRouter(prefix='/api/lead-management/agents',tags=['Lead Management agents'])
META=json.loads(Path(__file__).with_name('agent_meta.json').read_text(encoding='utf-8'))


def public_key(key):return 'fiona' if key == 'edify' else key

def public_name(name):return name.replace('Digital Edify', 'Fiona Solutions').replace('Edify', 'Fiona').replace('Kona', 'Fiona')

def meta(key):return META.get(key,META['_fallback'])


def latest_forecast(session,tenant):
    row=session.execute(text('''SELECT id,generated_at AS "generatedAt",numbers,narrative,model,tokens_in AS "tokensIn",tokens_out AS "tokensOut"
        FROM forecast_snapshot WHERE tenant_id=:tenant ORDER BY generated_at DESC LIMIT 1'''),dict(tenant=tenant)).mappings().first()
    return dict(row) if row else None


def compact_money(value):
    value=float(value)
    if value>=10000000:return '₹'+format(value/10000000,'.1f').removesuffix('.0')+'Cr'
    if value>=100000:return '₹'+str(int(value/100000+0.5))+'L'
    if value>=1000:return '₹'+str(int(value/1000+0.5))+'k'
    return '₹'+format(value,'g')


@router.get('/runs')
def cards(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text('''SELECT a.key,a.name,
            (SELECT jsonb_build_object('status',ar.status,'target',ar.target,'live',ar.live) FROM agent_run ar
             WHERE ar.tenant_id=:tenant AND ar.agent_key=a.key ORDER BY ar.started_at DESC LIMIT 1) AS last,
            (SELECT count(*) FROM agent_run ar WHERE ar.tenant_id=:tenant AND ar.agent_key=a.key AND ar.status='completed' AND ar.started_at>now()-interval '24 hours') AS completed
            FROM agent a WHERE a.tenant_id=:tenant AND a.enabled=true ORDER BY CASE a.domain WHEN 'sales' THEN 0 ELSE 1 END,a.name'''),dict(tenant=user.tenant_id)).mappings().all()
        forecast=latest_forecast(session,user.tenant_id)
    results=[]
    for row in rows:
        info=meta(row['key']);last=row['last'] or {};live=bool(last.get('live') and last.get('status')=='running');target=last.get('target')
        item=dict(id=public_key(row['key']),name=public_name(row['name']),**{k:info[k] for k in ('glyph','iconKey','desc','metricLabel','rightPill')},live=live,target=target,
            status=('Running · '+(target or info['metricLabel'])) if live else 'Idle · '+(target or 'ready'),metricValue=str(row['completed']))
        if row['key']=='forecast' and forecast:
            total=(forecast['numbers'] or {}).get('totals',{}).get('weightedPipelineINR');narrative=forecast['narrative'] or {}
            if total is not None:item['metricValue']=compact_money(total)
            if narrative.get('monthTargetReadout'):item['rightPill']=narrative['monthTargetReadout'][:60]
            if narrative.get('headline'):item['status']='Idle · '+narrative['headline'][:80]
        results.append(item)
    return dict(runs=results)


@router.get('/recent')
def recent(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text('''SELECT ar.work_item_id AS id,ar.agent_key,a.name,ar.target,ar.status,ar.live FROM agent_run ar
            JOIN agent a ON a.tenant_id=ar.tenant_id AND a.key=ar.agent_key WHERE ar.tenant_id=:tenant AND ar.started_at>now()-interval '24 hours'
            ORDER BY ar.live DESC,ar.started_at DESC LIMIT 12'''),dict(tenant=user.tenant_id)).mappings().all()
        return dict(recent=[dict(id=r['id'],agentKey=public_key(r['agent_key']),label=public_name(r['name'])+(' · '+r['target'] if r['target'] else ''),
            status='run' if r['live'] and r['status']=='running' else 'done' if r['status']=='completed' else 'wait') for r in rows])


@router.get('/catalog')
def catalog(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text('''SELECT a.key,a.name,a.domain,a.operates_on AS "operatesOn",a.enabled,COALESCE(ap.mode,'supervised') AS mode,
            (SELECT jsonb_build_object('workItemId',ar.work_item_id,'startedAt',ar.started_at,'finishedAt',ar.finished_at,'status',ar.status,'target',ar.target,'live',ar.live,'steps',ar.steps)
             FROM agent_run ar WHERE ar.tenant_id=:tenant AND ar.agent_key=a.key ORDER BY ar.started_at DESC LIMIT 1) AS "lastRun",
            (SELECT count(*) FROM agent_run ar WHERE ar.tenant_id=:tenant AND ar.agent_key=a.key AND ar.started_at>now()-interval '24 hours') AS "runsToday"
            FROM agent a LEFT JOIN approval_policy ap ON ap.tenant_id=a.tenant_id AND ap.action_type=a.key WHERE a.tenant_id=:tenant
            ORDER BY CASE a.domain WHEN 'sales' THEN 0 ELSE 1 END,a.name'''),dict(tenant=user.tenant_id)).mappings().all()
        return dict(agents=[dict(r,key=public_key(r['key']),name=public_name(r['name']),status=meta(r['key'])['status'],capabilities=meta(r['key']).get('capabilities',[]),phase=meta(r['key']).get('phase'),missing=meta(r['key']).get('missing')) for r in rows])


@router.get('/forecast/latest')
def forecast(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:return latest_forecast(session,user.tenant_id)


@router.get('/{key}/runs')
def runs(key:str,user:LeadAdmin,limit:int=Query(10,ge=1,le=50)):
    key = 'edify' if key == 'fiona' else key
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text('''SELECT ar.work_item_id AS "workItemId",w.number,ar.agent_key AS "agentKey",ar.status,ar.target,ar.live,ar.steps,
            ar.started_at AS "startedAt",ar.finished_at AS "finishedAt" FROM agent_run ar JOIN work_item w ON w.id=ar.work_item_id AND w.tenant_id=ar.tenant_id
            WHERE ar.tenant_id=:tenant AND ar.agent_key=:key ORDER BY ar.started_at DESC LIMIT :limit'''),dict(tenant=user.tenant_id,key=key,limit=limit)).mappings().all()
        return dict(runs=[dict(row) for row in rows])


@router.get('/fiona/sessions')
@router.get('/edify/sessions', include_in_schema=False)
def sessions(user:LeadAdmin,limit:int=Query(50,ge=1,le=200)):
    with tenant_session(user.tenant_id) as session:
        actor=user_party(session,user)
        rows=session.execute(text('''SELECT s.id,s.title,s.created_at AS "createdAt",s.last_at AS "lastAt",
            (SELECT count(*) FROM edify_chat_message m WHERE m.tenant_id=:tenant AND m.session_id=s.id AND m.user_id=:actor) AS "messageCount",
            (SELECT left(m.question,80) FROM edify_chat_message m WHERE m.tenant_id=:tenant AND m.session_id=s.id AND m.user_id=:actor ORDER BY m.asked_at DESC LIMIT 1) AS preview
            FROM edify_chat_session s WHERE s.tenant_id=:tenant AND s.user_id=:actor ORDER BY s.last_at DESC LIMIT :limit'''),dict(tenant=user.tenant_id,actor=actor,limit=limit)).mappings().all()
        return dict(sessions=[dict(row) for row in rows])


def owned(session,user,id):
    actor=user_party(session,user)
    row=session.execute(text('''SELECT id,title,created_at AS "createdAt",last_at AS "lastAt" FROM edify_chat_session
        WHERE tenant_id=:tenant AND id=:id AND user_id=:actor FOR UPDATE'''),dict(tenant=user.tenant_id,id=id,actor=actor)).mappings().first()
    if not row:raise HTTPException(404,'Session not found')
    return dict(row),actor


@router.get('/fiona/sessions/{session_id}')
@router.get('/edify/sessions/{session_id}', include_in_schema=False)
def session_detail(session_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        summary,actor=owned(session,user,session_id)
        rows=session.execute(text('''SELECT id AS "messageId",session_id AS "sessionId",asked_at AS "askedAt",question,answer,COALESCE(citations,'[]'::jsonb) AS citations,suggested AS "suggestedAction"
            FROM edify_chat_message WHERE tenant_id=:tenant AND session_id=:id AND user_id=:actor ORDER BY asked_at,id'''),dict(tenant=user.tenant_id,id=session_id,actor=actor)).mappings().all()
        summary.update(messageCount=len(rows),preview=rows[-1]['question'][:80] if rows else None)
        return dict(session=summary,messages=[dict(row) for row in rows])


class SessionTitle(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True)
    title:str=Field(min_length=1,max_length=200)


@router.patch('/fiona/sessions/{session_id}')
@router.patch('/edify/sessions/{session_id}', include_in_schema=False)
def rename(session_id:UUID,body:SessionTitle,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        _,actor=owned(session,user,session_id)
        session.execute(text('UPDATE edify_chat_session SET title=:title WHERE tenant_id=:tenant AND user_id=:actor AND id=:id'),dict(tenant=user.tenant_id,actor=actor,id=session_id,title=body.title))
    return dict(ok=True)


@router.delete('/fiona/sessions/{session_id}')
@router.delete('/edify/sessions/{session_id}', include_in_schema=False)
def delete(session_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        _,actor=owned(session,user,session_id)
        params=dict(tenant=user.tenant_id,actor=actor,id=session_id)
        session.execute(text('DELETE FROM edify_chat_message WHERE tenant_id=:tenant AND user_id=:actor AND session_id=:id'),params)
        session.execute(text('DELETE FROM edify_chat_session WHERE tenant_id=:tenant AND user_id=:actor AND id=:id'),params)
    return dict(ok=True)


class AgentPatch(BaseModel):
    enabled:bool|None=None
    mode:Literal['auto','supervised','manual']|None=None


@router.patch('/{key}')
def update(key:str,body:AgentPatch,user:LeadAdmin):
    key = 'edify' if key == 'fiona' else key
    if user.role!='admin':raise HTTPException(403,'Admin only')
    with tenant_session(user.tenant_id) as session:
        params=dict(tenant=user.tenant_id,key=key)
        if not session.scalar(text('SELECT 1 FROM agent WHERE tenant_id=:tenant AND key=:key FOR UPDATE'),params):raise HTTPException(404,'Agent not found')
        if body.enabled is not None:session.execute(text('UPDATE agent SET enabled=:enabled WHERE tenant_id=:tenant AND key=:key'),dict(params,enabled=body.enabled))
        if body.mode:session.execute(text('''INSERT INTO approval_policy(tenant_id,action_type,mode) VALUES (:tenant,:key,:mode)
            ON CONFLICT(tenant_id,action_type) DO UPDATE SET mode=EXCLUDED.mode'''),dict(params,mode=body.mode))
    return dict(ok=True)
