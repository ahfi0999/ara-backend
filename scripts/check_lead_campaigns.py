"""Campaign queue operations on TEMP tables; delivery worker never runs."""
from contextlib import contextmanager
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.lead_management import database,identity,campaigns,triggers

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ('party','party_role','app_user','work_item','lead','wa_template','campaign','campaign_recipient','campaign_trigger','campaign_trigger_fire'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            defaults=connection.execute(text("""SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
                JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relnamespace=pg_my_temp_schema()
                AND pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'""")).all()
            for index,(table,column) in enumerate(defaults):
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE fixture_serial_{index}')
                connection.exec_driver_sql(f'''ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT nextval('pg_temp.fixture_serial_{index}')''')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=str(uuid4()),email='fixture@example.test',name='Fixture',role='admin',active=True) for _ in range(2)]
            current=users[0];app.dependency_overrides[identity.resolve_identity]=lambda:current
            sid='HX'+'1'*32
            leads=[]
            for user in users:
                with fixture_session(user.tenant_id) as session:
                    actor=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Fixture operator') RETURNING id"),dict(tenant=user.tenant_id))
                    session.execute(text("INSERT INTO app_user(id,tenant_id,party_id,email,name,role) VALUES (:id,:tenant,:party,:email,'Fixture','admin')"),dict(id=user.user_id,tenant=user.tenant_id,party=actor,email=user.email))
                    session.execute(text("INSERT INTO wa_template(tenant_id,content_sid,friendly_name,approval_status,language) VALUES (:tenant,:sid,'Fixture','approved','en')"),dict(tenant=user.tenant_id,sid=sid))
                    for index in range(3):
                        party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,city,phone) VALUES (:tenant,'person',:name,:city,'+919876543210') RETURNING id"),dict(tenant=user.tenant_id,name=f'Fixture {index}',city='Bengaluru' if index<2 else 'Hyderabad'))
                        work=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,:number,'lead',:party) RETURNING id"),dict(tenant=user.tenant_id,number=f'LEAD-CAMP-{index}',party=party))
                        session.execute(text("INSERT INTO lead(tenant_id,work_item_id,score,value) VALUES (:tenant,:work,:score,149000)"),dict(tenant=user.tenant_id,work=work,score=50+index))
                        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role,valid_to) VALUES (:tenant,:party,'lead',CASE WHEN :index=2 THEN CURRENT_DATE ELSE NULL END)"),dict(tenant=user.tenant_id,party=party,index=index))
                        if user==users[0]:leads.append((party,work))
            with patch.object(campaigns,'tenant_session',fixture_session),patch.object(campaigns,'configured'):
                client=TestClient(app);url='/api/lead-management/campaigns'
                audience={'combinator':'and','rules':[{'fieldKey':'city','operator':'is','value':'Bengaluru'},{'fieldKey':'score','operator':'gte','value':50}]}
                assert len(client.get(url+'/audience-fields').json()['fields'])==24
                result=client.post(url+'/preview',json={'audience':audience});assert result.status_code==200,result.text
                assert result.json()['count']==2
                assert client.post(url+'/preview',json={'audience':{'rules':[{'fieldKey':'unrecognized','operator':'is','value':'x'}]}}).status_code==422
                created=client.post(url,json={'name':'Fixture campaign','contentSid':sid,'audience':audience});assert created.status_code==200,created.text
                campaign=created.json()['id'];path=url+'/'+campaign
                assert client.get(path).json()['campaign']['status']=='draft'
                first=client.post(path+'/schedule');assert first.status_code==200,first.text
                assert first.json()['inserted']==2
                assert client.post(path+'/schedule').json()['inserted']==0
                assert len(client.get(path+'/recipients').json()['recipients'])==2
                assert client.get(url).json()['campaigns'][0]['pendingCount']==2
                assert client.post(path+'/pause').json()['status']=='paused'
                assert client.post(path+'/schedule').status_code==400
                assert client.post(path+'/resume').json()['status']=='running'
                assert client.post(path+'/cancel').json()['status']=='cancelled'
                assert client.post(path+'/resume').status_code==400
                trigger=client.post(url+'/triggers',json={'name':'Fixture trigger','eventType':'lead.created','contentSid':sid,'enabled':True,'condition':{'source':'web'},'variableBindings':{'1':'first'}})
                assert trigger.status_code==200,trigger.text
                trigger_id=trigger.json()['id'];trigger_url=url+'/triggers/'+trigger_id
                with fixture_session(current.tenant_id) as session:
                    party,work=leads[0]
                    assert triggers.evaluate_triggers(session,current.tenant_id,dict(type='lead.created',partyId=party,workItemId=work,source='web'))=={'fired':1}
                    assert triggers.evaluate_triggers(session,current.tenant_id,dict(type='lead.created',partyId=party,workItemId=work,source='web'))=={'fired':0}
                updated=client.patch(trigger_url,json={'variableBindings':{'1':'second'},'enabled':False});assert updated.status_code==200,updated.text
                with fixture_session(current.tenant_id) as session:
                    bindings=session.scalar(text('SELECT c.content_variable_bindings FROM campaign c JOIN campaign_trigger t ON t.auto_campaign_id=c.id WHERE t.id=:id'),dict(id=trigger_id))
                    assert bindings=={'1':'second'}
                listed=client.get(url+'/triggers/list').json()['triggers'][0];assert listed['totalFires']==1 and not listed['enabled']
                current=users[1]
                assert client.get(url).json()['campaigns']==[]
                assert client.get(path).status_code==404
                assert client.post(path+'/schedule').status_code==404
                assert client.get(path+'/recipients').json()['recipients']==[]
                assert client.patch(trigger_url,json={'enabled':True}).status_code==404
                assert client.delete(trigger_url).status_code==200
                current=users[0]
                assert len(client.get(url+'/triggers/list').json()['triggers'])==1
                assert client.delete(trigger_url).status_code==200
                assert client.get(url+'/triggers/list').json()['triggers']==[]
                print('Campaigns: bound audience filters, live-lead scope, approved templates, idempotent scheduling, transitions/counts, trigger cooldown/binding updates and tenant isolation passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All campaign queues rolled back in TEMP tables; no worker ran and no messages sent.')
