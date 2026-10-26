"""Idempotent LMS enrollment; its receipt commits in the same LMS transaction.

Auth0 and CRM cannot participate in the LMS transaction. Retrying finds the same
identity by email and the durable receipt, then repairs CRM's display status.
"""
import json
import re
import secrets
from datetime import datetime, timezone
from urllib.parse import quote
from fastapi import HTTPException
from sqlalchemy import select, text
from .config import get_settings
from .identity_admin import management_get, management_list, management_write
from .models import Enrollment, TrainingProgram, User
from .crm_linking import link_enrollment
from .orm import unit_of_work
from .trainee_access import six_months
from .user_admin import roles_list, sync_role


def enroll_lead(lead, tenant, program_id, batch_id, principal):
    email = (lead.get('email') or '').strip().lower()
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise HTTPException(422, 'Add a valid email address before enrolling this lead')
    key = dict(tenant=tenant, lead=str(lead['id']))
    with unit_of_work() as db:
        db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,7210))'),
                   {'key': tenant + ':' + str(lead['id'])})
        receipt = db.execute(text('SELECT * FROM "LeadConversion" WHERE "tenantId"=:tenant AND "leadId"=:lead'), key).mappings().first()
        if receipt:
            if receipt['trainingProgramId'] != program_id or receipt['trainingBatchId'] != batch_id:
                raise HTTPException(409, 'This lead is already converted. Manage further enrollment changes from Trainees.')
            link_enrollment(db, db.get(Enrollment, receipt['enrollmentId']),
                            db.get(User, receipt['userId']), db.get(TrainingProgram, program_id), lead.get('phone'))
            return dict(receipt)
        # Same lock convention as existing CRM onboarding prevents duplicate accounts.
        db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:email,0))'), {'email': email})
        program = db.scalar(select(TrainingProgram).where(TrainingProgram.id == program_id).with_for_update())
        if not program or program.archived:
            raise HTTPException(409, 'Choose an available course')
        role = next((r for r in roles_list() if r['name'] == 'trainee'), None)
        if not role:
            raise HTTPException(503, 'Trainee role is not configured')
        matches = management_get('users-by-email', {'email': email})
        if len(matches) > 1:
            raise HTTPException(409, 'Multiple accounts use this email. Resolve them in Users & Roles first.')
        account = matches[0] if matches else None
        batch = db.execute(text('SELECT * FROM "TrainingBatch" WHERE id=:id FOR UPDATE'), {'id': batch_id}).mappings().first()
        if not batch or batch['trainingProgramId'] != program_id or batch['status'] not in ('UPCOMING', 'RUNNING'):
            raise HTTPException(409, 'Choose an upcoming or running batch for the selected course')
        seats = db.scalar(text('''SELECT count(*) FROM "Enrollment" WHERE "trainingBatchId"=:id
            AND status='ACTIVE' AND (CAST(:uid AS text) IS NULL OR "userId"<>:uid)'''),
            {'id': batch_id, 'uid': account.get('user_id') if account else None})
        if seats >= batch['capacity']:
            raise HTTPException(409, 'The selected batch is full')
        if not account:
            try:
                account = management_write('POST', 'users', {
                    'email': email, 'name': lead['name'], 'email_verified': False,
                    'connection': get_settings().auth0_db_connection_name,
                    'password': secrets.token_urlsafe(32) + 'Aa1!',
                    'user_metadata': {'phoneNumber': lead.get('phone') or ''}})
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                matches = management_get('users-by-email', {'email': email})
                if len(matches) != 1:
                    raise HTTPException(409, 'Account creation conflicted. Check Users & Roles and retry.') from None
                account = matches[0]
        uid = account.get('user_id')
        if not uid or account.get('blocked'):
            raise HTTPException(409, 'The existing account is missing or blocked')
        path = 'users/' + quote(uid, safe='') + '/roles'
        current = management_list(path)
        if any(r.get('name') in ('admin', 'administrator', 'trainer', 'reporter') for r in current):
            raise HTTPException(409, 'This email belongs to a staff account. Use a trainee email.')
        enrollment = db.scalar(select(Enrollment).where(Enrollment.userId == uid, Enrollment.trainingProgramId == program_id))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if enrollment:
            if enrollment.status not in ('ACTIVE', 'COMPLETED') or (enrollment.expiresAt and enrollment.expiresAt <= now):
                raise HTTPException(409, 'Existing enrollment is inactive. Manage access from Trainees first.')
            if enrollment.trainingBatchId != batch_id:
                raise HTTPException(409, 'An enrollment already exists in another batch. Select its current batch.')
        if not any(r['id'] == role['id'] for r in current):
            management_write('POST', path, {'roles': [role['id']]})
        sync_role(db, uid, {'name': account.get('name') or lead['name'], 'email': email}, 'trainee')
        if not enrollment:
            enrollment = Enrollment(userId=uid, trainingProgramId=program_id, trainingBatchId=batch_id,
                                    enrolledBy=principal.subject, expiresAt=six_months(now))
            db.add(enrollment)
            db.flush()
        if uid not in (program.users or []):
            program.users = [*(program.users or []), uid]
        link_enrollment(db, enrollment, db.get(User, uid), program, lead.get('phone'))
        snapshot = {k: lead.get(k) for k in ('name', 'email', 'phone', 'source', 'program', 'number')}
        result = db.execute(text('''INSERT INTO "LeadConversion"
            ("tenantId","leadId","userId","enrollmentId","trainingProgramId","trainingBatchId","actorId",snapshot)
            VALUES (:tenant,:lead,:uid,:enrollment,:program,:batch,:actor,CAST(:snapshot AS jsonb)) RETURNING *'''),
            dict(**key, uid=uid, enrollment=enrollment.id, program=program_id, batch=batch_id,
                 actor=principal.subject, snapshot=json.dumps(snapshot))).mappings().one()
        return dict(result)
