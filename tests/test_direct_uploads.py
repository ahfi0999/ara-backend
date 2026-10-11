from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from fastapi import HTTPException
from app import direct_uploads as uploads
from app.auth import Principal


@pytest.fixture
def setup(monkeypatch):
    settings = SimpleNamespace(mode='qa', aws_s3_bucket='fiona-test', aws_region='ap-south-1', upload_ticket_secret='x' * 64)
    s3 = Mock()
    s3.generate_presigned_post.return_value = {'url': 'https://fiona-test.s3.ap-south-1.amazonaws.com', 'fields': {}}
    s3.head_object.return_value = {'ContentLength': 8000000, 'ContentType': 'application/pdf'}
    monkeypatch.setattr(uploads, 'get_settings', lambda: settings)
    monkeypatch.setattr(uploads, 's3_client', lambda: s3)
    return settings, s3, Principal(subject='auth0|owner', permissions=frozenset({'update:training-programs'}))


def request(owner, **changes):
    return uploads.request_upload(uploads.UploadRequest(**{'purpose': 'attachment', 'filename': 'test.pdf',
        'size': 8000000, 'contentType': 'application/pdf', **changes}), owner)


def test_large_file_gets_exact_size_policy_and_private_environment_key(setup):
    settings, s3, owner = setup
    result = request(owner)
    kwargs = s3.generate_presigned_post.call_args.kwargs
    assert kwargs['Key'].startswith('private/qa/')
    assert ['content-length-range', 8000000, 8000000] in kwargs['Conditions']
    assert uploads.resolve_upload(result['ticket'], owner, 'attachment').startswith('https://fiona-test.s3.ap-south-1.amazonaws.com/private/qa/')


def test_permissions_checked_before_signing(setup):
    _, s3, _ = setup
    with pytest.raises(HTTPException) as error:
        request(Principal(subject='trainee', permissions=frozenset()))
    assert error.value.status_code == 403
    s3.generate_presigned_post.assert_not_called()


@pytest.mark.parametrize('variation', ['owner', 'purpose', 'environment', 'tampered'])
def test_ticket_cannot_cross_identity_purpose_or_environment(setup, variation):
    settings, s3, owner = setup
    ticket = request(owner)['ticket']
    purpose = 'attachment'
    if variation == 'owner': owner = Principal(subject='another', permissions=owner.permissions)
    if variation == 'purpose': purpose = 'program-edit'
    if variation == 'environment': settings.mode = 'production'
    if variation == 'tampered': ticket += 'bad'
    with pytest.raises(HTTPException) as error:
        uploads.resolve_upload(ticket, owner, purpose)
    assert error.value.status_code == 403
    s3.head_object.assert_not_called()


def test_size_mismatch_and_expired_ticket_rejected(setup, monkeypatch):
    _, s3, owner = setup
    ticket = request(owner)['ticket']
    s3.head_object.return_value['ContentLength'] = 1
    with pytest.raises(HTTPException) as error:
        uploads.resolve_upload(ticket, owner, 'attachment')
    assert error.value.status_code == 422
    monkeypatch.setattr(uploads, 'time', lambda: 1)
    expired = request(owner)['ticket']
    with pytest.raises(HTTPException) as error:
        uploads.resolve_upload(expired, owner, 'attachment')
    assert error.value.status_code == 403


def test_file_limit_and_image_type_rejected(setup):
    _, s3, owner = setup
    with pytest.raises(HTTPException) as error:
        request(owner, size=101 * 1024 * 1024)
    assert error.value.status_code == 413
    with pytest.raises(HTTPException) as error:
        request(owner, purpose='program-edit')
    assert error.value.status_code == 422
    s3.generate_presigned_post.assert_not_called()
