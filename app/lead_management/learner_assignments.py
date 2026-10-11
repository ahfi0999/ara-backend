"""Learner course/batch assignments with prerequisite checks and atomic history."""
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import activity

router=APIRouter(prefix='/api/lead-management/learners',tags=['Lead Management learner assignments'])


class CoursesBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    courseId:UUID|None=None
    courseIds:list[UUID]|None=Field(default=None,max_length=500)

    @model_validator(mode='after')
    def required_courses(self):
        if not (self.courseIds if self.courseIds is not None else self.courseId):
            raise ValueError('courseId or courseIds required')
        return self


class BatchBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    cohortId:UUID


class AssignmentStatus(BaseModel):
    model_config=ConfigDict(extra='forbid')
    status:Literal['active','completed','dropped','deferred']


def lock_party(session,user,party_id,*,learner=False):
    params={'tenant':user.tenant_id,'party':party_id}
    if not session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),params):
        raise HTTPException(404,'Learner not found')
    if learner and not session.scalar(text("SELECT 1 FROM party_role WHERE tenant_id=:tenant AND party_id=:party AND role='learner' AND valid_to IS NULL LIMIT 1"),params):
        raise HTTPException(404,'Not a learner')
    return params


def log(session,user,party_id,verb,detail,payload):
    activity(session,user,{'id':None,'party_id':party_id},verb,detail,{'when':'Just now','quote':None,**payload})


@router.post('/{party_id}/courses')
def assign_courses(party_id:UUID,body:CoursesBody,user:LeadAdmin):
    ids=body.courseIds if body.courseIds is not None else [body.courseId]
    with tenant_session(user.tenant_id) as session:
        params=lock_party(session,user,party_id,learner=True)
        enrolment=session.scalar(text("SELECT id FROM enrolment WHERE tenant_id=:tenant AND party_id=:party AND status='active' ORDER BY created_at DESC LIMIT 1"),params)
        if not enrolment:
            raise HTTPException(409,'Learner has no active program enrolment')
        outcomes=[]
        for course_id in ids:
            values={**params,'course':course_id,'enrolment':enrolment}
            course=session.execute(text('SELECT name,enabled FROM course WHERE tenant_id=:tenant AND id=:course'),values).mappings().first()
            error='course not found' if not course else 'course inactive' if not course['enabled'] else None
            if not error and session.scalar(text('SELECT id FROM course_assignment WHERE tenant_id=:tenant AND party_id=:party AND course_id=:course LIMIT 1'),values):
                error='already assigned'
            if error:
                outcomes.append({'courseId':str(course_id),'ok':False,'error':error})
                continue
            identifier=session.scalar(text("INSERT INTO course_assignment(tenant_id,enrolment_id,party_id,course_id,status) VALUES (:tenant,:enrolment,:party,:course,'active') RETURNING id"),values)
            outcomes.append({'courseId':str(course_id),'ok':True,'courseAssignmentId':str(identifier),'courseName':course['name']})
        added=[row for row in outcomes if row['ok']]
        if added:
            detail='Assigned course: '+added[0]['courseName'] if len(added)==1 else f"Assigned {len(added)} courses: "+', '.join(row['courseName'] for row in added)
            log(session,user,party_id,'Course assigned',detail,{'courseIds':[row['courseId'] for row in added]})
    return JSONResponse({'ok':bool(added),'added':len(added),'skipped':len(outcomes)-len(added),'outcomes':outcomes},status_code=201 if added else 409)


@router.post('/{party_id}/batches',status_code=201)
def assign_batch(party_id:UUID,body:BatchBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={**lock_party(session,user,party_id,learner=True),'cohort':body.cohortId}
        cohort=session.execute(text('''SELECT c.name,c.enabled,c.course_id,co.name AS course_name FROM cohort c
            LEFT JOIN course co ON co.id=c.course_id WHERE c.tenant_id=:tenant AND c.id=:cohort'''),params).mappings().first()
        if not cohort:
            raise HTTPException(404,'Batch not found')
        if not cohort['enabled']:
            raise HTTPException(409,'Batch is inactive')
        if not cohort['course_id']:
            raise HTTPException(409,'Batch is not attached to a course')
        course=session.execute(text('SELECT id,enrolment_id FROM course_assignment WHERE tenant_id=:tenant AND party_id=:party AND course_id=:course LIMIT 1'),
                               {**params,'course':cohort['course_id']}).mappings().first()
        if not course:
            return JSONResponse({'detail':f'Learner is not assigned to the course "{cohort["course_name"] or "this course"}". Add the course first, then assign a batch.',
                                 'code':'course_not_assigned'},status_code=409)
        if session.scalar(text('SELECT id FROM batch_assignment WHERE tenant_id=:tenant AND party_id=:party AND cohort_id=:cohort LIMIT 1'),params):
            raise HTTPException(409,'Already assigned to this batch')
        identifier=session.scalar(text("INSERT INTO batch_assignment(tenant_id,enrolment_id,course_assignment_id,party_id,cohort_id,status) VALUES (:tenant,:enrolment,:assignment,:party,:cohort,'active') RETURNING id"),
                                  {**params,'enrolment':course['enrolment_id'],'assignment':course['id']})
        log(session,user,party_id,'Batch assigned',f"Assigned to {cohort['name']} (course: {cohort['course_name']}).",{'cohortId':str(body.cohortId),'courseId':str(cohort['course_id'])})
    return {'ok':True,'assignmentId':identifier}


def set_status(session,user,party_id,assignment_id,body,table):
    params={**lock_party(session,user,party_id),'id':assignment_id,'status':body.status}
    row=session.execute(text(f'UPDATE {table} SET status=:status WHERE tenant_id=:tenant AND id=:id AND party_id=:party RETURNING id,status'),params).mappings().first()
    if not row:
        raise HTTPException(404,'Assignment not found')
    return dict(row)


@router.patch('/{party_id}/courses/{assignment_id}')
def course_status(party_id:UUID,assignment_id:UUID,body:AssignmentStatus,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'ok':True,'courseAssignment':set_status(session,user,party_id,assignment_id,body,'course_assignment')}


@router.patch('/{party_id}/batches/{assignment_id}')
def batch_status(party_id:UUID,assignment_id:UUID,body:AssignmentStatus,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'ok':True,'assignment':set_status(session,user,party_id,assignment_id,body,'batch_assignment')}


@router.delete('/{party_id}/courses/{assignment_id}')
def remove_course(party_id:UUID,assignment_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={**lock_party(session,user,party_id),'id':assignment_id}
        name=session.scalar(text('''SELECT co.name FROM course_assignment ca JOIN course co ON co.id=ca.course_id
            WHERE ca.tenant_id=:tenant AND ca.id=:id AND ca.party_id=:party FOR UPDATE OF ca'''),params)
        if name is None:
            raise HTTPException(404,'Course assignment not found')
        removed=session.execute(text('DELETE FROM batch_assignment WHERE tenant_id=:tenant AND course_assignment_id=:id AND party_id=:party RETURNING id'),params).all()
        session.execute(text('DELETE FROM course_assignment WHERE tenant_id=:tenant AND id=:id AND party_id=:party'),params)
        suffix=f" (also dropped {len(removed)} batch assignment{'s' if len(removed)!=1 else ''})" if removed else ''
        log(session,user,party_id,'Course removed',f'Unassigned course: {name}{suffix}',{'courseAssignmentId':str(assignment_id)})
    return {'ok':True,'courseName':name,'removedBatches':len(removed)}


@router.delete('/{party_id}/batches/{assignment_id}')
def remove_batch(party_id:UUID,assignment_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={**lock_party(session,user,party_id),'id':assignment_id}
        row=session.execute(text('''SELECT c.name AS cohort_name,co.name AS course_name FROM batch_assignment ba
            JOIN cohort c ON c.id=ba.cohort_id LEFT JOIN course co ON co.id=c.course_id
            WHERE ba.tenant_id=:tenant AND ba.id=:id AND ba.party_id=:party FOR UPDATE OF ba'''),params).mappings().first()
        if not row:
            raise HTTPException(404,'Assignment not found')
        session.execute(text('DELETE FROM batch_assignment WHERE tenant_id=:tenant AND id=:id AND party_id=:party'),params)
        detail=f"Unassigned batch: {row['cohort_name']}"+(f" (course: {row['course_name']})" if row['course_name'] else '')
        log(session,user,party_id,'Batch removed',detail,{'batchAssignmentId':str(assignment_id)})
    return {'ok':True,'cohortName':row['cohort_name']}
