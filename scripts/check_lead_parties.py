"""Duplicate scanning/merging on TEMP tables, including full rollback checks."""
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
from app.lead_management import database,identity,parties,party_merge,jobs

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=sorted({table for table,_ in party_merge.EDGES}|{'activity','party_match_rule'})
            for table in tables:
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                if table!='calendar_invitee':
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
            with ExitStack() as stack:
                for module in (parties,party_merge):stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                client=TestClient(app);url='/api/lead-management/parties'
                ids=[]
                for user in users:
                    with fixture_session(user.tenant_id) as session:
                        actor=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Fixture operator') RETURNING id"),dict(tenant=user.tenant_id))
                        session.execute(text("INSERT INTO app_user(id,tenant_id,party_id,email,name,role) VALUES (:id,:tenant,:party,:email,'Fixture','admin')"),dict(id=user.user_id,tenant=user.tenant_id,party=actor,email=user.email))
                        pair=[]
                        for name in ('Fixture Duplicate','Fixture Duplicate'):
                            party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,city) VALUES (:tenant,'person',:name,'Fixture City') RETURNING id"),dict(tenant=user.tenant_id,name=name));pair.append(party)
                            session.execute(text("INSERT INTO contact_point(tenant_id,party_id,kind,value,is_primary) VALUES (:tenant,:party,'email','duplicate@example.test',true)"),dict(tenant=user.tenant_id,party=party))
                        for kind in ('exact_email','e164_phone','fuzzy_name_city','exact_external_id'):
                            session.execute(text('INSERT INTO party_match_rule(tenant_id,name,kind,enabled) VALUES (:tenant,:kind,:kind,true)'),dict(tenant=user.tenant_id,kind=kind))
                        ids.append(pair)
                scan=client.post(url+'/duplicates/scan');assert scan.status_code==200,scan.text
                assert scan.json()['inserted']==1
                assert client.post(url+'/duplicates/scan').json()['inserted']==0
                pending=client.get(url+'/duplicates').json()['candidates'];assert len(pending)==1
                candidate=pending[0]['id'];winner,loser=ids[0]
                current=users[1]
                assert client.get(url+'/duplicates').json()['candidates']==[]
                denied=client.post(url+'/merge',json={'winnerId':str(winner),'loserId':str(loser)})
                assert denied.status_code==404,denied.text
                assert client.post(url+'/duplicates/'+candidate+'/dismiss').status_code==200
                current=users[0]
                assert len(client.get(url+'/duplicates').json()['candidates'])==1
                body={'winnerId':str(winner),'loserId':str(loser),'candidateId':candidate,'note':'Fixture merge'}
                with fixture_session(current.tenant_id) as session:
                    for party,opt in ((winner,True),(loser,False)):
                        session.execute(text("INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,'email',:opt,'fixture')"),dict(tenant=current.tenant_id,party=party,opt=opt))
                    session.execute(text("INSERT INTO work_item(tenant_id,number,type,party_id,assignee_id) VALUES (:tenant,'LEAD-MERGE','lead',:party,:party)"),dict(tenant=current.tenant_id,party=loser))
                    session.execute(text("INSERT INTO media_folder(tenant_id,name,created_by) VALUES (:tenant,'Fixture folder',:party)"),dict(tenant=current.tenant_id,party=loser))
                    session.execute(text("INSERT INTO learner_profile(tenant_id,party_id) VALUES (:tenant,:party)"),dict(tenant=current.tenant_id,party=loser))
                assert client.post(url+'/merge',json=body).status_code==409
                with fixture_session(current.tenant_id) as session:
                    assert not session.scalar(text('SELECT is_merged FROM party WHERE id=:id'),dict(id=loser))
                    session.execute(text('UPDATE party_consent SET opt_in=false'))
                # Force a failure at the final audit write: all earlier updates must roll back.
                connection.exec_driver_sql("ALTER TABLE activity ADD CONSTRAINT fixture_reject_merge CHECK(verb <> 'Party merged')")
                failure=client.post(url+'/merge',json=body);assert failure.status_code==409,failure.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT party_id FROM work_item WHERE number='LEAD-MERGE'"))==loser
                    assert session.scalar(text('SELECT count(*) FROM party_merge_log'))==0
                    assert not session.scalar(text('SELECT is_merged FROM party WHERE id=:id'),dict(id=loser))
                connection.exec_driver_sql('ALTER TABLE activity DROP CONSTRAINT fixture_reject_merge')
                merged=client.post(url+'/merge',json=body);assert merged.status_code==200,merged.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT party_id FROM work_item WHERE number='LEAD-MERGE'"))==winner
                    assert session.scalar(text("SELECT created_by FROM media_folder WHERE name='Fixture folder'"))==winner
                    assert session.scalar(text('SELECT party_id FROM learner_profile'))==winner
                    assert session.scalar(text('SELECT count(*) FROM contact_point WHERE party_id=:party'),dict(party=winner))==2
                    assert session.scalar(text('SELECT count(*) FROM contact_point WHERE party_id=:party AND is_primary'),dict(party=winner))==1
                    assert session.scalar(text('SELECT count(*) FROM party_merge_log'))==1
                    assert session.scalar(text('SELECT merged_into_party_id FROM party WHERE id=:id'),dict(id=loser))==winner
                    assert session.scalar(text('SELECT count(*) FROM party_consent WHERE valid_to IS NULL'))==1
                assert len(client.get(url+'/duplicates?status=merged').json()['candidates'])==1
                assert client.post(url+'/merge',json=body).status_code==409
                current=users[1]
                assert client.post(url+'/duplicates/scan').json()['inserted']==1
                candidate_b=client.get(url+'/duplicates').json()['candidates'][0]['id']
                assert client.post(url+'/duplicates/'+candidate_b+'/dismiss').status_code==200
                assert len(client.get(url+'/duplicates?status=dismissed').json()['candidates'])==1
                from app.config import Settings
                with patch.object(jobs,'tenant_session',fixture_session),patch.object(jobs,'default_tenant',lambda:current.tenant_id),patch.object(jobs,'get_settings',return_value=Settings(_env_file=None,cron_secret='fixture')):
                    job=client.post('/api/lead-management/cron/dedup',headers={'Authorization':'Bearer fixture'})
                    assert job.status_code==200 and job.json()['ok'],job.text
                current=users[1].model_copy(update={'role':'advisor'})
                assert client.post(url+'/duplicates/scan').status_code==403
                assert client.post(url+'/merge',json=body).status_code==403
                print('Duplicates: scan idempotency, tenant isolation, review filters/dismissal, admin-only merge, consent conflict preservation, reparenting, primary contact precedence, merge audit and full late-failure rollback passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All duplicate/merge fixtures rolled back; no real parties merged.')
