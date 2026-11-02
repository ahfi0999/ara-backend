import os
from contextlib import contextmanager
from types import SimpleNamespace
import pytest
from sqlalchemy.orm import Session
from app.orm import engine
from app.lead_management import summary


def test_attendance_and_overdue_alerts_are_tenant_scoped_and_ignore_ineligible_records(monkeypatch):
    if os.getenv('DASHBOARD_DB_TESTS') != '1':
        pytest.skip('Opt-in isolated PostgreSQL test')
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            for sql in [
                'CREATE TEMP TABLE party (id text,tenant_id text,email text) ON COMMIT DROP',
                'CREATE TEMP TABLE party_role (party_id text,tenant_id text,role text,valid_to date) ON COMMIT DROP',
                'CREATE TEMP TABLE batch_session (id text,tenant_id text,status text,session_date date) ON COMMIT DROP',
                'CREATE TEMP TABLE attendance (party_id text,tenant_id text,batch_session_id text,status text) ON COMMIT DROP',
                'CREATE TEMP TABLE work_item (id text,tenant_id text,party_id text,number text) ON COMMIT DROP',
                'CREATE TEMP TABLE lead_task (id text,tenant_id text,work_item_id text,kind text,status text,title text,due_at timestamptz) ON COMMIT DROP',
                """INSERT INTO party VALUES ('p1','one','test@example.test'),('p2','two','test@example.test')""",
                """INSERT INTO party_role VALUES ('p1','one','learner',NULL),('p2','two','learner',NULL),
                    ('lead1','one','lead',NULL),('deleted','one','lead',CURRENT_DATE),('lead2','two','lead',NULL)""",
                """INSERT INTO batch_session VALUES ('s1','one','delivered',CURRENT_DATE-1),
                    ('s2','one','planned',CURRENT_DATE-1),('s3','one','delivered',CURRENT_DATE+1),
                    ('s4','one','delivered',CURRENT_DATE-1),('s5','one','delivered',CURRENT_DATE-1),
                    ('s6','one','delivered',CURRENT_DATE-1),
                    ('other','two','delivered',CURRENT_DATE-1)""",
                """INSERT INTO attendance VALUES ('p1','one','s1','present'),('p1','one','s4','late'),
                    ('p1','one','s5','absent'),('p1','one','s6','excused'),
                    ('p1','one','s2','absent'),('p1','one','s3','absent'),('p2','two','other','absent')""",
                """INSERT INTO work_item VALUES ('w1','one','lead1','LEAD-1'),('w2','one','deleted','LEAD-2'),
                    ('w3','two','lead2','LEAD-3')""",
                """INSERT INTO lead_task VALUES
                    ('t1','one','w1','follow_up','open','Overdue',now()-interval '1 day'),
                    ('t2','one','w1','follow_up','done','Completed',now()-interval '1 day'),
                    ('t3','one','w1','follow_up','open','Future',now()+interval '1 day'),
                    ('t4','one','w2','follow_up','open','Deleted lead',now()-interval '1 day'),
                    ('t5','two','w3','follow_up','open','Other tenant',now()-interval '1 day')""",
            ]:
                connection.exec_driver_sql(sql)
            @contextmanager
            def session(tenant):
                with Session(connection, join_transaction_mode='create_savepoint') as db:
                    with db.begin():
                        yield db
            monkeypatch.setattr(summary, 'tenant_session', session)
            user = SimpleNamespace(tenant_id='one')
            attendance = summary.lms_attendance(user, 'test@example.test')
            assert attendance['matched'] is True
            assert attendance['counts'] == dict(present=1, late=1, absent=1, excused=1)
            assert attendance['percentage'] == 67
            alerts = summary.dashboard_alerts(user)
            assert alerts['count'] == 1 and alerts['items'][0]['title'] == 'Overdue'
        finally:
            transaction.rollback()
