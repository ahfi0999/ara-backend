SELECT wi.id AS "wiId", wi.party_id AS "partyId",
  wi.number          AS number,
  p.name             AS name,
  p.email            AS email,
  p.phone            AS phone,
  p.phone_country_code AS "phoneCountryCode",
  p.city             AS city,
  l.program          AS program,
  stk.name           AS stack,
  l.value            AS value,
  l.stage            AS stage,
  l.stage_label      AS "stageLabel",
  l.rating           AS rating,
  l.source           AS source,
  l.source_label     AS "sourceLabel",
  au.name            AS "advisorName",
  l.fee_paid         AS "feePaid",
  l.fee_due          AS "feeDue",
  l.due_date         AS "dueDate",
  l.delivery_mode    AS "deliveryMode",
  l.lead_status      AS "leadStatus",
  l.next_followup_at AS "nextFollowupAt",
  l.score            AS score

  FROM lead l
  JOIN work_item wi ON wi.id = l.work_item_id
  JOIN party p      ON p.id  = wi.party_id
  LEFT JOIN app_user au ON au.party_id = l.advisor_id
  LEFT JOIN program prg ON prg.id = l.program_id
  LEFT JOIN stack   stk ON stk.id = prg.stack_id
 WHERE l.tenant_id=:tenant AND wi.tenant_id=:tenant AND wi.type='lead' AND {condition}
