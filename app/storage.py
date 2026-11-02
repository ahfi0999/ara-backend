import logging
from functools import lru_cache
from urllib.parse import urlsplit, unquote
import boto3
from botocore.config import Config
from .config import get_settings

logger = logging.getLogger(__name__)


def managed_key(url: str):
    settings = get_settings()
    if not settings.aws_s3_bucket or not settings.aws_region:
        return None
    parsed = urlsplit(url)
    hosts = {f'{settings.aws_s3_bucket}.s3.{settings.aws_region}.amazonaws.com',
             f'{settings.aws_s3_bucket}.s3.amazonaws.com'}
    if parsed.scheme != 'https' or parsed.hostname not in hosts or parsed.username or parsed.password or parsed.port:
        return None
    key = unquote(parsed.path.lstrip('/'))
    return key if key.startswith(('public/', 'private/')) else None


@lru_cache
def s3_client():
    settings = get_settings()
    credentials = {}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        credentials = dict(aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
            aws_session_token=settings.aws_session_token or None)
    return boto3.client('s3', region_name=settings.aws_region,
        endpoint_url=f'https://s3.{settings.aws_region}.amazonaws.com',
        config=Config(signature_version='s3v4', connect_timeout=5, read_timeout=15, retries={'max_attempts': 2}), **credentials)


def remove_stored_files(urls: list[str]):
    # Only after the database transaction has committed; a storage delete cannot roll back.
    for url in set(urls):
        try:
            key = managed_key(url)
            if key:
                s3_client().delete_object(Bucket=get_settings().aws_s3_bucket, Key=key)
        except Exception:
            logger.warning('Attachment storage cleanup failed after database commit')


def upload_file(file, name: str, content_type: str, access: str = 'private') -> str:
    from uuid import uuid4
    from urllib.parse import quote
    from fastapi import HTTPException
    settings = get_settings()
    if not settings.aws_s3_bucket or not settings.aws_region:
        raise HTTPException(503, 'File storage is not configured')
    # Keep object layout compatible with existing downloads; caller supplies access.
    safe_name = name.replace('\\', '_').replace('/', '_')[:200] or 'file'
    key = f'{access}/{settings.mode}/{uuid4()}-UUIDv4-{safe_name}'
    try:
        file.seek(0)
        s3_client().upload_fileobj(file, settings.aws_s3_bucket, key,
            ExtraArgs={'ContentType': content_type})
    except Exception:
        raise HTTPException(503, 'File upload failed; please try again') from None
    return f'https://{settings.aws_s3_bucket}.s3.{settings.aws_region}.amazonaws.com/{quote(key, safe="/")}'
