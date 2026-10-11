"""Existing-schema template writes on rolled-back TEMP data; provider mocked."""
from contextlib import contextmanager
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
from app.lead_management import database,identity,templates


@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session


try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            connection.exec_driver_sql('CREATE TEMP TABLE wa_template (LIKE public.wa_template INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            connection.exec_driver_sql('ALTER TABLE wa_template ENABLE ROW LEVEL SECURITY')
            connection.exec_driver_sql('ALTER TABLE wa_template FORCE ROW LEVEL SECURITY')
            connection.exec_driver_sql('CREATE POLICY fixture_tenant ON wa_template USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=str(uuid4()),email='fixture@example.test',name='Fixture',role='admin',active=True) for _ in range(2)]
            current=users[0]
            app.dependency_overrides[identity.resolve_identity]=lambda:current
            sid='HX'+'1'*32;url='/api/lead-management/templates'
            item=dict(sid=sid,friendlyName='Fixture',language='en',types={'twilio/text':{'body':'Hello {{1}}'}},variables={'1':'Fixture'})
            with patch.object(templates,'tenant_session',fixture_session),patch.object(templates.provider,'list_templates',return_value=[item]) as listing,patch.object(templates.provider,'fetch_approval',return_value={'status':'approved','category':'UTILITY'}) as approval,patch.object(templates.provider,'fetch_template',return_value=item) as fetch,patch.object(templates.provider,'create_template',return_value=item) as create,patch.object(templates.provider,'submit',return_value={'status':'received','category':'UTILITY'}) as submit:
                client=TestClient(app)
                response=client.get(url)
                assert response.status_code==200,response.text
                row=response.json()['templates'][0]
                assert row['approvalStatus']=='approved' and row['variables']=={'names':['1'],'samples':{'1':'Fixture'}}
                assert listing.call_count==1
                assert client.get(url).status_code==200 and listing.call_count==1
                assert client.get(url+'?status=rejected').json()['templates']==[]
                assert client.post(url+'/sync').json()=={'ok':True,'count':1,'errors':0}
                assert client.get(url+'/'+sid).json()['template']['id']==row['id']
                assert fetch.call_count==0
                created=client.post(url,json={'friendlyName':'Fixture','types':item['types']})
                assert created.status_code==200,created.text
                assert created.json()['template']['approvalStatus']=='draft'
                result=client.post(url+'/'+sid+'/submit',json={'category':'utility','name':'fixture'})
                assert result.status_code==200,result.text
                assert result.json()['template']['approvalStatus']=='pending' and submit.call_count==1
                with fixture_session(current.tenant_id) as session:session.execute(text("UPDATE wa_template SET synced_at=now()-interval '20 minutes'"))
                assert client.get(url+'/'+sid).json()['template']['approvalStatus']=='approved'
                fetch.side_effect=HTTPException(502,'Fixture failure')
                assert client.post(url+'/'+sid+'/submit',json={'category':'UTILITY','name':'fixture'}).status_code==502
                assert submit.call_count==1
                fetch.side_effect=None;fetch.return_value=None
                assert client.post(url+'/'+sid+'/submit',json={'category':'UTILITY','name':'fixture'}).status_code==404
                listing.side_effect=templates.provider.NotConfigured()
                assert len(client.get(url+'?refresh=1').json()['templates'])==1
                assert client.post(url+'/sync').status_code==503
                current=users[1]
                assert client.get(url).json()['templates']==[]
                assert client.get(url+'/'+sid).status_code==404
                current=users[0]
                assert templates.read(current.tenant_id,sid)['approvalStatus']=='approved'
                assert client.get(url+'/bad-sid').status_code==422
                print('Templates: cache freshness/filtering, atomic upsert, ordered variables, draft/create, pending submit, refresh, provider failure preservation and tenant isolation passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('TEMP data rolled back; Twilio calls mocked; no real templates created or submitted.')
