"""Inbound-only promotion shared by website, WhatsApp and shared email intake."""
from sqlalchemy import text
from fastapi import HTTPException


def ensure_lead(session, tenant, party, source, description=''):
    params = dict(tenant=tenant, party=party, source=source, description=description[:5000])
    session.execute(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'), params)
    existing = session.execute(text("SELECT id,number FROM work_item WHERE tenant_id=:tenant AND party_id=:party AND type='lead' ORDER BY created_at LIMIT 1"), params).mappings().first()
    if existing:
        return dict(existing, created=False)
    actor = session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND is_system=true LIMIT 1'), params)
    if not actor:
        raise HTTPException(503, 'System actor is not configured')
    params['number'] = 'LEAD-' + str(session.scalar(text("SELECT nextval('seq_lead')")))
    work = session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id,state) VALUES (:tenant,:number,'lead',:party,'open') RETURNING id"), params)
    params.update(work=work, actor=actor)
    session.execute(text("""INSERT INTO lead(work_item_id,tenant_id,source,source_label,description,
        lead_status,stage,stage_label,rating,score,heat,initials,avatar)
        VALUES (:work,:tenant,:source,:source,:description,'new','new','New inbound','new lead',0,'cold','','blue')"""), params)
    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead') ON CONFLICT(party_id,role,valid_from) DO NOTHING"), params)
    session.execute(text("""INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,verb,detail,tag,payload)
        VALUES (:tenant,:work,:party,'system',:actor,'Lead intake','Lead captured',:source,'auto','{}'::jsonb)"""), params)
    return dict(id=work, number=params['number'], created=True)
