"""Existing per-surface Slack sharing settings and field catalog."""
import json
from pathlib import Path
from typing import Literal
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field,StrictBool,field_validator,model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .slack_rules import webhook

router=APIRouter(prefix='/api/lead-management/integrations/slack/share-targets',tags=['Lead Management Slack share settings'])
Surface=Literal['leads','learners','cases']
CATALOG=json.loads(Path(__file__).with_name('share_catalog.json').read_text(encoding='utf-8'))
FIELDS='''id,surface,enabled,channel,webhook_url AS "webhookUrl",field_keys AS "fieldKeys",header_template AS "headerTemplate",created_at AS "createdAt",updated_at AS "updatedAt"'''


@router.get('')
def targets(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows={row['surface']:dict(row) for row in session.execute(text(f'SELECT {FIELDS} FROM slack_share_target WHERE tenant_id=:tenant'),dict(tenant=user.tenant_id)).mappings()}
    result=[rows.get(surface) or dict(id=None,surface=surface,enabled=False,channel=None,webhookUrl=None,fieldKeys=defaults,headerTemplate=None,createdAt=None,updatedAt=None) for surface,defaults in CATALOG['defaults'].items()]
    return {'targets':result,'fields':CATALOG['fields']}


class TargetBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    surface:Surface
    enabled:StrictBool=True
    webhookUrl:str|None=Field(default=None,max_length=2000)
    channel:str|None=Field(default=None,max_length=300)
    fieldKeys:list[str]|None=Field(default=None,max_length=100)
    headerTemplate:str|None=Field(default=None,max_length=20000)

    @field_validator('webhookUrl')
    @classmethod
    def valid_webhook(cls,value):return webhook(value)

    @model_validator(mode='after')
    def known_fields(self):
        valid={field['key'] for field in CATALOG['fields'][self.surface]}
        if self.fieldKeys is not None and any(key not in valid for key in self.fieldKeys):raise ValueError('Unknown share field')
        return self


@router.post('')
def save(body:TargetBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params=dict(body.model_dump(),tenant=user.tenant_id)
        params['fieldKeys']=body.fieldKeys if body.fieldKeys is not None else CATALOG['defaults'][body.surface]
        return {'target':session.execute(text(f'''INSERT INTO slack_share_target(tenant_id,surface,enabled,channel,webhook_url,field_keys,header_template)
            VALUES (:tenant,:surface,:enabled,:channel,:webhookUrl,:fieldKeys,:headerTemplate)
            ON CONFLICT(tenant_id,surface) DO UPDATE SET enabled=EXCLUDED.enabled,channel=EXCLUDED.channel,webhook_url=EXCLUDED.webhook_url,
            field_keys=EXCLUDED.field_keys,header_template=EXCLUDED.header_template,updated_at=now() RETURNING {FIELDS}'''),params).mappings().one()}


@router.delete('/{surface}')
def delete(surface:Surface,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        session.execute(text('DELETE FROM slack_share_target WHERE tenant_id=:tenant AND surface=:surface'),dict(tenant=user.tenant_id,surface=surface))
    return {'ok':True}
