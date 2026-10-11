"""Slack settings and directories on TEMP tables; all provider effects are mocked."""
from contextlib import contextmanager,ExitStack
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.lead_management import database,identity,notifications,slack_rules,slack_targets,slack_workspace,slack_share

tenant_a,tenant_b=str(uuid4()),str(uuid4())


@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session


try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ('slack_rule','slack_delivery_log','slack_share_target','slack_workspace','slack_channel_cache','slack_user_cache','slack_user_link','party','party_role','app_user','work_item','lead','support_case','enrolment','program','course_assignment','batch_assignment'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant() OR current_tenant() IS NULL) WITH CHECK (tenant_id=current_tenant() OR current_tenant() IS NULL)')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            defaults=connection.execute(text("""SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
                JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relnamespace=pg_my_temp_schema()
                AND pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'""")).all()
            for index,(table,column) in enumerate(defaults):
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE fixture_serial_{index}')
                connection.exec_driver_sql(f'''ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT nextval('pg_temp.fixture_serial_{index}')''')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=tenant,email='fixture@example.test',name='Fixture',role='admin',active=True) for tenant in (tenant_a,tenant_b)]
            current=users[0]
            app.dependency_overrides[identity.resolve_identity]=lambda:current
            channels=[dict(id='C1',name='fixture-one',is_member=True,is_private=False),dict(id='C2',name='fixture-two',is_member=False,is_private=True)]
            members=[dict(id='U1',name='fixture',profile={'real_name':'Fixture Person','display_name':'Fixture','email':'fixture@example.test'}),dict(id='B1',name='bot',is_bot=True)]
            with ExitStack() as stack:
                for module in (notifications,slack_rules,slack_targets,slack_workspace,slack_share):stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                delivery=stack.enter_context(patch.object(notifications,'post_to_slack',return_value={'httpStatus':200,'ok':True,'response':'ok'}))
                api=stack.enter_context(patch.object(slack_workspace,'call_api',return_value=dict(ok=True,team_id='T1',team='Fixture workspace',user='fixture-bot',url='https://example.test')))
                directory=stack.enter_context(patch.object(slack_workspace,'all_items',side_effect=lambda token,kind:channels if kind=='channel' else members))
                shared_webhook=stack.enter_context(patch.object(slack_share,'post_to_slack',return_value={'httpStatus':200,'ok':True,'response':'ok'}))
                shared_destination=stack.enter_context(patch.object(slack_share,'post_destination',return_value={'channelId':'C1','ts':'1.234'}))
                client=stack.enter_context(TestClient(app))
                prefix='/api/lead-management/integrations/slack'
                payload=dict(name='Fixture rule',eventType='lead.created',webhookUrl='https://hooks.slack.com/services/T1/B1/Fixture')
                created=client.post(prefix+'/rules',json=payload)
                assert created.status_code==201,created.text
                rule=created.json()['rule']['id'];rule_url=prefix+'/rules/'+rule
                second=client.post(prefix+'/rules',json={**payload,'name':'Other rule'}).json()['rule']['id']
                tested=client.post(rule_url+'/test')
                assert tested.status_code==200,tested.text
                assert tested.json()['lastDelivery']['status']=='ok' and delivery.call_count==1
                assert client.patch(rule_url,json={'filter':{'source':'referral'}}).status_code==200
                assert client.post(rule_url+'/test').json()['lastDelivery'] is None and delivery.call_count==1
                assert client.patch(rule_url,json={'filter':{},'enabled':False}).status_code==200
                assert client.post(rule_url+'/test').json()['lastDelivery'] is None
                assert client.patch(rule_url,json={}).json()['noop'] is True
                assert len(client.get(prefix+'/rules').json()['rules'])==2
                assert len(client.get(prefix+'/deliveries').json()['deliveries'])==1
                target_url=prefix+'/share-targets'
                initial=client.get(target_url)
                assert initial.status_code==200 and len(initial.json()['targets'])==3
                saved=client.post(target_url,json={'surface':'leads','fieldKeys':[],'enabled':True})
                assert saved.status_code==200,saved.text
                assert saved.json()['target']['fieldKeys']==[]
                target_id=saved.json()['target']['id']
                updated=client.post(target_url,json={'surface':'leads','fieldKeys':['name','phone']})
                assert updated.json()['target']['id']==target_id
                assert client.post(target_url,json={'surface':'leads','fieldKeys':['secret']}).status_code==422
                with fixture_session(tenant_a) as session:
                    party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,phone,email) VALUES (:tenant,'person','Share fixture','123','fixture@example.test') RETURNING id"),dict(tenant=tenant_a))
                    lead=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,'LEAD-SHARE','lead',:party) RETURNING id"),dict(tenant=tenant_a,party=party))
                    session.execute(text("INSERT INTO lead(tenant_id,work_item_id,value,description) VALUES (:tenant,:work,'12345.67',:description)"),dict(tenant=tenant_a,work=lead,description='A'*300))
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'learner')"),dict(tenant=tenant_a,party=party))
                    case=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,'CSE-SHARE','support_case',:party) RETURNING id"),dict(tenant=tenant_a,party=party))
                    session.execute(text("INSERT INTO support_case(tenant_id,work_item_id,party_id,subject,requester_name,requester_email,requester_phone,requester_kind,category,priority,status) VALUES (:tenant,:work,:party,'Share fixture case','Fixture','fixture@example.test','123','external','other',3,'open')"),dict(tenant=tenant_a,work=case,party=party))
                share_url='/api/lead-management/share/slack/leads/LEAD-SHARE'
                for surface,reference in [('leads','LEAD-SHARE'),('learners',str(party)),('cases','CSE-SHARE')]:
                    assert client.post(target_url,json={'surface':surface,'webhookUrl':payload['webhookUrl']}).status_code==200
                    preview=client.get('/api/lead-management/share/slack/preview/'+surface+'/'+reference)
                    assert preview.status_code==200,preview.text
                    assert preview.json()['preview']['blocks'] and 'webhookUrl' not in preview.json()['target']
                assert shared_webhook.call_count==0 and shared_destination.call_count==0
                preview=client.get('/api/lead-management/share/slack/preview/leads/LEAD-SHARE').json()
                assert len(preview['record']['description'])==201
                assert client.post(share_url,json={'notes':'Fixture note'}).status_code==200
                assert shared_webhook.call_count==1
                assert 'Notes from Fixture' in str(shared_webhook.call_args.args[1])
                shared_webhook.return_value={'httpStatus':500,'ok':False,'response':'Fixture failure'}
                assert client.post(share_url,json={}).status_code==502
                assert client.post('/api/lead-management/share/slack/leads/LEAD-MISSING',json={}).status_code==404
                assert client.post(share_url,json={'destination':{'kind':'channel','id':'C1'}}).status_code==409
                assert client.get(prefix+'/workspace').json()['workspace'] is None
                assert client.post(prefix+'/workspace/test').status_code==409
                connected=client.post(prefix+'/workspace',json={'botToken':'xoxb-fixture-secret'})
                assert connected.status_code==200,connected.text
                assert 'xoxb-' not in connected.text and 'xoxb-' not in client.get(prefix+'/workspace').text
                assert client.post(prefix+'/workspace/test').status_code==200
                assert client.post(share_url,json={'destination':{'kind':'channel','id':'C1'}}).status_code==200
                assert shared_destination.call_args.args[0]=='xoxb-fixture-secret'
                refreshed=client.post(prefix+'/directory/refresh')
                assert refreshed.status_code==200,refreshed.text
                assert refreshed.json()['channelCount']==2 and refreshed.json()['userCount']==2
                assert len(client.get(prefix+'/directory?kind=channel').json()['items'])==2
                assert len(client.get(prefix+'/directory?kind=user').json()['items'])==1
                share='/api/lead-management/share-slack'
                assert client.get(share+'/workspace-status').json()['hasBotToken']
                assert client.get(share+'/my-status').json()=={'connected':False}
                assert len(client.get(share+'/directory').json()['items'])==2
                assert client.get(prefix+'/my-directory').status_code==409
                with fixture_session(tenant_a) as session:
                    session.execute(text("INSERT INTO slack_user_link(tenant_id,app_user_id,slack_user_id,slack_team_id,user_token,scopes) VALUES (:tenant,:user,'U1','T1','xoxp-fixture-secret','channels:read')"),dict(tenant=tenant_a,user=current.user_id))
                assert client.post(share_url,json={'destination':{'kind':'user','id':'U1'}}).status_code==200
                assert shared_destination.call_args.args[0]=='xoxp-fixture-secret'
                personal=client.get(share+'/directory')
                assert personal.status_code==200,personal.text
                assert [row['id'] for row in personal.json()['items']]==['C1']
                assert 'token' not in client.get(share+'/my-status').text and 'scopes' not in client.get(share+'/my-status').text
                assert client.get(prefix+'/my-status').json()['link']['scopes']=='channels:read'
                # Removed channels/users must disappear after a complete refresh.
                directory.side_effect=lambda token,kind:[]
                assert client.post(prefix+'/directory/refresh').status_code==200
                assert client.get(prefix+'/directory').json()['items']==[]
                assert client.get(prefix+'/directory?kind=user').json()['items']==[]
                def replace_token(token,kind):
                    if kind=='user':
                        with fixture_session(tenant_a) as session:session.execute(text("UPDATE slack_workspace SET bot_token='xoxb-replaced' WHERE tenant_id=:tenant"),dict(tenant=tenant_a))
                    return channels if kind=='channel' else members
                directory.side_effect=replace_token
                assert client.post(prefix+'/directory/refresh').status_code==409
                assert client.get(prefix+'/directory').json()['items']==[]
                current=users[1]
                assert client.post(share_url,json={}).status_code==409
                assert client.post(target_url,json={'surface':'leads','webhookUrl':payload['webhookUrl']}).status_code==200
                assert client.get('/api/lead-management/share/slack/preview/leads/LEAD-SHARE').status_code==404
                assert client.post(share_url,json={}).status_code==404
                assert client.get(prefix+'/rules').json()['rules']==[]
                assert client.get(prefix+'/deliveries').json()['deliveries']==[]
                assert client.get(prefix+'/workspace').json()['workspace'] is None
                assert client.get(share+'/workspace-status').json()['hasBotToken'] is False
                assert client.get(share+'/my-status').json()['connected'] is False
                assert client.get(share+'/directory').json()['items']==[]
                for method,suffix,body in [('PATCH','',{'name':'Forbidden'}),('DELETE','',None),('POST','/test',None)]:
                    assert client.request(method,rule_url+suffix,json=body).status_code==404
                current=users[0]
                assert client.delete(rule_url).status_code==200
                assert client.delete(rule_url).status_code==404
                assert client.delete(target_url+'/leads').status_code==200
                assert client.get(target_url).json()['targets'][0]['id'] is None
                print('Slack sharing: all surface previews, field whitelist, no-send preview, webhook/user/bot precedence, delivery failure and tenant isolation passed')
                print('Slack rules: CRUD, selected-rule-only test, disabled/filter skip without stale result, delivery history and tenant isolation passed')
                print('Slack sharing settings: complete field catalog, defaults, empty selection, upsert and validation passed')
                print('Slack workspace: masked responses, bot/user identity scopes, membership filtering, directory refresh and stale-token protection passed')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All TEMP changes rolled back; all Slack calls mocked; no messages or real configuration changes sent.')
