"""Media library metadata, with private mailbox attachments excluded."""
import re
import secrets
from typing import Annotated,Literal
from uuid import UUID

from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field,model_validator
from sqlalchemy import text

from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .inbox_reads import MESSAGE_VISIBLE,parameters

router=APIRouter(prefix='/api/lead-management/media',tags=['Lead Management media'])
FIELDS='''a.id,a.filename,a.content_type AS "contentType",a.size_bytes AS "sizeBytes",a.blob_url AS "blobUrl",
    a.is_library AS "isLibrary",a.source,a.provider_hosted AS "providerHosted",a.uploaded_by AS "uploadedBy",
    a.folder_id AS "folderId",a.created_at AS "createdAt"'''
# Imported email attachments do not become public to all advisors through the
# media library. The same visibility rule applies to reads and metadata edits.
ASSET_VISIBLE=f'''(a.source<>'gmail_attachment' OR EXISTS(SELECT 1 FROM tw_message_media mm
    JOIN tw_message m ON m.id=mm.message_id AND m.tenant_id=:tenant
    WHERE mm.asset_id=a.id AND {MESSAGE_VISIBLE}))'''


class FolderBody(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True)
    name:str=Field(min_length=1,max_length=80)


class AssetPatch(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True,extra='forbid')
    filename:str|None=Field(default=None,min_length=1,max_length=255)
    folderId:UUID|None=None
    isLibrary:bool|None=None

    @model_validator(mode='after')
    def validate_patch(self):
        if any(getattr(self,k) is None for k in self.model_fields_set-{'folderId'}):raise ValueError('Only folderId can be null')
        return self


def lock(session,tenant):
    session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:tenant,7094))'),dict(tenant=tenant))


def require_folder(session,tenant,folder):
    if folder is not None and not session.scalar(text('SELECT EXISTS(SELECT 1 FROM media_folder WHERE tenant_id=:tenant AND id=:folder)'),dict(tenant=tenant,folder=folder)):
        raise HTTPException(404,'Unknown folder')


def name_taken(session,tenant,folder,name,exclude=None):
    return session.scalar(text('''SELECT EXISTS(SELECT 1 FROM media_asset WHERE tenant_id=:tenant AND is_library=true AND deleted_at IS NULL
        AND lower(filename)=lower(:name) AND folder_id IS NOT DISTINCT FROM CAST(:folder AS uuid)
        AND (CAST(:exclude AS text) IS NULL OR id::text<>CAST(:exclude AS text)))'''),dict(tenant=tenant,folder=folder,name=name,exclude=str(exclude) if exclude else None))


@router.get('/upload-path')
def upload_path(user:LeadAdmin,filename:Annotated[str,Query(max_length=1000)]='file'):
    safe=re.sub(r'[^\w.\-]+','_',filename.strip(),flags=re.ASCII).strip('_')[:120]
    return dict(pathname=f'tenants/{user.tenant_id}/{user.user_id}/{secrets.token_hex(8)}-{safe or "file"}')


@router.get('/folders')
def folders(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(f'''SELECT f.id,f.name,f.created_at AS "createdAt",f.created_by AS "createdBy",
            (SELECT count(*)::int FROM media_asset a WHERE a.tenant_id=:tenant AND a.folder_id=f.id AND a.deleted_at IS NULL AND {ASSET_VISIBLE}) AS "assetCount"
            FROM media_folder f WHERE f.tenant_id=:tenant ORDER BY lower(f.name)'''),parameters(user)).mappings().all()
        return dict(folders=[dict(row) for row in rows])


@router.post('/folders',status_code=201)
def create_folder(body:FolderBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lock(session,user.tenant_id)
        params=parameters(user,name=body.name,actor=user_party(session,user))
        if session.scalar(text('SELECT EXISTS(SELECT 1 FROM media_folder WHERE tenant_id=:tenant AND lower(name)=lower(:name))'),params):raise HTTPException(409,'A folder with that name already exists')
        row=session.execute(text('''INSERT INTO media_folder(tenant_id,name,created_by) VALUES (:tenant,:name,:actor)
            RETURNING id,name,created_at AS "createdAt",created_by AS "createdBy"'''),params).mappings().one()
        return dict(row)


@router.patch('/folders/{folder_id}')
def rename_folder(folder_id:UUID,body:FolderBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lock(session,user.tenant_id);require_folder(session,user.tenant_id,folder_id)
        params=parameters(user,id=folder_id,name=body.name)
        if session.scalar(text('SELECT EXISTS(SELECT 1 FROM media_folder WHERE tenant_id=:tenant AND lower(name)=lower(:name) AND id<>:id)'),params):raise HTTPException(409,'A folder with that name already exists')
        session.execute(text('UPDATE media_folder SET name=:name WHERE tenant_id=:tenant AND id=:id'),params)
    return dict(ok=True)


@router.delete('/folders/{folder_id}')
def delete_folder(folder_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lock(session,user.tenant_id);require_folder(session,user.tenant_id,folder_id)
        params=parameters(user,folder=folder_id)
        if session.scalar(text('''SELECT EXISTS(SELECT 1 FROM media_asset a JOIN media_asset b ON b.tenant_id=a.tenant_id
            AND lower(b.filename)=lower(a.filename) AND b.folder_id IS NULL AND b.is_library=true AND b.deleted_at IS NULL
            WHERE a.tenant_id=:tenant AND a.folder_id=:folder AND a.is_library=true AND a.deleted_at IS NULL)'''),params):
            raise HTTPException(409,'A library filename conflicts with the root folder; rename or move it first')
        session.execute(text('UPDATE media_asset SET folder_id=NULL WHERE tenant_id=:tenant AND folder_id=:folder'),params)
        session.execute(text('DELETE FROM media_folder WHERE tenant_id=:tenant AND id=:folder'),params)
    return dict(ok=True)


@router.get('/assets')
def assets(user:LeadAdmin,folder_id:str='',scope:Literal['library','mine','all']='library'):
    folder=folder_id.strip()
    if folder and folder!='null':
        try:folder=str(UUID(folder))
        except ValueError:raise HTTPException(422,'Invalid folder') from None
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(f'''SELECT {FIELDS},f.name AS "folderName" FROM media_asset a
            LEFT JOIN media_folder f ON f.id=a.folder_id AND f.tenant_id=a.tenant_id
            WHERE a.tenant_id=:tenant AND a.deleted_at IS NULL AND {ASSET_VISIBLE}
            AND (:scope='all' OR (:scope='mine' AND a.uploaded_by=:actor) OR (:scope='library' AND a.is_library=true))
            AND (:folder='' OR (:folder='null' AND a.folder_id IS NULL) OR a.folder_id::text=:folder)
            ORDER BY a.created_at DESC LIMIT 500'''),parameters(user,scope=scope,folder=folder,actor=user_party(session,user))).mappings().all()
        return dict(assets=[dict(row) for row in rows])


@router.patch('/assets/{asset_id}')
def edit_asset(asset_id:UUID,body:AssetPatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lock(session,user.tenant_id)
        params=parameters(user,id=asset_id)
        row=session.execute(text(f'SELECT a.filename,a.folder_id,a.is_library FROM media_asset a WHERE a.tenant_id=:tenant AND a.id=:id AND a.deleted_at IS NULL AND {ASSET_VISIBLE} FOR UPDATE'),params).mappings().first()
        if not row:raise HTTPException(404,'Asset not found')
        folder=body.folderId if 'folderId' in body.model_fields_set else row['folder_id']
        name=body.filename if 'filename' in body.model_fields_set else row['filename']
        library=body.isLibrary if 'isLibrary' in body.model_fields_set else row['is_library']
        require_folder(session,user.tenant_id,folder)
        if library and name_taken(session,user.tenant_id,folder,name,asset_id):raise HTTPException(409,'A library file with that name already exists in this folder')
        session.execute(text('UPDATE media_asset SET filename=:name,folder_id=:folder,is_library=:library WHERE tenant_id=:tenant AND id=:id'),dict(params,name=name,folder=folder,library=library))
    return dict(ok=True)
