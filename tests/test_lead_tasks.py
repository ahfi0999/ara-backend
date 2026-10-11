from datetime import date
import pytest
from pydantic import ValidationError
from app.lead_management.tasks import TaskCreate,TaskPatch
from app.lead_management.batch_sessions import expand_sessions


@pytest.mark.parametrize('body',[{'durationMin':0},{'durationMin':1441},{'title':' '},{'dueAt':None},{'status':'invalid'},{'allDay':'false'}])
def test_task_patch_rejects_invalid_schedule_values(body):
    with pytest.raises(ValidationError):TaskPatch.model_validate(body)


def test_create_accepts_existing_lead_aliases():
    for field in ['lead','leadId','leadNumber']:
        task=TaskCreate.model_validate({field:'LEAD-1','title':'Call','dueAt':'2026-10-12T10:00:00Z'})
        assert task.lead=='LEAD-1' and task.kind=='follow_up'


def test_batch_calendar_uses_ist_and_party_identity_with_date_clamping():
    cohort={'id':'cohort','name':'Batch','courseName':'Course','startDate':date(2026,10,12),'endDate':date(2026,10,14),
            'daysOfWeek':['mon','wed'],'startTime':'09:00:00','endTime':'10:00:00',
            'trainerId':'party-trainer','coTrainerId':'party-other','trainerName':'Trainer','coTrainerName':'Other'}
    result=expand_sessions([cohort],'party-trainer',date(2026,10,1),date(2026,10,31))
    assert len(result)==2
    assert result[0]['startAt']=='2026-10-12T03:30:00.000Z'
    assert result[1]['endAt']=='2026-10-14T04:30:00.000Z'
    assert all(row['isTrainer'] and not row['isCoTrainer'] for row in result)
