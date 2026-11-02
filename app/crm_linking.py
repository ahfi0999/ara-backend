"""Link an LMS enrollment to its fee record without resetting financial data."""
from fastapi import HTTPException
from sqlalchemy import select, func, text
from .models import CRM


def link_enrollment(db, enrollment, user, program, phone=None):
    if enrollment is None or user is None or program is None:
        raise HTTPException(409, 'The converted enrollment is missing. Check the trainee record.')
    # Serialize with the existing CRM enrollment importer.
    db.execute(text('SELECT pg_advisory_xact_lock(70819002)'))
    db.flush()
    rows = db.scalars(select(CRM).where(
        CRM.trainingProgramId == program.id,
        func.lower(CRM.email) == user.email.strip().lower(),
    ).with_for_update()).all()
    linked = [row for row in rows if row.enrollmentId == enrollment.id and row.userId == user.id]
    if len(linked) == 1:
        return linked[0]
    if len(rows) > 1 or any(
        (row.userId and row.userId != user.id) or
        (row.enrollmentId and row.enrollmentId != enrollment.id) for row in rows
    ):
        raise HTTPException(409, 'Conflicting CRM records exist for this trainee and course. Resolve them before converting.')
    if rows:
        value = rows[0]
        value.userId, value.enrollmentId = user.id, enrollment.id
        if value.status == 'LEAD':
            value.status = 'ENROLLED'
        if phone and value.phoneNumber == 'Not provided':
            value.phoneNumber = phone
        return value
    parts = (user.name or user.email.split('@')[0]).strip().split()
    value = CRM(userId=user.id, enrollmentId=enrollment.id,
        firstName=parts[0] if parts else 'Trainee', lastName=' '.join(parts[1:]) or 'Unknown',
        phoneNumber=phone or 'Not provided', email=user.email,
        totalFee=0, paid=0, due=0, trainingProgramId=program.id,
        assignedTrainer='Unassigned',
        status='COMPLETED' if enrollment.status == 'COMPLETED' else 'DROPPED' if enrollment.status in ('CANCELLED', 'EXPIRED') else 'ACTIVE',
        notes=f'Imported from {program.title} enrollment; fee details pending')
    db.add(value)
    db.flush()
    return value
