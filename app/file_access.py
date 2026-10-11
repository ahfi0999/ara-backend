from typing import Annotated
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from .direct_uploads import resolve_upload
from fastapi.responses import PlainTextResponse
from .auth import Principal, authenticate, require_permission
from .config import get_settings
from .database import lms_connection
from .program_content import can_read_program
from .storage import managed_key, s3_client, upload_file

router = APIRouter(prefix='/api/lms/utils', tags=['Files'])


def allowed_file(db, principal, url):
    rows = db.execute('''SELECT a."projectFilesTrainingProgramId" AS project,a."resourceFilesTrainingProgramId" AS resource,
        m."trainingProgramId" AS topic,t."trainingProgramId" AS task,t."user" AS owner
        FROM "Attachment" a LEFT JOIN "Topic" tp ON tp.id=a."topicId" LEFT JOIN "Module" m ON m.id=tp."modulesId"
        LEFT JOIN "TrainingTask" t ON t."attachmentId"=a.id WHERE a.file=%s''', (url,)).fetchall()
    for row in rows:
        if row['owner'] and row['owner'] != principal.subject:
            if 'read:assigned-progress' not in principal.permissions:
                continue
            if not db.execute('''SELECT 1 FROM "Enrollment" e JOIN "TrainerProfile" t ON t."userId"=%s AND t.active
                WHERE e."userId"=%s AND e."trainingProgramId"=%s AND e.status!='CANCELLED' AND (
                    EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a WHERE a."trainerId"=t."userId" AND a."trainingProgramId"=e."trainingProgramId")
                    OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a WHERE a."trainerId"=t."userId" AND a."trainingBatchId"=e."trainingBatchId"))''',
                (principal.subject, row['owner'], row['task'])).fetchone():
                continue
        if any(can_read_program(db, principal, row[key]) for key in ('project','resource','topic','task') if row[key]):
            return True
    programs = db.execute('SELECT id FROM "TrainingProgram" WHERE %s=ANY("resumeFiles")', (url,)).fetchall()
    return any(can_read_program(db, principal, p['id']) for p in programs)


@router.get('/get-file-access-url', response_class=PlainTextResponse)
def file_url(fileUrl: str, principal: Annotated[Principal, Depends(authenticate)]):
    try:
        key = managed_key(fileUrl)
    except ValueError:
        key = None
    if not key:
        raise HTTPException(400, 'Invalid storage URL')
    if 'admin:dashboards' not in principal.permissions:
        with lms_connection() as db:
            if not allowed_file(db, principal, fileUrl):
                raise HTTPException(403, 'You do not have access to this file')
    try:
        return s3_client().generate_presigned_url('get_object', Params={'Bucket': get_settings().aws_s3_bucket, 'Key': key}, ExpiresIn=3600)
    except Exception:
        raise HTTPException(503, 'File storage temporarily unavailable') from None


@router.post('/upload-blob', status_code=201, dependencies=[Depends(require_permission('utils:upload_files'))])
def upload_blob(attachment: Annotated[UploadFile | None, File()] = None,
        attachmentTicket: Annotated[str, Form()] = '', principal: Principal = Depends(authenticate)):
    if attachmentTicket:
        return {'url': resolve_upload(attachmentTicket, principal, 'blob')}
    if not attachment:
        raise HTTPException(422, 'Attachment is required')
    attachment.file.seek(0, 2)
    size = attachment.file.tell()
    attachment.file.seek(0)
    if not 0 < size <= 100 * 1024 * 1024:
        raise HTTPException(413, 'File must be between 1 byte and 100 MB')
    return {'url': upload_file(attachment.file, attachment.filename or 'file', attachment.content_type or 'application/octet-stream', 'public')}
