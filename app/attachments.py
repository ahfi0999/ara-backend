from typing import Annotated, Literal
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import select, text
from .auth import Principal, authenticate, require_permission
from .direct_uploads import resolve_upload
from .models import Attachment, TrainingProgram, record
from .orm import unit_of_work
from .storage import upload_file, remove_stored_files

router = APIRouter(prefix='/api/lms/attachments', tags=['Attachments'],
    dependencies=[Depends(require_permission('update:training-programs'))])


@router.post('', status_code=201)
def create_attachment(title: Annotated[str, Form(min_length=1, max_length=255)],
        type: Annotated[Literal['resourceFile', 'projectFile', 'topicFile', 'trainingTaskFile'], Form()],
        attachment: Annotated[UploadFile | None, File()] = None, description: Annotated[str, Form(max_length=10000)] = '',
        trainingProgramId: Annotated[int | None, Form(gt=0)] = None, topicId: Annotated[int | None, Form(gt=0)] = None,
        attachmentTicket: Annotated[str, Form()] = '', principal: Principal = Depends(authenticate)):
    if type == 'trainingTaskFile':
        # Legacy endpoint never linked task files. Don't create orphan records.
        raise HTTPException(422, 'Use the training task submission workflow')
    url = None
    try:
        with unit_of_work() as db:
            if type == 'topicFile':
                if topicId is None:
                    raise HTTPException(422, 'Topic is required')
                topic = db.execute(text('SELECT "modulesId" FROM "Topic" WHERE id=:id FOR SHARE'), {'id': topicId}).first()
                if topic is None:
                    raise HTTPException(404, 'Topic not found')
            else:
                if trainingProgramId is None:
                    raise HTTPException(422, 'Training program is required')
                if db.scalar(select(TrainingProgram.id).where(TrainingProgram.id == trainingProgramId).with_for_update(read=True)) is None:
                    raise HTTPException(404, 'Training program not found')
            if attachmentTicket:
                url = resolve_upload(attachmentTicket, principal, 'attachment')
            elif attachment:
                attachment.file.seek(0, 2)
                size = attachment.file.tell()
                attachment.file.seek(0)
                if not 0 < size <= 100 * 1024 * 1024:
                    raise HTTPException(413, 'Attachment must be between 1 byte and 100 MB')
                url = upload_file(attachment.file, attachment.filename or title, attachment.content_type or 'application/octet-stream')
            else:
                raise HTTPException(422, 'Attachment is required')
            value = Attachment(title=title, description=description or None, file=url,
                topicId=topicId if type == 'topicFile' else None,
                resourceFilesTrainingProgramId=trainingProgramId if type == 'resourceFile' else None,
                projectFilesTrainingProgramId=trainingProgramId if type == 'projectFile' else None)
            db.add(value)
            db.flush()
            result = record(value)
        return result
    except Exception:
        if url:
            remove_stored_files([url])
        raise


@router.delete('/{attachment_id}')
def delete_attachment(attachment_id: int):
    with unit_of_work() as db:
        value = db.scalar(select(Attachment).where(Attachment.id == attachment_id).with_for_update())
        if value is None:
            raise HTTPException(404, 'Attachment not found')
        if db.execute(text('SELECT id FROM "TrainingTask" WHERE "attachmentId"=:id'), {'id': attachment_id}).first():
            raise HTTPException(409, 'This attachment belongs to a training task')
        url = value.file
        db.delete(value)
    remove_stored_files([url])
    return {'message': 'Attachment deleted'}
