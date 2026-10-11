"""Explicit per-channel consent changes, historical records and audit events."""
import json
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party

router = APIRouter(prefix='/api/lead-management/party', tags=['Lead Management consent'])
Channel = Literal['whatsapp', 'email', 'sms', 'calls']


class ConsentBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    optIn: StrictBool
    source: str = Field(min_length=1, max_length=1000)
    evidenceUrl: str | None = Field(default=None, max_length=4000)


@router.get('/{party_id}/consent')
def get_consent(party_id: UUID, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows = session.execute(text('''SELECT id,channel,opt_in AS "optIn",source,evidence_url AS "evidenceUrl",
            valid_from AS "validFrom",valid_to AS "validTo",created_at AS "createdAt",updated_at AS "updatedAt"
            FROM party_consent WHERE tenant_id=:tenant AND party_id=:party ORDER BY channel,valid_from DESC'''),
            {'tenant': user.tenant_id, 'party': party_id}).mappings()
        return {'consent': [dict(row) for row in rows]}


@router.put('/{party_id}/consent/{channel}')
def set_consent(party_id: UUID, channel: Channel, body: ConsentBody, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params = {'tenant': user.tenant_id, 'party': party_id, 'channel': channel,
                  'opt_in': body.optIn, 'source': body.source, 'evidence': body.evidenceUrl or None}
        # Lock the parent even if no consent row exists, serializing initial grants too.
        exists = session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'), params)
        if not exists:
            raise HTTPException(404, 'Party not found')
        session.execute(text('''UPDATE party_consent SET valid_to=CURRENT_DATE,updated_at=NOW()
            WHERE tenant_id=:tenant AND party_id=:party AND channel=:channel AND valid_to IS NULL'''), params)
        session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source,evidence_url)
            VALUES (:tenant,:party,:channel,:opt_in,:source,:evidence)'''), params)
        session.execute(text('''INSERT INTO activity(tenant_id,party_id,actor_type,actor_party_id,actor_name,verb,detail,tag,payload,ts)
            VALUES (:tenant,:party,'user',:actor,:name,:verb,:detail,'you',CAST(:payload AS jsonb),NOW())'''),
            {**params, 'actor': user_party(session, user), 'name': user.name or 'You',
             'verb': 'Consent granted' if body.optIn else 'Consent withdrawn',
             'detail': f"{channel}: {'opt-in' if body.optIn else 'opt-out'} (source: {body.source})",
             'payload': json.dumps({'channel': channel, 'optIn': body.optIn, 'source': body.source, 'evidenceUrl': body.evidenceUrl or None})})
    return {'ok': True}
