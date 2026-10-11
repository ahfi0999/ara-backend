import re
from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from .auth import Principal, authenticate
from .identity_admin import management_get, management_patch
from .program_writes import upload_picture
from .storage import remove_stored_files
from .direct_uploads import resolve_upload

router = APIRouter(prefix='/api/lms/me', tags=['Profile'])


@router.put('/profile', status_code=204)
def update_profile(principal: Annotated[Principal, Depends(authenticate)],
        name: Annotated[str, Form(min_length=1, max_length=200)],
        email: Annotated[str, Form(max_length=254)], picture: Annotated[UploadFile | None, File()] = None,
        pictureTicket: Annotated[str, Form()] = ''):
    if not name.strip() or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise HTTPException(422, 'Provide a name and valid email address')
    path = 'users/' + quote(principal.subject, safe='')
    previous = management_get(path, {})
    new_picture = resolve_upload(pictureTicket, principal, 'profile') if pictureTicket else upload_picture(picture) if picture else None
    changes = {'name': name, 'email': email}
    if new_picture:
        changes['picture'] = new_picture
    try:
        management_patch(path, changes)
    except Exception:
        if new_picture:
            remove_stored_files([new_picture])
        raise
    if new_picture and previous.get('picture'):
        remove_stored_files([previous['picture']])
