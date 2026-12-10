"""Per-learner playback telemetry. Never accept a user ID from the browser."""
import json
import math
from typing import Annotated
from uuid import UUID, uuid4
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .auth import Principal, require_permission
from .database import lms_connection
from .trainee_access import access_restricted

router = APIRouter(prefix='/api/lms/trainee/lessons', tags=['Learning progress'])
Learner = Annotated[Principal, Depends(require_permission('read:my-training'))]


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    sessionId: UUID
    sequence: int = Field(ge=1, le=2147483647)
    position: float = Field(ge=0, le=604800)
    duration: float = Field(gt=0, le=604800)
    watchedSeconds: float = Field(ge=0, le=60)
    ranges: list[tuple[float, float]] = Field(default_factory=list, max_length=120)

    @model_validator(mode='after')
    def valid_ranges(self):
        if self.position > self.duration + 1:
            raise ValueError('Position exceeds duration')
        for start, end in self.ranges:
            if not math.isfinite(start + end) or start < 0 or end < start or end > self.duration + 1:
                raise ValueError('Invalid watched interval')
        if sum(b-a for a,b in self.ranges) > self.watchedSeconds * 2.1 + 0.5:
            raise ValueError('Playback coverage exceeds elapsed playback time')
        return self


def merge_ranges(ranges, duration):
    merged = []
    for start, end in sorted(ranges, key=lambda pair: (pair[0], pair[1])):
        start, end = max(0, start), min(duration, end)
        if end <= start:
            continue
        if merged and start <= merged[-1][1] + 0.05:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def authorize(db, subject, topic_id):
    # Lock all the learner's writes, even across different courses/devices.
    db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', ('learning:' + subject,))
    if access_restricted(db, subject):
        raise HTTPException(403, 'Training access is restricted')
    row = db.execute('''SELECT e.id, e."trainingProgramId", t."videoLink"
        FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"
        JOIN "Module" m ON m."trainingProgramId"=p.id JOIN "Topic" t ON t."modulesId"=m.id
        WHERE e."userId"=%s AND t.id=%s AND NOT p.archived
        AND e.status IN ('ACTIVE','COMPLETED') AND (e."expiresAt" IS NULL OR e."expiresAt">now())
        FOR UPDATE OF e''', (subject, topic_id)).fetchone()
    if not row or not row['videoLink']:
        raise HTTPException(403, 'An active enrollment in this video lesson is required')
    return row


def result(db, subject, topic_id):
    row = db.execute('''SELECT "lastPositionSec", "secondsWatched", status, "videoDurationSec"
        FROM "TopicProgress" WHERE "userId"=%s AND "topicId"=%s''', (subject, topic_id)).fetchone()
    return row or dict(lastPositionSec=0, secondsWatched=0, status='IN_PROGRESS', videoDurationSec=0)


@router.get('/{topic_id}/playback')
def read_playback(topic_id: int, principal: Learner):
    with lms_connection() as db:
        authorize(db, principal.subject, topic_id)
        return result(db, principal.subject, topic_id)


@router.post('/{topic_id}/playback/session')
def start_playback(topic_id: int, principal: Learner):
    with lms_connection() as db:
        enrollment = authorize(db, principal.subject, topic_id)
        session_id = uuid4()
        db.execute('''INSERT INTO "LearningPlaybackSession" ("userId","sessionId","topicId") VALUES (%s,%s,%s)
            ON CONFLICT ("userId") DO UPDATE SET "sessionId"=EXCLUDED."sessionId", "topicId"=EXCLUDED."topicId",
            sequence=0,"lastSeen"=clock_timestamp()''', (principal.subject, session_id, topic_id))
        db.execute('''INSERT INTO "TopicProgress" ("userId","topicId","trainingProgramId") VALUES (%s,%s,%s)
            ON CONFLICT ("userId","topicId") DO NOTHING''', (principal.subject, topic_id, enrollment['trainingProgramId']))
        return dict(result(db, principal.subject, topic_id), sessionId=str(session_id))


@router.post('/{topic_id}/playback')
def save_playback(topic_id: int, body: Heartbeat, principal: Learner):
    with lms_connection() as db:
        enrollment = authorize(db, principal.subject, topic_id)
        session = db.execute('''SELECT *, extract(epoch FROM clock_timestamp()-"lastSeen") AS elapsed
            FROM "LearningPlaybackSession" WHERE "userId"=%s FOR UPDATE''', (principal.subject,)).fetchone()
        if not session or str(session['sessionId']) != str(body.sessionId) or session['topicId'] != topic_id:
            raise HTTPException(409, 'Playback continued in another tab or device. Press play here to continue.')
        if body.sequence <= session['sequence']:
            return result(db, principal.subject, topic_id)  # lost-response retries do not add time twice
        previous = db.execute('''SELECT * FROM "TopicProgress" WHERE "userId"=%s AND "topicId"=%s FOR UPDATE''',
            (principal.subject, topic_id)).fetchone()
        duration = previous['videoDurationSec'] or body.duration
        if abs(duration - body.duration) > max(2, duration * 0.01):
            # The trainer replaced the lesson video. Old watched ranges describe a different video,
            # so track the new one from scratch; a lesson already completed stays completed.
            duration = body.duration
            previous = dict(previous, watchedRanges=[], watchRemainder=0)
        elapsed = max(0, float(session['elapsed']))
        credited = min(body.watchedSeconds, elapsed, 60)
        # Reject implausible coverage rather than counting a seek as watched content.
        incoming = body.ranges if body.watchedSeconds <= elapsed + 1 else []
        ranges = merge_ranges(previous['watchedRanges'] + incoming, duration)
        if len(ranges) > 20000:
            raise HTTPException(422, 'Too many playback intervals')
        complete = previous['status'] == 'COMPLETED' or sum(b-a for a,b in ranges) >= duration * 0.9
        watched = previous['watchRemainder'] + credited
        db.execute('''UPDATE "TopicProgress" SET "lastPositionSec"=%s,"secondsWatched"="secondsWatched"+%s,
            "watchRemainder"=%s,"watchedRanges"=%s::jsonb,"videoDurationSec"=%s,
            status=CASE WHEN %s THEN 'COMPLETED'::"ProgressStatus" ELSE status END,
            "completedAt"=CASE WHEN %s THEN COALESCE("completedAt",now()) ELSE "completedAt" END,"updatedAt"=now()
            WHERE "userId"=%s AND "topicId"=%s''',
            (math.floor(min(body.position,duration)),math.floor(watched),watched-math.floor(watched),json.dumps(ranges),duration,
             complete,complete,principal.subject,topic_id))
        db.execute('''UPDATE "LearningPlaybackSession" SET sequence=%s,"lastSeen"=clock_timestamp() WHERE "userId"=%s''',
            (body.sequence,principal.subject))
        counts = db.execute('''SELECT count(*) AS total,count(*) FILTER (WHERE r.status='COMPLETED') AS done
            FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId"
            LEFT JOIN "TopicProgress" r ON r."topicId"=t.id AND r."userId"=%s
            WHERE m."trainingProgramId"=%s''', (principal.subject,enrollment['trainingProgramId'])).fetchone()
        percent = math.floor(100 * counts['done'] / counts['total']) if counts['total'] else 0
        db.execute('''UPDATE "Enrollment" SET "progressPct"=%s,"startedAt"=COALESCE("startedAt",now()),"updatedAt"=now(),
            status=CASE WHEN %s=100 THEN 'COMPLETED'::"EnrollmentStatus" ELSE 'ACTIVE'::"EnrollmentStatus" END,
            "completedAt"=CASE WHEN %s=100 THEN COALESCE("completedAt",now()) ELSE NULL END WHERE id=%s''',
            (percent,percent,percent,enrollment['id']))
        if credited > 0:
            db.execute('''INSERT INTO "AppEvent" (type,"userId",data)
                SELECT 'TRAINING_PROGRAM_ACCESS',%s,%s::jsonb WHERE NOT EXISTS (
                  SELECT 1 FROM "AppEvent" WHERE "userId"=%s AND type='TRAINING_PROGRAM_ACCESS'
                  AND "createdAt">=date_trunc('day',now()))''',
                (principal.subject,json.dumps({'trainingProgramId':enrollment['trainingProgramId']}),principal.subject))
        return dict(result(db, principal.subject, topic_id), progressPct=percent)
