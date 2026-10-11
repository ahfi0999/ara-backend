from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import jwt
import pytest
from fastapi import HTTPException
from app.config import Settings
from app.lead_management import provider_oauth as oauth


def settings():
    return Settings(_env_file=None,lead_management_web_app_url='http://localhost:3001/admin/lead-management',
        slack_client_id='fixture',slack_client_secret='fixture-secret',slack_state_secret='s'*64,
        slack_redirect_uri='http://localhost:3001/admin/lead-management/api/auth/slack/callback',
        google_client_id='fixture',google_client_secret='fixture-secret',google_state_secret='g'*64,
        google_redirect_uri='http://localhost:3001/admin/lead-management/api/auth/google/callback')


def test_state_binds_provider_tenant_user_and_expiry():
    user=SimpleNamespace(user_id=str(uuid4()),tenant_id=str(uuid4()))
    with patch.object(oauth,'get_settings',return_value=settings()):
        state=oauth.state_for('slack',user,'https://evil.test',True)
        assert oauth.verify_state('slack',user,state)['returnTo']=='http://localhost:3001/admin/lead-management'
        for provider,who,value in [('google',user,state),('slack',SimpleNamespace(user_id='other',tenant_id=user.tenant_id),state),('slack',SimpleNamespace(user_id=user.user_id,tenant_id='other'),state),('slack',user,state+'tampered')]:
            with pytest.raises(HTTPException):oauth.verify_state(provider,who,value)
        claims=jwt.decode(state,'s'*64,algorithms=['HS256'],audience='fiona-connect-slack')
        claims.update(iat=datetime.now(timezone.utc)-timedelta(minutes=20),exp=datetime.now(timezone.utc)-timedelta(minutes=10))
        with pytest.raises(HTTPException):oauth.verify_state('slack',user,jwt.encode(claims,'s'*64,algorithm='HS256'))


@pytest.mark.parametrize('target',['https://evil.test','http://localhost:3001/admin/other','http://localhost:3001/admin/lead-management-evil','http://evil@localhost:3001/admin/lead-management','http://localhost:3001/admin/lead-management/\\evil'])
def test_return_target_stays_inside_beta(target):
    with patch.object(oauth,'get_settings',return_value=settings()):assert oauth.safe_return(target)==settings().lead_management_web_app_url


def test_callback_configuration_requires_the_same_browser_origin():
    cfg=settings();cfg.google_redirect_uri='https://another.example.test/auth/google/callback'
    with patch.object(oauth,'get_settings',return_value=cfg),pytest.raises(HTTPException) as error:oauth.config('google')
    assert error.value.status_code==503
