from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from app.lead_management import identity


@pytest.fixture
def cache(monkeypatch):
    identity._profiles.clear()
    clock = [10]
    monkeypatch.setattr(identity, 'monotonic', lambda: clock[0])
    fetch = Mock(side_effect=lambda path, params: {'user_id': 'auth0|admin', 'email_verified': False})
    monkeypatch.setattr(identity, 'management_get', fetch)
    yield clock, fetch
    identity._profiles.clear()


def test_concurrent_page_calls_share_profile_read(cache):
    _, fetch = cache
    with ThreadPoolExecutor(max_workers=8) as pool:
        profiles = list(pool.map(identity.directory_profile, ['auth0|admin'] * 8))
    assert len(profiles) == 8
    assert fetch.call_count == 1
    profiles[0]['email_verified'] = True
    assert identity.directory_profile('auth0|admin')['email_verified'] is False


def test_profile_expires(cache):
    clock, fetch = cache
    identity.directory_profile('auth0|admin')
    clock[0] = 39
    identity.directory_profile('auth0|admin')
    assert fetch.call_count == 1
    clock[0] = 41
    identity.directory_profile('auth0|admin')
    assert fetch.call_count == 2


def test_failed_or_wrong_profile_never_cached(cache):
    _, fetch = cache
    fetch.side_effect = [HTTPException(503), {'user_id': 'wrong'}, {'user_id': 'auth0|admin'}]
    with pytest.raises(HTTPException): identity.directory_profile('auth0|admin')
    with pytest.raises(HTTPException): identity.directory_profile('auth0|admin')
    assert identity.directory_profile('auth0|admin')['user_id'] == 'auth0|admin'
    assert fetch.call_count == 3
