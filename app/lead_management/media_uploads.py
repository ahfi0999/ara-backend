"""Authorize direct uploads and persist verified storage metadata."""
import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text

from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .inbox_reads import parameters
from .media_library import FIELDS,ASSET_VISIBLE,lock,require_folder,name_taken
from . import blob_provider as blob

router=APIRouter(prefix='/api/lead-management/media',tags=['Lead Management media'])


class TokenPayload(BaseModel):
    pathname:str=Field(min_length=1,max_length=400)
    clientPayload:str|None=Field(default=None,max_length=4000)
    multipart:bool=False


class TokenRequest(BaseModel):
    type:Literal['blob.generate-client-token']
    payload:TokenPayload


class UploadExtras(BaseModel):
    folderId:UUID|None=None
    isLibrary:bool=False


class AssetBody(UploadExtras):
    model_config=ConfigDict(str_strip_whitespace=True)
    filename:str=Field(min_length=1,max_length=255)
    contentType:str=Field(min_length=1,max_length=200)
    sizeBytes:int=Field(ge=0,le=blob.MAX_BYTES,strict=True)
    blobUrl:str=Field(min_length=1,max_length=2000)
    blobPathname:str=Field(min_length=1,max_length=400)


@router.post('/upload-token')
def upload_token(body:TokenRequest,user:LeadAdmin):
    blob.validate_path(body.payload.pathname,user.tenant_id,user.user_id)
    try:extras=UploadExtras.model_validate_json(body.payload.clientPayload or '{}')
    except ValueError:raise HTTPException(400,'Invalid upload options') from None
    with tenant_session(user.tenant_id) as session:require_folder(session,user.tenant_id,extras.folderId)
    # The existing client explicitly records completion with POST /assets;
    # no callback is requested and no unsigned completion payload is accepted.
    return dict(type=body.type,clientToken=blob.client_token(body.payload.pathname))


@router.post('/assets',status_code=201)
def create_asset(body:AssetBody,user:LeadAdmin):
    if body.contentType not in blob.ALLOWED_TYPES:raise HTTPException(400,'This file type is not allowed')
    path=blob.validate_path(body.blobPathname,user.tenant_id,user.user_id)
    if blob.validate_url(body.blobUrl)!=path:raise HTTPException(400,'Upload path does not match the file URL')
    metadata=blob.head(body.blobUrl)
    if (metadata.get('pathname')!=path or metadata.get('url')!=body.blobUrl or metadata.get('size')!=body.sizeBytes
        or metadata.get('contentType','').split(';')[0].strip()!=body.contentType):
        raise HTTPException(400,'Uploaded file metadata does not match')
    with tenant_session(user.tenant_id) as session:
        lock(session,user.tenant_id);require_folder(session,user.tenant_id,body.folderId)
        params=parameters(user,path=path)
        existing=session.execute(text(f'SELECT {FIELDS} FROM media_asset a WHERE a.tenant_id=:tenant AND a.blob_pathname=:path AND a.deleted_at IS NULL'),params).mappings().first()
        if existing:return dict(existing)
        if body.isLibrary and name_taken(session,user.tenant_id,body.folderId,body.filename):raise HTTPException(409,'A library file with that name already exists in this folder')
        row=session.execute(text('''INSERT INTO media_asset AS a(tenant_id,folder_id,uploaded_by,filename,content_type,size_bytes,blob_url,blob_pathname,is_library,source,provider_hosted)
            VALUES (:tenant,:folder,:actor,:name,:content_type,:size,:url,:path,:library,'user_upload',false) RETURNING '''+FIELDS),
            dict(params,folder=body.folderId,actor=user_party(session,user),name=body.filename,content_type=body.contentType,size=body.sizeBytes,url=body.blobUrl,library=body.isLibrary)).mappings().one()
        return dict(row)


@router.delete('/assets/{asset_id}')
def delete_asset(asset_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lock(session,user.tenant_id)
        params=parameters(user,id=asset_id)
        row=session.execute(text(f'''SELECT a.blob_pathname,a.blob_url,a.provider_hosted,
            EXISTS(SELECT 1 FROM tw_message_media mm WHERE mm.asset_id=a.id) AS in_use
            FROM media_asset a WHERE a.tenant_id=:tenant AND a.id=:id AND {ASSET_VISIBLE} FOR UPDATE'''),params).mappings().first()
        if not row:raise HTTPException(404,'Asset not found')
        if row['in_use']:
            session.execute(text('UPDATE media_asset SET deleted_at=now() WHERE tenant_id=:tenant AND id=:id'),params)
            return dict(ok=True,deleted='soft')
        if row['blob_pathname'] and not row['provider_hosted']:
            # Keep the asset record if storage deletion fails, allowing a retry.
            blob.validate_url(row['blob_url'])
            blob.delete(row['blob_url'])
        session.execute(text('DELETE FROM media_asset WHERE tenant_id=:tenant AND id=:id'),params)
    return dict(ok=True,deleted='hard')
