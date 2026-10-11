
  SELECT
    t.id,
    t.kind,
    t.title,
    t.notes,
    t.due_at        AS "dueAt",
    t.all_day       AS "allDay",
    t.duration_min  AS "durationMin",
    t.status,
    t.completed_at  AS "completedAt",
    t.created_at    AS "createdAt",
    wi.id           AS "leadId",
    wi.number       AS "leadNumber",
    p.name          AS "leadName",
    au.id           AS "assigneeId",     -- app_user.id for wire compat
    au.name         AS "assigneeName"
  FROM lead_task t
  JOIN work_item wi ON wi.id = t.work_item_id
  JOIN party p      ON p.id  = wi.party_id
  LEFT JOIN app_user au ON au.party_id = t.assignee_party_id
