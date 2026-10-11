"""Persisted run steps, independent of model I/O transactions."""
import json
from contextlib import contextmanager
from fastapi import HTTPException
from sqlalchemy import text
from .database import tenant_session


def enabled(session,tenant,key):
    value=session.scalar(text('SELECT enabled FROM agent WHERE tenant_id=:tenant AND key=:key'),dict(tenant=tenant,key=key))
    if value is None:raise HTTPException(404,'Agent not found')
    if not value:raise HTTPException(409,'This agent is disabled')


class Run:
    def __init__(self,tenant,key,target,steps):
        self.tenant=tenant;self.steps=[dict(label=label,state='active' if i==0 else 'queued') for i,label in enumerate(steps)]
        with tenant_session(tenant) as session:
            enabled(session,tenant,key)
            number='RUN-'+str(session.scalar(text("SELECT nextval('seq_run')")))
            self.id=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,state) VALUES (:tenant,:number,'agent_run','running') RETURNING id"),dict(tenant=tenant,number=number))
            session.execute(text('''INSERT INTO agent_run(tenant_id,work_item_id,agent_key,run_id,status,target,live,steps)
                VALUES (:tenant,:id,:key,:number,'running',:target,true,CAST(:steps AS jsonb))'''),dict(tenant=tenant,id=self.id,key=key,number=number,target=target,steps=json.dumps(self.steps)))

    def done(self,index,detail=None):
        self.steps[index]['state']='done'
        if detail:self.steps[index]['detail']=detail[:200]
        if index+1<len(self.steps):self.steps[index+1]['state']='active'
        with tenant_session(self.tenant) as session:
            session.execute(text('UPDATE agent_run SET steps=CAST(:steps AS jsonb) WHERE tenant_id=:tenant AND work_item_id=:id'),dict(tenant=self.tenant,id=self.id,steps=json.dumps(self.steps)))

    def finish(self,failed=False):
        for step in self.steps:
            if step['state']=='active':step.update(state='failed' if failed else 'done',**(dict(detail='Run could not be completed') if failed else {}))
        status='failed' if failed else 'completed'
        with tenant_session(self.tenant) as session:
            params=dict(tenant=self.tenant,id=self.id,status=status,steps=json.dumps(self.steps))
            session.execute(text('UPDATE agent_run SET status=:status,live=false,finished_at=now(),steps=CAST(:steps AS jsonb) WHERE tenant_id=:tenant AND work_item_id=:id'),params)
            session.execute(text('UPDATE work_item SET state=:status WHERE tenant_id=:tenant AND id=:id'),params)


@contextmanager
def running(tenant,key,target,steps):
    run=Run(tenant,key,target,steps)
    try:
        yield run
        run.finish()
    except Exception:
        run.finish(failed=True)
        raise
