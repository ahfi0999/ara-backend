"""Lead calendar tasks with atomic completion history and tenant-scoped assignees."""
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import find_lead, activity
from .views import user_party

router = APIRouter(prefix='/api/lead-management/tasks', tags=['Lead Management tasks'])
SELECT = Path(__file__).with_name('task_select.sql').read_text(encoding='utf-8')
Kind = Literal['follow_up','call','demo','campus_visit','trainer_talk','enrollment','re_engage','task']
Status = Literal['open','done','cancelled']
LABELS = {'follow_up':'Follow-up','call':'Call','demo':'Demo','campus_visit':'Campus visit',
          'trainer_talk':'Trainer talk','enrollment':'Enrollment','re_engage':'Re-engage','task':'Task'}


class TaskPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    kind: Kind | None = None
    title: str | None = Field(default=None,min_length=1,max_length=2000)
    notes: str | None = Field(default=None,max_length=200000)
    dueAt: datetime | None = None
    allDay: StrictBool | None = None
    durationMin: int | None = Field(default=None,ge=1,le=1440)
    status: Status | None = None
    assigneeId: UUID | None = None

    @field_validator('dueAt')
    @classmethod
    def utc_timestamp(cls,value):
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value

    @model_validator(mode='after')
    def required_if_present(self):
        for field in ('kind','title','dueAt','allDay','status'):
            if field in self.model_fields_set and getattr(self,field) is None:
                raise ValueError(field+' cannot be null')
        return self


class TaskCreate(TaskPatch):
    lead: str = Field(min_length=1,max_length=100,validation_alias=AliasChoices('lead','leadId','leadNumber'))
    title: str = Field(min_length=1,max_length=2000)
    dueAt: datetime
    kind: Kind = 'follow_up'
    allDay: StrictBool = False
    status: Literal['open'] = 'open'


def assignee_party(session,user,identifier):
    party = session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:id'),{'tenant':user.tenant_id,'id':identifier})
    if not party:
        raise HTTPException(404,'Assignee not found')
    return party


def task_result(session,user,task_id):
    row = session.execute(text(SELECT+' WHERE t.tenant_id=:tenant AND t.id=:id'),{'tenant':user.tenant_id,'id':task_id}).mappings().first()
    if not row:
        raise HTTPException(404,'Task not found')
    return dict(row)


@router.get('')
def list_tasks(user: LeadAdmin, from_date: date | None = Query(default=None,alias='from'),
               to: date | None = None, lead: str | None = None, status: Status | None = None,
               kind: Kind | None = None, assignee: UUID | None = None):
    if from_date and to and from_date>to:
        raise HTTPException(422,'Invalid date range')
    with tenant_session(user.tenant_id) as session:
        conditions=['t.tenant_id=:tenant'];params={'tenant':user.tenant_id}
        if from_date:
            conditions.append('t.due_at>=:from_date');params['from_date']=from_date
        if to:
            conditions.append("t.due_at<(CAST(:to_date AS date)+INTERVAL '1 day')");params['to_date']=to
        if lead:
            params['work']=find_lead(session,user,lead)['id'];conditions.append('t.work_item_id=:work')
        for key,value in [('status',status),('kind',kind)]:
            if value:
                conditions.append(f't.{key}=:{key}');params[key]=value
        if assignee:
            params['assignee']=session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:id'),{'tenant':user.tenant_id,'id':assignee})
            conditions.append('t.assignee_party_id=:assignee')
        return {'tasks':[dict(row) for row in session.execute(text(SELECT+' WHERE '+' AND '.join(conditions)+' ORDER BY t.due_at ASC'),params).mappings()]}


@router.post('',status_code=201)
def create_task(body:TaskCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lead=find_lead(session,user,body.lead)
        actor=user_party(session,user)
        assignee=assignee_party(session,user,body.assigneeId) if body.assigneeId else session.scalar(text('SELECT advisor_id FROM lead WHERE tenant_id=:tenant AND work_item_id=:work'),{'tenant':user.tenant_id,'work':lead['id']}) or actor
        task_id=session.scalar(text('''INSERT INTO lead_task(tenant_id,work_item_id,kind,title,notes,due_at,all_day,duration_min,assignee_party_id,created_by_party_id)
            VALUES (:tenant,:work,:kind,:title,:notes,:due,:all_day,:duration,:assignee,:actor) RETURNING id'''),
            {'tenant':user.tenant_id,'work':lead['id'],'kind':body.kind,'title':body.title,'notes':body.notes or None,
             'due':body.dueAt,'all_day':body.allDay,'duration':body.durationMin,'assignee':assignee,'actor':actor})
        activity(session,user,lead,LABELS[body.kind]+' scheduled',body.title,
                 {'kind':'task','taskKind':body.kind,'taskId':str(task_id),'scheduledAt':body.dueAt.isoformat(),'byUserId':user.user_id})
        return {'ok':True,'task':task_result(session,user,task_id)}


@router.patch('/{task_id}')
def edit_task(task_id:UUID,body:TaskPatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={'tenant':user.tenant_id,'id':task_id}
        before=session.execute(text('''SELECT t.status,t.title,t.kind,t.work_item_id,wi.party_id FROM lead_task t
            JOIN work_item wi ON wi.id=t.work_item_id WHERE t.tenant_id=:tenant AND t.id=:id FOR UPDATE OF t'''),params).mappings().first()
        if not before:
            raise HTTPException(404,'Task not found')
        columns={'kind':'kind','title':'title','notes':'notes','dueAt':'due_at','allDay':'all_day','durationMin':'duration_min','status':'status'}
        values=body.model_dump(exclude_unset=True)
        changes={column:values[key] for key,column in columns.items() if key in values}
        if 'assigneeId' in values:
            changes['assignee_party_id']=assignee_party(session,user,body.assigneeId) if body.assigneeId else None
        assignments=['updated_at=NOW()']+[f'{column}=:set_{column}' for column in changes]
        if body.status=='done':
            assignments.append('completed_at=COALESCE(completed_at,NOW())')
        elif body.status in ('open','cancelled'):
            assignments.append('completed_at=NULL')
        session.execute(text('UPDATE lead_task SET '+','.join(assignments)+' WHERE tenant_id=:tenant AND id=:id'),
                        {**params,**{'set_'+key:value for key,value in changes.items()}})
        if body.status=='done' and before['status']!='done':
            activity(session,user,{'id':before['work_item_id'],'party_id':before['party_id']},LABELS[before['kind']]+' completed',before['title'],
                     {'kind':'task_done','taskKind':before['kind'],'taskId':str(task_id),'byUserId':user.user_id})
        return {'ok':True,'task':task_result(session,user,task_id)}


@router.delete('/{task_id}')
def delete_task(task_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        if not session.scalar(text('DELETE FROM lead_task WHERE tenant_id=:tenant AND id=:id RETURNING id'),{'tenant':user.tenant_id,'id':task_id}):
            raise HTTPException(404,'Task not found')
    return {'ok':True}
