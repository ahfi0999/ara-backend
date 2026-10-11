"""OAuth persistence in TEMP tables. No real account authorizations or tokens."""
from contextlib import contextmanager
from pathlib import Path
import sys
from unittest.mock import patch
from urllib.parse import urlsplit,parse_qs
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.config import Settings
from app.lead_management import database,identity,provider_oauth as oauth

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

cfg=Settings(_env_file=None,lead_management_web_app_url='http://localhost:3001/admin/lead-management',
    slack_client_id='fixture',slack_client_secret='fixture',slack_state_secret='s'*64,slack_redirect_uri='http://localhost:3001/admin/lead-management/api/auth/slack/callback',
    google_client_id='fixture',google_client_secret='fixture',google_state_secret='g'*64,google_redirect_uri='http://localhost:3001/admin/lead-management/api/auth/google/callback',gmail_internal_domain='example.test')
try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ('gmail_account','slack_user_link'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                connection.exec_driver_sql(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON {table} USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=str(uuid4()),email='fixture@example.test',name='Fixture',role='admin',active=True) for _ in range(2)]
            current=users[0];app.dependency_overrides[identity.resolve_identity]=lambda:current
            with patch.object(oauth,'tenant_session',fixture_session),patch.object(oauth,'get_settings',return_value=cfg),patch.object(oauth,'provider_json') as provider:
                client=TestClient(app);prefix='/api/lead-management/auth'
                for name in ('slack','google'):
                    response=client.get(prefix+'/'+name+'/authorize-url?returnTo=https://evil.test&shared=0')
                    assert response.status_code==200,response.text
                    state=parse_qs(urlsplit(response.json()['url']).query)['state'][0]
                    current=users[1]
                    assert client.post(prefix+'/'+name+'/callback',json={'code':'fixture','state':state}).status_code==400
                    provider.assert_not_called();current=users[0]
                    if name=='slack':provider.return_value={'ok':True,'authed_user':{'id':'U1','access_token':'fixture-user-token','scope':'chat:write'},'team':{'id':'T1'}}
                    else:provider.side_effect=[{'refresh_token':'fixture-refresh','access_token':'fixture-access','expires_in':3600,'scope':'gmail.modify'},{'emailAddress':'FIRST@example.test'}]
                    connected=client.post(prefix+'/'+name+'/callback',json={'code':'fixture','state':state})
                    assert connected.status_code==200,connected.text
                    assert connected.json()['redirectUrl'].startswith(cfg.lead_management_web_app_url+'?')
                    assert 'token' not in connected.text
                    provider.reset_mock();provider.side_effect=None
                status=client.get(prefix+'/google/status').json()
                assert status['connected'] and status['account']['email']=='first@example.test' and not status['account']['isShared']
                assert 'fixture-refresh' not in str(status)
                state=oauth.state_for('google',current,cfg.lead_management_web_app_url,True)
                provider.side_effect=[{'refresh_token':'fixture-refresh','access_token':'fixture-access'},{'emailAddress':'second@example.test'}]
                assert client.post(prefix+'/google/callback',json={'code':'fixture','state':state}).status_code==200
                with fixture_session(current.tenant_id) as session:
                    old=session.execute(text("SELECT app_user_id,revoked_at FROM gmail_account WHERE email='first@example.test'")).mappings().one()
                    assert old['app_user_id'] is None and old['revoked_at'] is not None
                    assert session.scalar(text('SELECT count(*) FROM gmail_account'))==2
                assert client.get(prefix+'/google/status').json()['shared']=='second@example.test'
                provider.side_effect=[{'refresh_token':'fixture','access_token':'fixture'},{'emailAddress':'foreign@elsewhere.test'}]
                assert client.post(prefix+'/google/callback',json={'code':'fixture','state':state}).status_code==403
                assert client.get(prefix+'/google/status').json()['account']['email']=='second@example.test'
                current=users[1]
                assert not client.get(prefix+'/google/status').json()['connected']
                assert client.post(prefix+'/google/disconnect').status_code==200
                assert client.post(prefix+'/slack/disconnect').status_code==200
                current=users[0]
                assert client.get(prefix+'/google/status').json()['connected']
                with fixture_session(current.tenant_id) as session:assert session.scalar(text('SELECT count(*) FROM slack_user_link'))==1
                assert client.post(prefix+'/google/disconnect').status_code==200
                assert client.post(prefix+'/slack/disconnect').status_code==200
                assert not client.get(prefix+'/google/status').json()['connected']
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM gmail_account'))==2
                    assert session.scalar(text('SELECT count(*) FROM slack_user_link'))==0
                print('OAuth: tenant/user-bound state, safe redirects, Slack link, Google domain enforcement, private/shared choice, mailbox replacement history, secret-free status and scoped disconnect passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('TEMP data rolled back; all provider exchanges mocked; no real accounts connected or revoked.')
