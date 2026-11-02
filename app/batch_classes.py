"""Schedule a batch's live classes from the LMS.

The LMS creates one recurring Zoom meeting for the batch (cloud recording on, batch code in the
topic) and stores every occurrence as a ZoomSession of that batch. Each class's cloud recording
is then matched to the batch by meeting ID and start time, with no manual linking.
"""
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from urllib.parse import quote, urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .auth import Principal, require_permission
from .database import lms_connection
from .zoom_client import zoom_post

router = APIRouter(prefix='/api/lms/zoom', tags=['Zoom'])
Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]
# Python weekday() (0=Monday) -> Zoom weekly_days (1=Sunday ... 7=Saturday).
ZOOM_DAY = {0: 2, 1: 3, 2: 4, 3: 5, 4: 6, 5: 7, 6: 1}


def batch_code(batch_id: int) -> str:
    """Short code put in every Zoom topic for this batch, e.g. [ARA-B6]."""
    return f'[ARA-B{batch_id}]'


class Schedule(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    accountId: str = Field(min_length=1, max_length=200)
    trainerId: str = Field(min_length=1, max_length=200)
    hostEmail: str = Field(default='', max_length=254)
    title: str = Field(default='', max_length=150)
    startDate: date
    endDate: date
    startTime: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    durationMinutes: int = Field(ge=15, le=480)
    weekdays: list[int] = Field(min_length=1, max_length=7)  # 0=Monday ... 6=Sunday
    timezone: str = Field(default='Asia/Kolkata', max_length=60)

    @model_validator(mode='after')
    def check(self):
        if self.endDate < self.startDate:
            raise ValueError('End date must be on or after the start date')
        if any(d not in range(7) for d in self.weekdays):
            raise ValueError('Invalid weekday')
        try:
            ZoneInfo(self.timezone)
        except Exception:
            raise ValueError('Unknown timezone') from None
        return self


def occurrences(body: Schedule) -> list[datetime]:
    """Local class start times between the dates on the chosen weekdays."""
    zone = ZoneInfo(body.timezone)
    hour, minute = map(int, body.startTime.split(':'))
    days, day = [], body.startDate
    while day <= body.endDate:
        if day.weekday() in body.weekdays:
            days.append(datetime.combine(day, time(hour, minute), zone))
        day += timedelta(days=1)
    return days


@router.post('/batches/{batch_id}/schedule', status_code=201)
def schedule_classes(batch_id: int, body: Schedule, principal: Admin):
    starts = occurrences(body)
    if not starts:
        raise HTTPException(400, 'No class days fall between those dates')
    if len(starts) > 60:
        raise HTTPException(400, 'Zoom allows up to 60 classes per recurring meeting; shorten the date range')
    with lms_connection() as db:
        batch = db.execute('''SELECT b.id,b.name,b."trainingProgramId",b.status::text AS status FROM "TrainingBatch" b
            JOIN "TrainingProgram" p ON p.id=b."trainingProgramId" WHERE b.id=%s AND NOT p.archived''', (batch_id,)).fetchone()
        if not batch or batch['status'] not in ('UPCOMING', 'RUNNING'):
            raise HTTPException(409, 'Choose an upcoming or running batch')
        account = db.execute('SELECT status FROM "ZoomAccount" WHERE id=%s', (body.accountId,)).fetchone()
        if not account or account['status'] != 'CONNECTED':
            raise HTTPException(409, 'Choose a connected Zoom account')
        if not db.execute('''SELECT 1 FROM "TrainerProfile" t WHERE t."userId"=%s AND t.active AND (
              EXISTS (SELECT 1 FROM "TrainerBatchAssignment" WHERE "trainerId"=t."userId" AND "trainingBatchId"=%s)
              OR EXISTS (SELECT 1 FROM "TrainerProgramAssignment" WHERE "trainerId"=t."userId" AND "trainingProgramId"=%s))''',
                (body.trainerId, batch_id, batch['trainingProgramId'])).fetchone():
            raise HTTPException(409, 'Choose a trainer assigned to this batch')
    code = batch_code(batch_id)
    topic = f"{(body.title or batch['name'])[:110]} {code}"
    last = starts[-1].astimezone(timezone.utc)
    host = quote(body.hostEmail or 'me', safe='@.')
    meeting = zoom_post(body.accountId, f'/users/{host}/meetings', {
        'topic': topic, 'type': 8, 'timezone': body.timezone, 'duration': body.durationMinutes,
        'start_time': starts[0].strftime('%Y-%m-%dT%H:%M:%S'),
        'agenda': f"Live classes for {batch['name']} {code}. Created by the Ara Solutions LMS.",
        'recurrence': {'type': 2, 'repeat_interval': 1,
                       'weekly_days': ','.join(str(ZOOM_DAY[d]) for d in sorted(set(body.weekdays))),
                       'end_date_time': (last + timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ')},
        'settings': {'auto_recording': 'cloud', 'join_before_host': False, 'waiting_room': True,
                     'mute_upon_entry': True, 'host_video': True, 'participant_video': False},
    })
    join = urlparse(meeting.get('join_url', ''))
    if join.scheme != 'https' or not (join.hostname or '').endswith('zoom.us'):
        raise HTTPException(502, 'Zoom returned an unexpected join link')
    items = [o for o in meeting.get('occurrences', []) if o.get('status', 'available') == 'available'] or \
        [{'occurrence_id': None, 'start_time': meeting.get('start_time'), 'duration': body.durationMinutes}]
    with lms_connection() as db:
        for item in items:
            start = datetime.fromisoformat(str(item['start_time']).replace('Z', '+00:00'))
            start = start.astimezone(timezone.utc).replace(tzinfo=None)
            db.execute('''INSERT INTO "ZoomSession" (id,"accountId","trainingBatchId","trainerId",title,"meetingId","occurrenceId",
                  "scheduledStart","durationMinutes","hostId","joinUrl","createdBy","createdAt","updatedAt")
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now(),now())''',
                (uuid4().hex, body.accountId, batch_id, body.trainerId, topic, str(meeting['id']),
                 item.get('occurrence_id'), start, item.get('duration') or body.durationMinutes,
                 meeting.get('host_id'), meeting['join_url'], principal.subject))
    return {'message': f'{len(items)} classes scheduled', 'meetingId': str(meeting['id']), 'classes': len(items),
            'topic': topic, 'joinUrl': meeting['join_url']}
