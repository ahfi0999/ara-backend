import os
from contextlib import contextmanager
from uuid import uuid4
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app import learning_playback as playback
from app.auth import Principal


def test_ranges_count_unique_coverage_not_replays_or_seeks():
    assert playback.merge_ranges([[0,10],[0,10],[90,100],[5,15]],100) == [[0,15],[90,100]]


@pytest.mark.parametrize('change', [dict(position=101,duration=99),dict(watchedSeconds=-1),dict(ranges=[[0,90]],watchedSeconds=1),dict(position=float('nan')),dict(userId='somebody-else')])
def test_invalid_or_spoofed_telemetry_is_rejected(change):
    values=dict(sessionId=uuid4(),sequence=1,position=10,duration=100,watchedSeconds=10,ranges=[[0,10]])
    with pytest.raises(ValidationError): playback.Heartbeat(**dict(values,**change))


@pytest.fixture
def database(monkeypatch):
    if os.getenv('PLAYBACK_DB_TESTS') != '1': pytest.skip('Opt-in rollback-only development DB test')
    from app.orm import engine
    from app.database import CoreConnection
    from app import portals, reports
    with engine().connect() as connection:
        transaction=connection.begin()
        try:
            db=CoreConnection(connection)
            assert 'dev' in db.execute('select current_database() as name').fetchone()['name']
            @contextmanager
            def current(): yield db
            for module in (playback,portals,reports): monkeypatch.setattr(module,'lms_connection',current)
            topic=db.execute('''SELECT t.id,m."trainingProgramId" AS program FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId"
                JOIN "TrainingProgram" p ON p.id=m."trainingProgramId" WHERE NOT p.archived AND t."videoLink" IS NOT NULL LIMIT 1''').fetchone()
            assert topic
            users=[]
            for _ in range(2):
                subject='playback-rollback-'+uuid4().hex
                db.execute('INSERT INTO "User" (id,name,email) VALUES (%s,%s,%s)',(subject,'Rollback learner',subject+'@example.invalid'))
                db.execute('INSERT INTO "Enrollment" ("userId","trainingProgramId","updatedAt") VALUES (%s,%s,now())',(subject,topic['program']))
                users.append(Principal(subject=subject,permissions=frozenset({'read:my-training'})))
            yield db,topic,users
        finally: transaction.rollback()


def send(db,topic,user,session,sequence,start,end,seconds=None):
    db.execute('''UPDATE "LearningPlaybackSession" SET "lastSeen"=clock_timestamp()-interval '15 seconds' WHERE "userId"=%s''',(user.subject,))
    return playback.save_playback(topic['id'],playback.Heartbeat(sessionId=session,sequence=sequence,position=end,
        duration=100,watchedSeconds=end-start if seconds is None else seconds,ranges=[[start,end]] if end>start else []),user)


def test_resume_dedup_completion_reports_and_user_isolation(database):
    from app import portals,reports
    db,topic,(user,other)=database
    before=reports.reports()['analytics']['totalWatchHours']
    session=playback.start_playback(topic['id'],user)['sessionId']
    first=send(db,topic,user,session,1,0,10)
    assert first['secondsWatched']==10 and first['lastPositionSec']==10
    assert send(db,topic,user,session,1,0,10)['secondsWatched']==10
    assert playback.read_playback(topic['id'],other)['secondsWatched']==0
    # Rewatch adds actual time, but not unique completion coverage.
    assert send(db,topic,user,session,2,0,10)['status']=='IN_PROGRESS'
    for seq,start in enumerate(range(10,90,10),3): send(db,topic,user,session,seq,start,start+10)
    final=playback.read_playback(topic['id'],user)
    assert final['status']=='COMPLETED' and final['secondsWatched']==100 and final['lastPositionSec']==90
    detail=portals.trainee_progress(user.subject,topic['program'])
    assert detail['topicsCompleted']==1
    assert detail['progressPct']==int(100/detail['topicCount'])
    assert detail['hoursWatched']==0.03
    dashboard=portals.trainee_dashboard(user.subject)
    assert dashboard['stats']['secondsWatched'] == 100
    assert dashboard['resume'] is None or dashboard['resume']['lastPositionSec']==90
    assert reports.reports()['analytics']['totalWatchHours'] >= before


def test_seek_does_not_complete_and_second_device_owns_session(database):
    db,topic,(user,other)=database
    old=playback.start_playback(topic['id'],user)['sessionId']
    result=send(db,topic,user,old,1,99,100,seconds=1)
    assert result['status']=='IN_PROGRESS'
    new=playback.start_playback(topic['id'],user)['sessionId']
    with pytest.raises(HTTPException) as error: send(db,topic,user,old,2,0,10)
    assert error.value.status_code==409
    assert send(db,topic,user,new,1,0,10)['secondsWatched']==11
    other_session=playback.start_playback(topic['id'],other)['sessionId']
    assert send(db,topic,other,other_session,1,0,10)['secondsWatched']==10
    assert playback.read_playback(topic['id'],user)['secondsWatched']==11


def test_expired_cancelled_or_unenrolled_cannot_write(database):
    db,topic,(user,other)=database
    session=playback.start_playback(topic['id'],user)['sessionId']
    db.execute('''UPDATE "Enrollment" SET "expiresAt"=now()-interval '1 second' WHERE "userId"=%s''',(user.subject,))
    with pytest.raises(HTTPException) as error: send(db,topic,user,session,1,0,10)
    assert error.value.status_code==403
    stranger=Principal(subject='not-enrolled',permissions=frozenset({'read:my-training'}))
    with pytest.raises(HTTPException): playback.start_playback(topic['id'],stranger)


def test_server_clock_bounds_watch_time(database):
    db,topic,(user,_)=database
    session=playback.start_playback(topic['id'],user)['sessionId']
    result=playback.save_playback(topic['id'],playback.Heartbeat(sessionId=session,sequence=1,
        position=100,duration=100,watchedSeconds=60,ranges=[[0,100]]),user)
    assert result['secondsWatched'] < 10 and result['status']=='IN_PROGRESS'


def test_playback_requires_learner_permission_before_database(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.auth import authenticate
    app.dependency_overrides[authenticate] = lambda: Principal(subject='trainer',permissions=frozenset({'read:assigned-training'}))
    try:
        with TestClient(app) as client:
            assert client.get('/api/lms/trainee/lessons/1/playback').status_code == 403
            assert client.post('/api/lms/trainee/lessons/1/playback/session').status_code == 403
    finally: app.dependency_overrides.clear()


def test_replaced_video_restarts_tracking_instead_of_blocking(database):
    db,topic,(user,_)=database
    session=playback.start_playback(topic['id'],user)['sessionId']
    send(db,topic,user,session,1,0,40)
    db.execute('''UPDATE "LearningPlaybackSession" SET "lastSeen"=clock_timestamp()-interval '15 seconds' WHERE "userId"=%s''',(user.subject,))
    # The trainer swapped in a 300-second video: the save succeeds and old coverage is dropped.
    saved=playback.save_playback(topic['id'],playback.Heartbeat(sessionId=session,sequence=2,position=10,
        duration=300,watchedSeconds=10,ranges=[[0,10]]),user)
    assert saved['videoDurationSec']==300 and saved['lastPositionSec']==10 and saved['status']=='IN_PROGRESS'
