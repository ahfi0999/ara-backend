from typing import Annotated
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, HttpUrl, field_validator
from sqlalchemy import select, update, func
from .auth import Principal, authenticate, require_permission
from .direct_uploads import resolve_upload
from .models import TrainingProgram, record
from .orm import unit_of_work
from .storage import upload_file, remove_stored_files

router = APIRouter(prefix='/api/lms/training-programs', tags=['Training programs'])


class ProgramFields(BaseModel):
    title: str = Field(min_length=1, max_length=1000)
    description: str = Field(min_length=1, max_length=100000)
    liveLink: HttpUrl | None = None
    contentLink: str | None = Field(default=None, max_length=2000)

    @field_validator('title', 'description')
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError('Must not be blank')
        return value


def fields(title: Annotated[str, Form(min_length=1, max_length=1000)],
           description: Annotated[str, Form(min_length=1, max_length=100000)],
           liveLink: Annotated[str, Form()] = '', contentLink: Annotated[str, Form()] = ''):
    from pydantic import ValidationError
    try:
        return ProgramFields(title=title, description=description, liveLink=liveLink or None, contentLink=contentLink)
    except ValidationError:
        raise HTTPException(422, 'Provide a title, description and valid HTTP(S) live link') from None


def upload_picture(picture: UploadFile) -> str:
    if picture.content_type not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}:
        raise HTTPException(422, 'Use a PNG, JPEG, WebP or GIF image')
    picture.file.seek(0, 2)
    size = picture.file.tell()
    picture.file.seek(0)
    if not 0 < size <= 10 * 1024 * 1024:
        raise HTTPException(413, 'Image must be between 1 byte and 10 MB')
    return upload_file(picture.file, picture.filename or 'course', picture.content_type, 'public')


@router.post('', status_code=201, dependencies=[Depends(require_permission('create:training-programs'))])
def create_program(body: Annotated[ProgramFields, Depends(fields)], picture: Annotated[UploadFile | None, File()] = None,
        pictureTicket: Annotated[str, Form()] = '', principal: Principal = Depends(authenticate)):
    if not pictureTicket and not picture:
        raise HTTPException(422, 'Picture is required')
    picture_url = resolve_upload(pictureTicket, principal, 'program-create') if pictureTicket else upload_picture(picture)
    try:
        with unit_of_work() as db:
            value = TrainingProgram(title=body.title, description=body.description, picture=picture_url,
                liveLink=str(body.liveLink) if body.liveLink else None, contentLink=body.contentLink)
            db.add(value)
            db.flush()
            result = record(value)
        return result
    except Exception:
        remove_stored_files([picture_url])
        raise


@router.put('/{program_id}', dependencies=[Depends(require_permission('update:training-programs'))])
def edit_program(program_id: int, body: Annotated[ProgramFields, Depends(fields)],
                 picture: Annotated[UploadFile | None, File()] = None,
                 pictureTicket: Annotated[str, Form()] = '', principal: Principal = Depends(authenticate)):
    new_picture = None
    old_picture = None
    try:
        with unit_of_work() as db:
            value = db.scalar(select(TrainingProgram).where(TrainingProgram.id == program_id).with_for_update())
            if value is None:
                raise HTTPException(404, 'Training program not found')
            if picture or pictureTicket:
                new_picture = resolve_upload(pictureTicket, principal, 'program-edit') if pictureTicket else upload_picture(picture)
                old_picture = value.picture
                value.picture = new_picture
            value.title = body.title
            value.description = body.description
            value.liveLink = str(body.liveLink) if body.liveLink else None
            if body.contentLink is not None:
                value.contentLink = body.contentLink
            db.flush()
            result = record(value)
        # Do not destroy the old image until the replacement has committed.
        if old_picture:
            remove_stored_files([old_picture])
        return result
    except Exception:
        if new_picture:
            remove_stored_files([new_picture])
        raise


@router.delete('/{program_id}', dependencies=[Depends(require_permission('update:training-programs'))])
def archive_program(program_id: int):
    with unit_of_work() as db:
        result = db.scalar(update(TrainingProgram).where(TrainingProgram.id == program_id)
            .values(archived=True, updatedAt=func.now()).returning(TrainingProgram.id))
        if result is None:
            raise HTTPException(404, 'Training program not found')
    return {'message': 'Training Program archived'}
