"""Private in-app calendar events; only organizers mutate event details/invitees."""
from datetime import date, datetime, timezone
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .tasks import assignee_party

router=APIRouter(prefix='/api/lead-management/events',tags=['Lead Management calendar events'])
FIELDS='''e.id,e.title,e.description,e.location,e.start_at AS "startAt",e.end_at AS "endAt",e.all_day AS "allDay",
          u.id AS "organizerId",u.name AS "organizerName"'''


class EventPatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    title:str|None=Field(default=None,min_length=1,max_length=2000)
    description:str|None=Field(default=None,max_length=200000)
    location:str|None=Field(default=None,max_length=4000)
    startAt:datetime|None=None
    endAt:datetime|None=None
    allDay:StrictBool|None=None

    @field_validator('startAt','endAt')
    @classmethod
    def utc(cls,value):
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value

    @model_validator(mode='after')
    def validate_values(self):
        for field in ('title','startAt','endAt','allDay'):
            if field in self.model_fields_set and getattr(self,field) is None:
                raise ValueError(field+' cannot be null')
        if self.startAt and self.endAt and self.endAt<=self.startAt:
            raise ValueError('End must be after start')
        return self


class EventCreate(EventPatch):
    title:str=Field(min_length=1,max_length=2000)
    startAt:datetime
    endAt:datetime
    allDay:StrictBool=False
    inviteeIds:list[UUID]=Field(default_factory=list,max_length=500)


class Invitees(BaseModel):
    model_config=ConfigDict(extra='forbid')
    userIds:list[UUID]=Field(max_length=500)


class ResponseBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    rsvp:Literal['accepted','declined','tentative']


def own_event(session,user,event_id):
    row=session.execute(text('SELECT * FROM calendar_event WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),{'tenant':user.tenant_id,'id':event_id}).mappings().first()
    if not row:
        raise HTTPException(404,'Event not found')
    if str(row['organizer_id'])!=str(user_party(session,user)):
        raise HTTPException(403,'Only organizer can edit')
    return row


def invite_parties(session,user,ids):
    return {str(assignee_party(session,user,identifier)) for identifier in ids}


@router.get('')
def list_events(user:LeadAdmin,from_date:date|None=Query(default=None,alias='from'),to:date|None=None):
    if from_date and to and to<from_date:
        raise HTTPException(422,'Invalid date range')
    with tenant_session(user.tenant_id) as session:
        params={'tenant':user.tenant_id,'party':user_party(session,user)}
        filters=''
        if from_date:
            filters+=' AND e.end_at>CAST(:from_date AS date)';params['from_date']=from_date
        if to:
            filters+=" AND e.start_at<(CAST(:to_date AS date)+INTERVAL '1 day')";params['to_date']=to
        rows=session.execute(text(f'''SELECT {FIELDS},u.email AS "organizerEmail",(e.organizer_id=:party) AS "isOrganizer",
            i.rsvp,i.responded_at AS "respondedAt" FROM calendar_event e
            LEFT JOIN calendar_invitee i ON i.event_id=e.id AND i.user_id=:party
            LEFT JOIN app_user u ON u.party_id=e.organizer_id
            WHERE e.tenant_id=:tenant AND (e.organizer_id=:party OR i.user_id=:party){filters} ORDER BY e.start_at'''),params).mappings()
        return {'events':[dict(row) for row in rows]}


@router.get('/{event_id}')
def get_event(event_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={'tenant':user.tenant_id,'id':event_id,'party':user_party(session,user)}
        row=session.execute(text(f'''SELECT {FIELDS} FROM calendar_event e LEFT JOIN app_user u ON u.party_id=e.organizer_id
            WHERE e.tenant_id=:tenant AND e.id=:id AND (e.organizer_id=:party OR EXISTS
            (SELECT 1 FROM calendar_invitee i WHERE i.event_id=e.id AND i.user_id=:party))'''),params).mappings().first()
        if not row:
            raise HTTPException(404,'Event not found')
        invitees=session.execute(text('''SELECT i.id,u.id AS "userId",i.rsvp,i.responded_at AS "respondedAt",u.name,u.email
            FROM calendar_invitee i JOIN app_user u ON u.party_id=i.user_id
            WHERE i.event_id=:id AND u.tenant_id=:tenant ORDER BY u.name'''),params).mappings()
        return {'event':dict(row),'invitees':[dict(invitee) for invitee in invitees]}


@router.post('',status_code=201)
def create_event(body:EventCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        invitees=invite_parties(session,user,body.inviteeIds)
        params={'tenant':user.tenant_id,'party':party,'title':body.title,'description':body.description or None,
                'location':body.location or None,'start':body.startAt,'end':body.endAt,'all_day':body.allDay}
        event_id=session.scalar(text('''INSERT INTO calendar_event(tenant_id,organizer_id,title,description,location,start_at,end_at,all_day)
            VALUES (:tenant,:party,:title,:description,:location,:start,:end,:all_day) RETURNING id'''),params)
        session.execute(text("INSERT INTO calendar_invitee(event_id,user_id,rsvp,responded_at) VALUES (:id,:party,'accepted',NOW())"),{'id':event_id,'party':party})
        for invitee in invitees-{str(party)}:
            session.execute(text("INSERT INTO calendar_invitee(event_id,user_id,rsvp) VALUES (:id,:party,'pending') ON CONFLICT DO NOTHING"),{'id':event_id,'party':invitee})
        return {'id':event_id}


@router.patch('/{event_id}')
def edit_event(event_id:UUID,body:EventPatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        previous=own_event(session,user,event_id)
        if (body.endAt or previous['end_at'])<=(body.startAt or previous['start_at']):
            raise HTTPException(422,'End must be after start')
        columns={'title':'title','description':'description','location':'location','startAt':'start_at','endAt':'end_at','allDay':'all_day'}
        changes={columns[key]:value for key,value in body.model_dump(exclude_unset=True).items() if value is not None}
        if changes:
            session.execute(text('UPDATE calendar_event SET '+','.join(f'{key}=:set_{key}' for key in changes)+' WHERE tenant_id=:tenant AND id=:id'),
                            {'tenant':user.tenant_id,'id':event_id,**{'set_'+key:value for key,value in changes.items()}})
    return {'ok':True}


@router.delete('/{event_id}')
def delete_event(event_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        own_event(session,user,event_id)
        session.execute(text('DELETE FROM calendar_invitee WHERE event_id=:id'),{'id':event_id})
        session.execute(text('DELETE FROM calendar_event WHERE tenant_id=:tenant AND id=:id'),{'tenant':user.tenant_id,'id':event_id})
    return {'ok':True}


@router.post('/{event_id}/invitees')
def set_invitees(event_id:UUID,body:Invitees,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        event=own_event(session,user,event_id)
        parties=invite_parties(session,user,body.userIds)
        organizer=event['organizer_id']
        session.execute(text('DELETE FROM calendar_invitee WHERE event_id=:id AND user_id<>:organizer'),{'id':event_id,'organizer':organizer})
        for party in parties-{str(organizer)}:
            session.execute(text("INSERT INTO calendar_invitee(event_id,user_id,rsvp) VALUES (:id,:party,'pending') ON CONFLICT DO NOTHING"),{'id':event_id,'party':party})
    return {'ok':True}


@router.post('/{event_id}/respond')
def respond(event_id:UUID,body:ResponseBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        result=session.scalar(text('''UPDATE calendar_invitee SET rsvp=:rsvp,responded_at=NOW()
            WHERE event_id=:id AND user_id=:party AND EXISTS
            (SELECT 1 FROM calendar_event e WHERE e.id=:id AND e.tenant_id=:tenant) RETURNING id'''),
            {'rsvp':body.rsvp,'id':event_id,'party':user_party(session,user),'tenant':user.tenant_id})
        if not result:
            raise HTTPException(404,'You are not invited to this event')
    return {'ok':True}
