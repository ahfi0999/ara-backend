"""Zoom PostgreSQL isolation/atomicity checks; only TEMP tables, no provider calls."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.main import app
from app.auth import authenticate, Principal
from app.orm import engine, close_engine
from app import zoom_api, zoom_client, zoom_webhook, zoom_security


@contextmanager
def fixture_session():
    with Session(connection, expire_on_commit=False, join_transaction_mode='create_savepoint') as session, session.begin():
        yield session


try:
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            for table in ('ZoomAccount','ZoomSession','ZoomOAuthState','ZoomWebhookEvent','TrainingBatch','TrainingProgram','TrainerProfile','User','TrainerBatchAssignment','TrainerProgramAssignment'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES) ON COMMIT DROP')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp, public')
            config = SimpleNamespace(zoom_client_id='fixture',zoom_client_secret='fixture',zoom_redirect_uri='https://example.test/api/zoom/callback',zoom_token_encryption_key='12'*32,zoom_webhook_secret_token='fixture')
            app.dependency_overrides[authenticate] = lambda: Principal(subject='admin',permissions=frozenset(['admin:dashboards']))
            with ExitStack() as stack:
                for module in (zoom_api,zoom_client,zoom_webhook):
                    stack.enter_context(patch.object(module,'unit_of_work',fixture_session))
                for module in (zoom_api,zoom_client,zoom_security,zoom_webhook):
                    stack.enter_context(patch.object(module,'get_settings',return_value=config))
                tokens=stack.enter_context(patch.object(zoom_api,'request_tokens',return_value={'access_token':'secret','refresh_token':'rotating','expires_in':3600,'scope':'user:read:admin meeting:read:admin'}))
                stack.enter_context(patch.object(zoom_api,'zoom_get_with_token',return_value={'id':'host','account_id':'zoom-account','email':'fixture@example.test'}))
                client=stack.enter_context(TestClient(app))
                first=client.post('/api/lms/zoom/connect').json()['state']
                state=client.post('/api/lms/zoom/connect').json()['state']
                assert client.post('/api/lms/zoom/callback',json={'state':first,'code':'fixture'}).status_code==400
                app.dependency_overrides[authenticate]=lambda: Principal(subject='other-admin',permissions=frozenset(['admin:dashboards']))
                assert client.post('/api/lms/zoom/callback',json={'state':state,'code':'fixture'}).status_code==400
                app.dependency_overrides[authenticate]=lambda: Principal(subject='admin',permissions=frozenset(['admin:dashboards']))
                assert client.post('/api/lms/zoom/callback',json={'state':state,'code':'fixture'}).status_code==200
                assert client.post('/api/lms/zoom/callback',json={'state':state,'code':'fixture'}).status_code==400
                assert tokens.call_count==1
                account=connection.execute(text('SELECT * FROM "ZoomAccount"')).mappings().one()
                account_id=account['id']
                assert account['credentials'].startswith('v1.') and 'secret' not in account['credentials']
                props=client.get('/api/lms/zoom/overview').json()
                assert 'credentials' not in props['accounts'][0] and props['configured']
                print('OAuth state is admin-bound, one-use, replaces prior state; credentials encrypted and omitted from reads: passed')
                event=zoom_webhook.normalize_event({'event':'meeting.ended','event_ts':1791630000000,'payload':{'account_id':'zoom-account','object':{'id':123456789,'uuid':'fixture-instance'}}})
                zoom_webhook.store_event(event)
                zoom_webhook.store_event(event)
                assert connection.scalar(text('SELECT count(*) FROM "ZoomWebhookEvent"'))==1
                # Explicit IDs avoid consuming any production sequences.
                connection.exec_driver_sql('''INSERT INTO "TrainingProgram" (id,title,description,picture,archived,users,"modulesOrder","resumeFiles","updatedAt") VALUES (1001,'Fixture','Fixture','',false,'{}','{}','{}',NOW())''')
                connection.exec_driver_sql('''INSERT INTO "TrainingBatch" (id,name,"trainingProgramId",status,"updatedAt") VALUES (1001,'Fixture',1001,'RUNNING',NOW())''')
                connection.exec_driver_sql('''INSERT INTO "User" (id,name,email) VALUES ('trainer','Fixture','trainer@example.test')''')
                connection.exec_driver_sql('''INSERT INTO "TrainerProfile" ("userId",active,"updatedAt") VALUES ('trainer',true,NOW())''')
                provider=stack.enter_context(patch.object(zoom_api,'zoom_get',side_effect=lambda account,path: {'id':123456789,'host_id':'host','type':2,'join_url':'https://zoom.us/j/123456789'} if path.startswith('/meetings') else {'account_id':'zoom-account'}))
                body={'accountId':account_id,'trainingBatchId':1001,'trainerId':'trainer','title':'Fixture','meetingId':'123456789','scheduledStart':'2026-10-11T12:00:00Z','durationMinutes':60}
                assert client.post('/api/lms/zoom/sessions',json=body).status_code==409
                connection.exec_driver_sql('''INSERT INTO "TrainerBatchAssignment" ("trainerId","trainingBatchId") VALUES ('trainer',1001)''')
                response=client.post('/api/lms/zoom/sessions',json=body)
                assert response.status_code==201, response.text
                session_id=response.json()['id']
                assert client.post('/api/lms/zoom/sessions',json=body).status_code==409
                assert client.post('/api/lms/zoom/match-event',json={'sessionId':session_id,'eventId':event['id']}).status_code==200
                assert client.post('/api/lms/zoom/match-event',json={'sessionId':session_id,'eventId':event['id']}).status_code==200
                wrong=zoom_webhook.normalize_event({'event':'meeting.ended','event_ts':1791630000001,'payload':{'account_id':'wrong-account','object':{'id':123456789,'uuid':'fixture-instance'}}})
                zoom_webhook.store_event(wrong)
                assert client.post('/api/lms/zoom/match-event',json={'sessionId':session_id,'eventId':wrong['id']}).status_code==409
                print('Duplicate webhooks/classes, trainer assignment, same-account matching and repeat matching: passed')
                old=zoom_webhook.normalize_event({'event':'app_deauthorized','event_ts':1000,'payload':{'account_id':'zoom-account'}})
                zoom_webhook.store_event(old)
                assert connection.scalar(text('SELECT status FROM "ZoomAccount"'))=='CONNECTED'
                current=zoom_webhook.normalize_event({'event':'app_deauthorized','event_ts':int(datetime.now(timezone.utc).timestamp()*1000)+1000,'payload':{'account_id':'zoom-account'}})
                zoom_webhook.store_event(current)
                assert connection.scalar(text('SELECT credentials FROM "ZoomAccount"')) is None
                assert client.patch('/api/lms/zoom/accounts',json={'id':account_id,'action':'deactivate'}).status_code==200
                assert connection.scalar(text('SELECT count(*) FROM "ZoomSession"'))==1
                print('Stale deauthorization preserves reconnect; current deauthorization clears credentials; deactivation preserves history: passed')
        finally:
            transaction.rollback()
finally:
    app.dependency_overrides.clear()
    close_engine()
print('All Zoom checks rolled back; no application records or provider accounts changed.')
