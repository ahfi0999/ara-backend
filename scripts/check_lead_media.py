"""Inbox reads and annotations on TEMP data, including private mailbox isolation."""
from contextlib import contextmanager,ExitStack
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.lead_management import database,identity,media_library,media_uploads,blob_provider,media_streams,gmail_provider

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=('party','app_user','work_item','lead','tw_conversation','tw_message','gmail_account','wa_template','tw_message_media','media_asset','activity','program','contact_point','party_role','party_consent','lead_task','lead_score_signal','enrolment','course_assignment','course','batch_assignment','cohort','audit_log','media_folder')
            for table in tables:
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                has_tenant=connection.scalar(text("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=:table AND column_name='tenant_id')"),dict(table=table))
                if has_tenant:
                    connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                    connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                    connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_lead')
            defaults=connection.execute(text("""SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
                JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relnamespace=pg_my_temp_schema()
                AND pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'""")).all()
            for index,(table,column) in enumerate(defaults):
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE fixture_serial_{index}')
                connection.exec_driver_sql(f'''ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT nextval('pg_temp.fixture_serial_{index}')''')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=str(uuid4()),email='fixture@example.test',name='Fixture',role='admin',active=True) for _ in range(2)]
            current=users[0];app.dependency_overrides[identity.resolve_identity]=lambda:current
            other=users[0].model_copy(update=dict(user_id=str(uuid4()),email='other@example.test'))
            actor_ids={}
            for user in users+[other]:
                with fixture_session(user.tenant_id) as session:
                    actor=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Fixture operator') RETURNING id"),dict(tenant=user.tenant_id))
                    actor_ids[user.user_id]=actor
                    session.execute(text("INSERT INTO app_user(id,tenant_id,party_id,email,name,role) VALUES (:id,:tenant,:party,:email,'Fixture','admin')"),dict(id=user.user_id,tenant=user.tenant_id,party=actor,email=user.email))
            with fixture_session(current.tenant_id) as session:
                party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,phone,email) VALUES (:tenant,'person','Fixture contact','+919876543210','contact@example.test') RETURNING id"),dict(tenant=current.tenant_id))
                private_party=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Private-only contact') RETURNING id"),dict(tenant=current.tenant_id))
                work=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,'LEAD-INBOX','lead',:party) RETURNING id"),dict(tenant=current.tenant_id,party=party))
                session.execute(text("INSERT INTO lead(tenant_id,work_item_id,rating,advisor_id) VALUES (:tenant,:work,'hot',:actor)"),dict(tenant=current.tenant_id,work=work,actor=actor_ids[current.user_id]))
                account_ids=[]
                for user in (current,other):
                    account_ids.append(session.scalar(text("INSERT INTO gmail_account(tenant_id,app_user_id,email,refresh_token,is_shared) VALUES (:tenant,:user,:email,'fixture-refresh',false) RETURNING id"),dict(tenant=current.tenant_id,user=user.user_id,email=user.email)))
                conversations=[]
                for channel,contact in [('sms',party),('email',party),('email',private_party)]:
                    conversations.append(session.scalar(text("INSERT INTO tw_conversation(tenant_id,party_id,channel,last_message_text,last_message_at,unread_count) VALUES (:tenant,:party,:channel,'private-hidden-preview',now(),2) RETURNING id"),dict(tenant=current.tenant_id,party=contact,channel=channel)))
                sms,email,private=conversations
                for conv,channel,body,mailbox,minute in [(sms,'sms','Visible SMS',None,2),(email,'email','Visible personal email',account_ids[0],2),(email,'email','private-hidden-preview',account_ids[1],1),(private,'email','Private-only message',account_ids[1],1)]:
                    session.execute(text("INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,body,status,gmail_account_id,sent_at) VALUES (:tenant,:conv,'inbound',:channel,'message',:body,'received',:account,now()-interval '1 minute'*:minute)"),dict(tenant=current.tenant_id,conv=conv,channel=channel,body=body,account=mailbox,minute=minute))
                session.execute(text("UPDATE tw_conversation SET last_message_text='Visible SMS' WHERE id=:id"),dict(id=sms))
            with patch.object(media_library,'tenant_session',fixture_session),patch.object(media_uploads,'tenant_session',fixture_session),patch.object(media_streams,'tenant_session',fixture_session),patch.object(gmail_provider,'tenant_session',fixture_session),patch.object(blob_provider,'credentials',return_value=('vercel_blob_rw_fixture_test-secret','fixture')):
                client=TestClient(app)
                url='/api/lead-management/media'
                path=client.get(url+'/upload-path?filename=../../test%20file.pdf').json()['pathname']
                assert path.startswith('tenants/'+current.tenant_id+'/') and '/..' not in path
                first=client.post(url+'/folders',json={'name':'Documents'})
                assert first.status_code==201,first.text
                folder=first.json()['id']
                assert client.post(url+'/folders',json={'name':'documents'}).status_code==409
                second=client.post(url+'/folders',json={'name':'Other'}).json()['id']
                assert client.patch(url+'/folders/'+second,json={'name':'Documents'}).status_code==409
                assert client.patch(url+'/folders/'+second,json={'name':'Renamed'}).status_code==200
                with fixture_session(current.tenant_id) as session:
                    own=session.scalar(text("INSERT INTO media_asset(tenant_id,folder_id,uploaded_by,filename,content_type,size_bytes,blob_url,is_library,source) VALUES (:tenant,:folder,:actor,'Guide.pdf','application/pdf',5,'https://example.test/fixture',true,'user_upload') RETURNING id"),dict(tenant=current.tenant_id,folder=folder,actor=actor_ids[current.user_id]))
                    root=session.scalar(text("INSERT INTO media_asset(tenant_id,uploaded_by,filename,content_type,size_bytes,blob_url,is_library,source) VALUES (:tenant,:actor,'Guide.pdf','application/pdf',5,'https://example.test/root',true,'user_upload') RETURNING id"),dict(tenant=current.tenant_id,actor=actor_ids[current.user_id]))
                    hidden=session.scalar(text("INSERT INTO media_asset(tenant_id,folder_id,filename,content_type,size_bytes,blob_url,is_library,source,provider_hosted) VALUES (:tenant,:folder,'Private.pdf','application/pdf',5,'gmail:fixture',false,'gmail_attachment',true) RETURNING id"),dict(tenant=current.tenant_id,folder=folder))
                    mail=session.scalar(text("SELECT id FROM tw_message WHERE body='private-hidden-preview'"))
                    session.execute(text('INSERT INTO tw_message_media(message_id,asset_id,ordinal) VALUES (:mail,:asset,0)'),dict(mail=mail,asset=hidden))
                listed=client.get(url+'/assets?scope=all');assert listed.status_code==200,listed.text
                assert len(listed.json()['assets'])==2 and 'Private.pdf' not in listed.text
                folder_result=client.get(url+'/folders').json()['folders']
                assert next(f for f in folder_result if f['id']==folder)['assetCount']==1
                assert client.patch(url+'/assets/'+str(hidden),json={'filename':'Leaked.pdf'}).status_code==404
                assert client.patch(url+'/assets/'+str(own),json={'folderId':None}).status_code==409
                assert client.delete(url+'/folders/'+folder).status_code==409
                assert client.patch(url+'/assets/'+str(own),json={'filename':'Different.pdf','folderId':second}).status_code==200
                assert client.patch(url+'/assets/'+str(own),json={'folderId':str(uuid4())}).status_code==404
                assert client.delete(url+'/folders/'+second).status_code==200
                assert len(client.get(url+'/assets?folder_id=null').json()['assets'])==2
                current=users[1]
                assert client.get(url+'/assets?scope=all').json()['assets']==[]
                assert client.get(url+'/folders').json()['folders']==[]
                assert client.patch(url+'/folders/'+folder,json={'name':'Cross tenant'}).status_code==404
                assert client.patch(url+'/assets/'+str(own),json={'filename':'Cross tenant'}).status_code==404
                assert client.delete(url+'/folders/'+folder).status_code==404
                current=other
                all_assets=client.get(url+'/assets?scope=all').json()['assets']
                assert any(a['id']==str(hidden) for a in all_assets)
                current=users[0]
                upload_path=client.get(url+'/upload-path?filename=uploaded.pdf').json()['pathname']
                token=client.post(url+'/upload-token',json={'type':'blob.generate-client-token','payload':{'pathname':upload_path,'clientPayload':'{}'}})
                assert token.status_code==200 and token.json()['clientToken'].startswith('vercel_blob_client_fixture_'),token.text
                assert client.post(url+'/upload-token',json={'type':'blob.generate-client-token','payload':{'pathname':'tenants/other/file.pdf'}}).status_code==400
                payload=dict(filename='uploaded.pdf',contentType='application/pdf',sizeBytes=20,blobUrl='https://fixture.public.blob.vercel-storage.com/'+upload_path,blobPathname=upload_path,isLibrary=True)
                metadata=dict(url=payload['blobUrl'],pathname=upload_path,size=20,contentType='application/pdf')
                with patch.object(blob_provider,'head',return_value=metadata),patch.object(blob_provider,'delete') as delete_blob:
                    uploaded=client.post(url+'/assets',json=payload);assert uploaded.status_code==201,uploaded.text
                    asset_id=uploaded.json()['id']
                    assert client.post(url+'/assets',json=payload).json()['id']==asset_id
                    assert client.post(url+'/assets',json=dict(payload,sizeBytes=21)).status_code==400
                    from fastapi import HTTPException
                    delete_blob.side_effect=HTTPException(503,'Fixture storage failure')
                    assert client.delete(url+'/assets/'+asset_id).status_code==503
                    with fixture_session(current.tenant_id) as session:assert session.scalar(text('SELECT count(*) FROM media_asset WHERE id=:id'),dict(id=asset_id))==1
                    delete_blob.side_effect=None
                    assert client.delete(url+'/assets/'+asset_id).json()['deleted']=='hard'
                    delete_blob.assert_called_with(payload['blobUrl'])
                    # Files already attached to messages are retained for history.
                    delete_blob.reset_mock()
                    kept=client.delete(url+'/assets/'+str(hidden));assert kept.status_code==404
                    current=other
                    kept=client.delete(url+'/assets/'+str(hidden));assert kept.status_code==200 and kept.json()['deleted']=='soft',kept.text
                    delete_blob.assert_not_called()
                print('Media uploads: user/tenant-bound client tokens, provider-verified metadata, idempotent recording, failure retention, hard delete and attached-file preservation passed.')
                from fastapi.responses import Response
                with patch.object(media_streams,'stream_file',return_value=Response(b'fixture-bytes')) as stream:
                    current=users[0]
                    assert client.get(url+'/proxy/'+str(hidden)).status_code==404
                    assert client.get(url+'/proxy/'+str(root)).content==b'fixture-bytes'
                    current=other
                    assert client.get(url+'/proxy/'+str(hidden)).content==b'fixture-bytes'
                    assert stream.call_args.args[2]==other.user_id
                    import hmac,hashlib,time
                    from app.config import Settings
                    expires=int(time.time()*1000)+600000
                    sig=hmac.new(b'fixture-secret',f'{root}|{current.tenant_id}|{expires}'.encode(),hashlib.sha256).hexdigest()
                    signed=url+'/fetch/'+str(root)+f'?exp={expires}&sig={sig}&tenant={current.tenant_id}'
                    with patch.object(media_streams,'get_settings',return_value=Settings(_env_file=None,twilio_auth_token='fixture-secret')):
                        assert client.get(signed).content==b'fixture-bytes'
                        assert client.get(signed.replace(str(root),str(hidden))).status_code==403
                        assert client.get(signed+'&ignored=1').status_code==200
                        assert client.get(url+'/fetch/'+str(root)).status_code==403
                from datetime import datetime,timezone,timedelta
                with fixture_session(current.tenant_id) as session:
                    session.execute(text('UPDATE gmail_account SET access_token=:token,expires_at=:expires WHERE id=:id'),dict(token='cached-fixture',expires=datetime.now(timezone.utc)+timedelta(hours=1),id=account_ids[1]))
                assert gmail_provider.account_token(current.tenant_id,account_ids[1],current.user_id)=='cached-fixture'
                try:gmail_provider.account_token(current.tenant_id,account_ids[1],users[0].user_id);raise AssertionError('Private mailbox leaked')
                except HTTPException as error:assert error.status_code==404
                import httpx
                cfg=Settings(_env_file=None,google_client_id='fixture',google_client_secret='fixture-secret')
                with patch.object(gmail_provider,'get_settings',return_value=cfg),patch.object(gmail_provider.httpx,'post',return_value=httpx.Response(200,json={'access_token':'refreshed-fixture','expires_in':3600})):
                    assert gmail_provider.account_token(users[0].tenant_id,account_ids[0],users[0].user_id)=='refreshed-fixture'
                print('Media streaming: authenticated mailbox scope, tenant-bound signatures, tampered/unsigned rejection and scoped Gmail token cache/refresh passed.')
                print('Media metadata: scoped paths/folders, duplicate names, rename/move, root collisions, mailbox visibility, folder counts and cross-tenant isolation passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('Media metadata fixtures rolled back; no storage objects changed.')
