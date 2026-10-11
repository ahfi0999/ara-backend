"""CRM support cases: board, lifecycle, comments and post-commit notifications."""
import json
import re
from datetime import datetime
from math import floor
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query
from pydantic import AliasChoices,BaseModel,ConfigDict,Field,StrictBool,field_validator,model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import activity,NoteBody
from .views import user_party
from .notifications import emit_event

router=APIRouter(prefix='/api/lead-management/cases',tags=['Lead Management cases'])
QUERIES=json.loads(Path(__file__).with_name('case_queries.json').read_text(encoding='utf-8'))
Status=Literal['open','in_progress','pending','resolved','closed','cancelled']
Category=Literal['billing','technical','content_lms','onboarding','cohort_batch','refund','certificate','data_privacy','other']
Requester=Literal['lead','learner','external']
SEVERITY={1:'Critical',2:'High',3:'Medium',4:'Low'}
CATEGORY={'billing':'Billing','technical':'Technical','content_lms':'Course content','onboarding':'Onboarding','cohort_batch':'Cohort / Batch','refund':'Refund','certificate':'Certificate','data_privacy':'Data / Privacy','other':'Other'}
GROUP={'billing':'Money','refund':'Money','content_lms':'Content','certificate':'Content','cohort_batch':'Delivery','onboarding':'Delivery','technical':'Access','data_privacy':'Data','other':'Other'}
LABEL={'open':'Open','in_progress':'In progress','pending':'Pending','resolved':'Resolved','closed':'Closed','cancelled':'Cancelled'}


def lookup(reference):
    try:return 'id',UUID(reference)
    except ValueError:return 'number',reference


def state(status):
    return 'closed_won' if status in ('closed','resolved') else 'closed_lost' if status=='cancelled' else 'in_progress' if status in ('in_progress','pending') else 'open'


def enrich(row):
    row=dict(row)
    status=row['status'];reopened=int(row.get('reopenCount') or 0)
    display='Reopened' if status in ('open','in_progress') and reopened else 'Pending Learner' if status=='pending' and row.get('pendingWith')=='learner' else 'Pending Internal' if status=='pending' and row.get('pendingWith')=='internal' else {'open':'New','in_progress':'In Progress'}.get(status,LABEL[status])
    kind,label,href=None,None,None
    if row.get('enrolNumber'):kind,label,href='enrolment',row['enrolNumber'],f"/enrollments/{row['enrolId']}"
    elif row.get('isLearner') and row.get('partyId'):kind,label,href='learner',row['requesterName'],f"/learners/{row['partyId']}"
    elif row.get('leadNumber'):kind,label,href='lead',row['leadNumber'],f"/records/{row['leadNumber']}"
    row.update(source=row.get('source') or 'manual',isAuto=row.get('source')=='auto',reopenCount=reopened,
        severity=SEVERITY.get(int(row['priority']),'Medium'),typeGroup=GROUP.get(row['category'],'Other'),
        typeLabel=row.get('typeLabel') or CATEGORY.get(row['category'],'Case'),
        slaMinutes=floor(float(row['slaMinutes'])+.5) if row.get('slaMinutes') is not None else None,
        displayStatus=display,aboutKind=kind,aboutLabel=label,aboutHref=href)
    return row


def next_action(row):
    if row['status'] in ('closed','resolved','cancelled'):return None
    parts=[row['severity']+' severity']
    if row['slaState']=='breached':parts.append('SLA breached')
    elif row['slaState']=='active' and row['slaMinutes'] is not None:
        hours=row['slaMinutes']//60
        parts.append(f'{hours}h to SLA' if hours>=1 else f"{row['slaMinutes']}m to SLA")
    elif row['slaState']=='paused':parts.append('SLA paused')
    if row['reopenCount']:parts.append(f"reopened {row['reopenCount']}×")
    action='Reply and set the next step.'
    if not row['assigneeId']:action='Assign an owner.'
    elif row['slaState']=='breached':action='Resolve now — SLA is breached.'
    elif row['status']=='pending' and row.get('pendingWith')=='learner':action='Follow up with the learner.'
    elif row['status']=='pending' and row.get('pendingWith')=='internal':action='Chase the internal team.'
    return {'text':' · '.join(parts),'action':action}


@router.get('/dashboard')
def dashboard(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        data={key:[dict(row) for row in session.execute(text(QUERIES[key]),dict(tenant=user.tenant_id)).mappings()]
            for key in ('counts','byPriority','byCategory','byAssignee','oldestOpen','recentClosed')}
        data['counts']=data['counts'][0]
        return data


@router.get('')
def list_cases(user:LeadAdmin,status:Status|None=None,assigneeId:UUID|None=None,category:Category|None=None,
    priority:int|None=Query(default=None,ge=1,le=4),requesterKind:Requester|None=None,source:Literal['manual','auto']|None=None,q:str=Query(default='',max_length=1000)):
    params={'tenant':user.tenant_id};filters=[]
    for field,value in [('status',status),('category',category),('priority',priority),('requester_kind',requesterKind),('source',source)]:
        if value is not None:filters.append(f't.{field}=:{field}');params[field]=value
    if assigneeId:
        filters.append('wi.assignee_id IN (SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:assignee)');params['assignee']=assigneeId
    if q.strip():
        filters.append('(wi.number ILIKE :query OR t.subject ILIKE :query OR t.requester_name ILIKE :query OR t.requester_email ILIKE :query)');params['query']='%'+q.strip()+'%'
    sql=QUERIES['list'].replace('{filters}',' AND '+' AND '.join(filters) if filters else '')
    with tenant_session(user.tenant_id) as session:return {'cases':[enrich(row) for row in session.execute(text(sql),params).mappings()]}


@router.get('/{reference}')
def detail(reference:str,user:LeadAdmin):
    column,value=lookup(reference)
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text(QUERIES['detail'].replace('{column}',column)),dict(tenant=user.tenant_id,reference=value)).mappings().first()
        if not row:raise HTTPException(404,'Case not found')
        result=enrich(row)
        timeline=session.execute(text(QUERIES['timeline']),dict(tenant=user.tenant_id,work=row['id'])).mappings().all()
        linked=None
        if row['partyId'] and row['isLearner']:linked={'kind':'learner','href':f"/learners/{row['partyId']}",'label':'Learner record'}
        elif row['partyId'] and row['leadNumber']:linked={'kind':'lead','href':f"/records/{row['leadNumber']}",'label':row['leadNumber']}
        return {'case':result,'timeline':timeline,'linked':linked,'nba':next_action(result)}


def resolve(session,user,reference):
    column,value=lookup(reference)
    row=session.execute(text(f'''SELECT t.*,wi.id,wi.number,wi.assignee_id,u.id AS user_id,u.name AS assignee_name
        FROM work_item wi JOIN support_case t ON t.work_item_id=wi.id
        LEFT JOIN app_user u ON u.party_id=wi.assignee_id AND u.tenant_id=wi.tenant_id
        WHERE wi.tenant_id=:tenant AND t.tenant_id=:tenant AND wi.{column}=:value AND wi.type='support_case'
        FOR UPDATE OF wi,t'''),dict(tenant=user.tenant_id,value=value)).mappings().first()
    if not row:raise HTTPException(404,'Case not found')
    return row


def assignee(session,user,identifier):
    if not identifier:return None,None
    row=session.execute(text('SELECT party_id,name FROM app_user WHERE tenant_id=:tenant AND id=:id AND active=true'),dict(tenant=user.tenant_id,id=identifier)).mappings().first()
    if not row:raise HTTPException(404,'Assignee not found or inactive')
    return row['party_id'],row['name']


class CasePatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    subject:str|None=Field(default=None,min_length=1,max_length=2000)
    description:str|None=Field(default=None,max_length=200000)
    category:Category|None=None
    priority:int|None=Field(default=None,ge=1,le=4)
    status:Status|None=None
    assigneeId:UUID|None=None
    dueAt:datetime|None=None
    remindAt:datetime|None=None
    typeLabel:str|None=Field(default=None,max_length=500)
    channel:str|None=Field(default=None,max_length=200)
    raisedBy:Literal['learner','internal','system']|None=None
    pendingWith:Literal['learner','internal']|None=None
    source:Literal['manual','auto']|None=None
    preventable:StrictBool|None=None
    rootCause:str|None=Field(default=None,max_length=20000)
    systemicRef:str|None=Field(default=None,max_length=2000)
    escalate:StrictBool=False

    @field_validator('subject','category','priority','status','source')
    @classmethod
    def not_null(cls,value):
        if value is None:raise ValueError('Field cannot be null')
        return value

    @field_validator('dueAt','remindAt')
    @classmethod
    def timezone_required(cls,value):
        if value and value.tzinfo is None:raise ValueError('Timestamp requires a timezone')
        return value


class CaseCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    requesterName:str=Field(min_length=1,max_length=300,validation_alias=AliasChoices('requesterName','name'))
    requesterEmail:str=Field(min_length=1,max_length=320,validation_alias=AliasChoices('requesterEmail','email'))
    requesterPhone:str=Field(min_length=1,max_length=100,validation_alias=AliasChoices('requesterPhone','phone'))
    requesterKind:Requester='external'
    subject:str=Field(min_length=1,max_length=2000)
    description:str|None=Field(default=None,max_length=200000)
    category:Category='other'
    priority:int=Field(default=3,ge=1,le=4)
    partyId:UUID|None=None
    assigneeId:UUID|None=None
    dueAt:datetime|None=None
    remindAt:datetime|None=None

    @model_validator(mode='after')
    def valid_requester(self):
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',self.requesterEmail):raise ValueError('Email looks invalid')
        if self.requesterKind!='external' and self.partyId is None:raise ValueError('Linked party is required')
        for value in (self.dueAt,self.remindAt):
            if value and value.tzinfo is None:raise ValueError('Timestamp requires a timezone')
        return self


@router.post('',status_code=201)
def create(body:CaseCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        if body.partyId:
            if not session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR SHARE'),dict(tenant=user.tenant_id,party=body.partyId)):
                raise HTTPException(404,'Linked party not found')
            if body.requesterKind!='external' and not session.scalar(text('SELECT 1 FROM party_role WHERE tenant_id=:tenant AND party_id=:party AND role=:role AND valid_to IS NULL LIMIT 1'),dict(tenant=user.tenant_id,party=body.partyId,role=body.requesterKind)):
                raise HTTPException(400,'Linked party does not currently hold the specified role')
        assigned,assigned_name=assignee(session,user,body.assigneeId)
        actor=user_party(session,user)
        number='CSE-'+str(session.scalar(text("SELECT nextval('seq_support_case')")))
        work=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id,assignee_id,state) VALUES (:tenant,:number,'support_case',:party,:assignee,'open') RETURNING id"),dict(tenant=user.tenant_id,number=number,party=body.partyId,assignee=assigned))
        session.execute(text('''INSERT INTO support_case(work_item_id,tenant_id,requester_name,requester_email,requester_phone,requester_kind,party_id,subject,description,category,priority,status,due_at,remind_at,created_by_id)
            VALUES (:work,:tenant,:requesterName,:requesterEmail,:requesterPhone,:requesterKind,:partyId,:subject,:description,:category,:priority,'open',:dueAt,:remindAt,:actor)'''),dict(**body.model_dump(),work=work,tenant=user.tenant_id,actor=actor))
        item={'id':work,'party_id':body.partyId}
        activity(session,user,item,'Case created',f'{body.subject} · {CATEGORY[body.category]} · '+{1:'Urgent',2:'High',3:'Medium',4:'Low'}[body.priority],{'when':'Just now','kind':'create','category':body.category,'priority':body.priority})
        if assigned_name:activity(session,user,item,'Assigned','Assignee: unassigned → '+assigned_name,{'when':'Just now','kind':'assign'})
    emit_event(user.tenant_id,'case.opened',dict(caseId=str(work),number=number,subject=body.subject,category=body.category,priority=body.priority,requesterName=body.requesterName,requesterEmail=body.requesterEmail,requesterKind=body.requesterKind,assigneeName=assigned_name))
    return {'case':{'id':work,'number':number}}


@router.patch('/{reference}')
def edit(reference:str,body:CasePatch,user:LeadAdmin):
    if body.status=='closed':raise HTTPException(400,'Use the close action with a resolution to close a case')
    fields=body.model_dump(exclude_unset=True);fields.pop('escalate',None)
    if body.escalate:fields['priority']=1
    columns={'subject':'subject','description':'description','category':'category','priority':'priority','status':'status',
        'dueAt':'due_at','remindAt':'remind_at','typeLabel':'type_label','channel':'channel','raisedBy':'raised_by','pendingWith':'pending_with',
        'source':'source','preventable':'preventable','rootCause':'root_cause','systemicRef':'systemic_ref'}
    with tenant_session(user.tenant_id) as session:
        before=resolve(session,user,reference);params={'tenant':user.tenant_id,'work':before['id']}
        assigned,assigned_name=assignee(session,user,fields.get('assigneeId')) if 'assigneeId' in fields else (None,None)
        case_fields={key:(value or None) if isinstance(value,str) else value for key,value in fields.items() if key in columns}
        sets=[f'{columns[key]}=:{key}' for key in case_fields]
        if body.status=='resolved' and before['status']!='resolved':sets.append('resolved_at=now()')
        if sets:session.execute(text('UPDATE support_case SET '+','.join(sets)+' WHERE tenant_id=:tenant AND work_item_id=:work'),dict(**params,**case_fields))
        worksets=[]
        if 'assigneeId' in fields:worksets.append('assignee_id=:assignee');params['assignee']=assigned
        if 'status' in fields:worksets.append('state=:state');params['state']=state(body.status)
        if fields:worksets.append('updated_at=now()')
        if worksets:session.execute(text('UPDATE work_item SET '+','.join(worksets)+' WHERE tenant_id=:tenant AND id=:work'),params)
        for key,value in case_fields.items():
            old=before[columns[key]]
            if old==value:continue
            verb,kind=key[0].upper()+key[1:],'edit'
            old_display,new_display=old,value
            if key=='category':old_display,new_display=CATEGORY.get(old,old),CATEGORY.get(value,value)
            if key=='priority':verb,kind='Priority','priority';old_display,new_display=SEVERITY[old],SEVERITY[value]
            if key=='status':verb,kind='Status','status';old_display,new_display=LABEL[old],LABEL[value]
            line=f'{verb}: {old_display if old_display is not None else "—"} → {new_display if new_display is not None else "—"}'
            if key=='description':line='Description: '+('cleared' if not value else 'added' if not old else 'updated')
            if key=='priority' and body.escalate:verb,line='Escalated','Case escalated to Critical'
            activity(session,user,before,verb,line,{'when':'Just now','kind':kind})
        if 'assigneeId' in fields and before['assignee_id']!=assigned:
            activity(session,user,before,'Assigned',f"Assignee: {before['assignee_name'] or 'unassigned'} → {assigned_name or 'unassigned'}",{'when':'Just now','kind':'assign'})
    return {'ok':True}


@router.post('/{reference}/comments',status_code=201)
def comment(reference:str,body:NoteBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=resolve(session,user,reference)
        identifier=activity(session,user,row,'Comment',body.text,{'when':'Just now','kind':'comment'})
        session.execute(text('UPDATE support_case SET first_response_at=COALESCE(first_response_at,now()) WHERE tenant_id=:tenant AND work_item_id=:work'),dict(tenant=user.tenant_id,work=row['id']))
    return {'ok':True,'id':identifier}


class CloseBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    resolution:str=Field(min_length=1,max_length=200000)
    resolutionCode:Literal['fixed','duplicate','wont_fix','no_action']='fixed'


@router.post('/{reference}/close')
def close(reference:str,body:CloseBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=resolve(session,user,reference)
        if row['status'] in ('closed','cancelled'):raise HTTPException(409,'Case is already closed or cancelled')
        params=dict(tenant=user.tenant_id,work=row['id'],resolution=body.resolution,code=body.resolutionCode)
        session.execute(text("UPDATE support_case SET status='closed',resolution=:resolution,resolution_code=:code,resolved_at=COALESCE(resolved_at,now()),closed_at=now() WHERE tenant_id=:tenant AND work_item_id=:work"),params)
        session.execute(text("UPDATE work_item SET state='closed_won',updated_at=now() WHERE tenant_id=:tenant AND id=:work"),params)
        activity(session,user,row,'Closed',body.resolution,{'when':'Just now','kind':'close','resolutionCode':body.resolutionCode})
        session.execute(text("""INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
            VALUES (:tenant,'user',:actor,'case_closed','support_case',:work,CAST(:context AS jsonb))"""),dict(**params,actor=user_party(session,user),context=json.dumps({'resolutionCode':body.resolutionCode})))
    emit_event(user.tenant_id,'case.closed',dict(caseId=str(row['id']),number=row['number'],subject=row['subject'],resolution=body.resolution,resolutionCode=body.resolutionCode,closedByName=user.name))
    return {'ok':True}


@router.post('/{reference}/reopen')
def reopen(reference:str,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=resolve(session,user,reference)
        if row['status'] not in ('closed','resolved'):raise HTTPException(409,'Only closed/resolved cases can be reopened')
        params=dict(tenant=user.tenant_id,work=row['id'])
        session.execute(text("UPDATE support_case SET status='in_progress',closed_at=NULL,resolved_at=NULL,reopen_count=reopen_count+1 WHERE tenant_id=:tenant AND work_item_id=:work"),params)
        session.execute(text("UPDATE work_item SET state='in_progress',updated_at=now() WHERE tenant_id=:tenant AND id=:work"),params)
        activity(session,user,row,'Reopened',f"Status: {LABEL[row['status']]} → In progress",{'when':'Just now','kind':'reopen'})
    return {'ok':True}
