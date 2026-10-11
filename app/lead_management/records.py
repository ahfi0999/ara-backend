"""Lead detail response, including the shared party timeline and existing UI metadata."""
import json
from pathlib import Path
from fastapi import APIRouter
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import find_lead

router = APIRouter(prefix='/api/lead-management/records', tags=['Lead Management records'])
QUERIES = json.loads(Path(__file__).with_name('record_queries.json').read_text(encoding='utf-8'))
VISUALS = {'outreach':('magenta','spark'),'scoring':('violet','star'),'scheduler':('blue','clock'),
           'forecast':('ochre','chart'),'triage':('magenta','spark'),'onboarding':('ok','spark')}


@router.get('/{reference}')
def record(reference: str, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lead = find_lead(session, user, reference)
        params = {'tenant':user.tenant_id, 'work':lead['id'], 'party':lead['party_id']}
        def query(key):
            return [dict(row) for row in session.execute(text(QUERIES[key]), params).mappings()]
        rows = query('lead')
        if not rows:
            from fastapi import HTTPException
            raise HTTPException(404, 'Record not found')
        row = rows[0]
        attrs = {key:row.get(key) for key in ['stageLabel','timeZone','deliveryMode','leadStatus','sourceUrl',
            'scoreLabel','scoreDesc','description','feePaid','feeDue','dueDate','registeredDate','nextFollowupAt',
            'demoAttendedAt','visitedDate','visitingDate','paymentProofUrl']}
        attrs.update({key:row.get(column) for key,column in {'email':'partyEmail','phone':'partyPhone',
            'phoneCountryCode':'partyPhoneCountryCode','city':'partyCity','source':'sourceLabel','advisor':'advisorName'}.items()})
        attrs['signals'] = query('signals')
        attrs['nbaCard'] = {'confidence':row['nbaConfidence'],'headline':row['nbaHeadline'],'why':row['nbaWhy']} if row['nbaHeadline'] else None
        attrs['agentsOnLead'] = []
        for agent in query('agentsOnLead'):
            glyph,icon = VISUALS.get(agent['key'],('violet','star'))
            attrs['agentsOnLead'].append({'name':agent['name'],'status':agent['status'],'glyph':glyph,'icon':icon,
                'badge':{'label':agent['badgeLabel'],'kind':agent['badgeKind']}})
        row['attributes'] = attrs
        approval = query('approval')
        enrollment = query('enrolmentCheck')
        return {'lead':row,'timeline':query('timeline'),'approval':approval[0] if approval else None,
                'isLearner':bool(query('learnerCheck')),'enrollment':enrollment[0] if enrollment else None}
