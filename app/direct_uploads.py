"""Authorize browser-to-S3 uploads; never accept a caller-supplied storage URL."""
from time import time
from uuid import uuid4
from urllib.parse import quote
from typing import Annotated, Literal
import jwt
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from .auth import Principal, authenticate, require_permission
from .config import get_settings
from .storage import s3_client

router = APIRouter(prefix='/api/lms/utils', tags=['Files'])
Purpose = Literal['attachment', 'program-create', 'program-edit', 'profile', 'blob', 'crm-proof']
RULES = {
    'attachment': ('update:training-programs', 'private', 100 * 1024 * 1024),
    'program-create': ('create:training-programs', 'public', 10 * 1024 * 1024),
    'program-edit': ('update:training-programs', 'public', 10 * 1024 * 1024),
    'profile': (None, 'public', 10 * 1024 * 1024),
    'blob': ('utils:upload_files', 'public', 100 * 1024 * 1024),
    'crm-proof': ('admin:dashboards', 'private', 10 * 1024 * 1024),
}
IMAGES = {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}


class UploadRequest(BaseModel):
    purpose: Purpose
    filename: str = Field(min_length=1, max_length=200)
    size: int = Field(gt=0)
    contentType: str = Field(min_length=1, max_length=150)


def secret():
    value = get_settings().upload_ticket_secret
    if len(value) < 32:
        raise HTTPException(503, 'Direct uploads are not configured')
    return value


def check_permission(principal, purpose):
    permission = RULES[purpose][0]
    if purpose == 'attachment' and permission not in principal.permissions \
            and 'admin:dashboards' not in principal.permissions \
            and 'read:assigned-training' in principal.permissions:
        # Only trainers reach the database; everyone else is refused below without a lookup.
        # Trainers may upload course files too. The file is only linked to a course when
        # POST /attachments passes the per-course check in trainer_scope.course_editor.
        from .database import lms_connection
        from .trainer_scope import any_assignment
        with lms_connection() as db:
            if any_assignment(db, principal):
                return
    if permission:
        require_permission(permission)(principal)


@router.post('/upload-request')
def request_upload(body: UploadRequest, principal: Annotated[Principal, Depends(authenticate)]):
    check_permission(principal, body.purpose)
    _, access, maximum = RULES[body.purpose]
    if body.size > maximum:
        raise HTTPException(413, f'File must be {maximum // (1024 * 1024)} MB or smaller')
    if body.purpose in {'program-create', 'program-edit', 'profile'} and body.contentType not in IMAGES:
        raise HTTPException(422, 'Use a PNG, JPEG, WebP or GIF image')
    if body.purpose == 'crm-proof' and body.contentType not in {'image/jpeg', 'application/pdf'}:
        raise HTTPException(422, 'Proof of payment must be a JPG or PDF file')
    settings = get_settings()
    signing_secret = secret()
    if not settings.aws_s3_bucket or not settings.aws_region:
        raise HTTPException(503, 'File storage is not configured')
    name = body.filename.replace('/', '_').replace('\\', '_')
    key = f'{access}/{settings.mode}/{uuid4()}-UUIDv4-{name}'
    claims = {'sub': principal.subject, 'purpose': body.purpose, 'key': key,
        'size': body.size, 'mime': body.contentType, 'env': settings.mode,
        'bucket': settings.aws_s3_bucket, 'iat': int(time()), 'exp': int(time()) + 900,
        'aud': 'fiona-upload', 'iss': 'fiona-backend'}
    ticket = jwt.encode(claims, signing_secret, algorithm='HS256')
    try:
        upload = s3_client().generate_presigned_post(Bucket=settings.aws_s3_bucket, Key=key,
            Fields={'Content-Type': body.contentType},
            Conditions=[{'Content-Type': body.contentType}, ['content-length-range', body.size, body.size]],
            ExpiresIn=600)
    except Exception:
        raise HTTPException(503, 'File storage temporarily unavailable') from None
    return {'upload': upload, 'ticket': ticket}


def resolve_upload(ticket: str, principal: Principal, purpose: str) -> str:
    check_permission(principal, purpose)
    settings = get_settings()
    try:
        claims = jwt.decode(ticket, secret(), algorithms=['HS256'], audience='fiona-upload',
            issuer='fiona-backend', options={'require': ['exp', 'iat', 'sub', 'key', 'purpose', 'size', 'mime', 'env', 'bucket']})
        prefix = f'{RULES[purpose][1]}/{settings.mode}/'
        if (claims['sub'] != principal.subject or claims['purpose'] != purpose
            or claims['env'] != settings.mode or claims['bucket'] != settings.aws_s3_bucket
            or not claims['key'].startswith(prefix)):
            raise ValueError('Upload does not belong to this request')
    except (jwt.PyJWTError, ValueError, KeyError, TypeError):
        raise HTTPException(403, 'Invalid or expired upload permission') from None
    try:
        obj = s3_client().head_object(Bucket=settings.aws_s3_bucket, Key=claims['key'])
    except Exception:
        raise HTTPException(422, 'Upload has not completed; please upload the file again') from None
    if obj['ContentLength'] != claims['size'] or obj.get('ContentType') != claims['mime']:
        raise HTTPException(422, 'Uploaded file does not match the authorized file')
    return f'https://{settings.aws_s3_bucket}.s3.{settings.aws_region}.amazonaws.com/{quote(claims["key"], safe="/")}'
