SELECT
    c.id,
    c.name,
    c.code,
    c.slot,
    c.time_label  AS "timeLabel",
    c.schedule,
    c.start_date  AS "startDate",
    c.end_date    AS "endDate",
    c.seats,
    c.status,
    c.enabled,
    c.course_id   AS "courseId",
    co.name       AS "courseName",
    co.enabled    AS "courseEnabled",
    c.trainer_id    AS "trainerId",
    tu.name         AS "trainerName",
    c.co_trainer_id AS "coTrainerId",
    cu.name         AS "coTrainerName",
    c.days_of_week  AS "daysOfWeek",
    to_char(c.start_time, 'HH24:MI') AS "startTime",
    to_char(c.end_time,   'HH24:MI') AS "endTime",
    (SELECT COUNT(*)::int FROM batch_assignment ba WHERE ba.cohort_id = c.id)                            AS "enrolmentCount",
    (SELECT COUNT(*)::int FROM batch_assignment ba WHERE ba.cohort_id = c.id AND ba.status = 'active')   AS "activeCount"
  FROM cohort c
  LEFT JOIN course   co ON co.id = c.course_id
  LEFT JOIN app_user tu ON tu.party_id = c.trainer_id
  LEFT JOIN app_user cu ON cu.party_id = c.co_trainer_id
