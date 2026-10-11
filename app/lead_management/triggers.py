"""Queue existing campaign triggers transactionally; delivery stays with the worker."""
import json
from sqlalchemy import text


def condition_matches(condition, event):
    def wire(value):
        if value is None:
            return ''
        if isinstance(value, bool):
            return 'true' if value else 'false'
        return str(value)
    return all(wire(event.get(key)) == wire(value) for key, value in (condition or {}).items())


def evaluate_triggers(session, tenant, event):
    triggers = session.execute(text('''SELECT id,name,content_sid,variable_bindings,condition,cooldown_hours,auto_campaign_id
        FROM campaign_trigger WHERE tenant_id=:tenant AND enabled=true AND event_type=:type ORDER BY id FOR UPDATE'''),
        {'tenant': tenant, 'type': event['type']}).mappings().all()
    fired = 0
    for trigger in triggers:
        if not condition_matches(trigger['condition'], event):
            continue
        params = {'tenant': tenant, 'trigger': trigger['id'], 'party': event['partyId'],
                  'work': event.get('workItemId'), 'hours': trigger['cooldown_hours']}
        if session.scalar(text('''SELECT 1 FROM campaign_trigger_fire WHERE tenant_id=:tenant
            AND trigger_id=:trigger AND party_id=:party AND fired_at>NOW()-(INTERVAL '1 hour' * :hours) LIMIT 1'''), params):
            continue
        campaign = trigger['auto_campaign_id']
        if not campaign:
            campaign = session.scalar(text('''INSERT INTO campaign(tenant_id,name,channel,content_sid,content_variable_bindings,audience,status,send_rate_per_sec)
                VALUES (:tenant,:name,'whatsapp',:sid,CAST(:bindings AS jsonb),'{}'::jsonb,'running',5) RETURNING id'''),
                {'tenant': tenant, 'name': 'auto: ' + trigger['name'], 'sid': trigger['content_sid'],
                 'bindings': json.dumps(trigger['variable_bindings'])})
            session.execute(text('UPDATE campaign_trigger SET auto_campaign_id=:campaign,updated_at=NOW() WHERE tenant_id=:tenant AND id=:trigger'),
                            {**params, 'campaign': campaign})
        params['campaign'] = campaign
        recipient = session.scalar(text('''INSERT INTO campaign_recipient(tenant_id,campaign_id,party_id,work_item_id,status)
            VALUES (:tenant,:campaign,:party,:work,'pending') ON CONFLICT(campaign_id,party_id) DO NOTHING RETURNING id'''), params)
        session.execute(text('''INSERT INTO campaign_trigger_fire(tenant_id,trigger_id,party_id,work_item_id,recipient_id,outcome)
            VALUES (:tenant,:trigger,:party,:work,:recipient,:outcome)'''),
            {**params, 'recipient': recipient, 'outcome': 'queued' if recipient else 'duplicate'})
        session.execute(text('''UPDATE campaign SET status='running',started_at=COALESCE(started_at,NOW())
            WHERE tenant_id=:tenant AND id=:campaign AND status IN ('draft','scheduled','paused','completed')'''), params)
        fired += bool(recipient)
    return {'fired': fired}
