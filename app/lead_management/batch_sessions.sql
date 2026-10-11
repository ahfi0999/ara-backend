
        SELECT
          c.id,
          c.name,
          co.name AS "courseName",
          c.start_date AS "startDate",
          c.end_date   AS "endDate",
          c.trainer_id AS "trainerId",
          tu.name      AS "trainerName",
          c.co_trainer_id AS "coTrainerId",
          cu.name         AS "coTrainerName",
          c.days_of_week AS "daysOfWeek",
          to_char(c.start_time, 'HH24:MI:SS') AS "startTime",
          to_char(c.end_time,   'HH24:MI:SS') AS "endTime"
        FROM cohort c
        LEFT JOIN course   co ON co.id = c.course_id
        LEFT JOIN app_user tu ON tu.party_id = c.trainer_id
        LEFT JOIN app_user cu ON cu.party_id = c.co_trainer_id
        WHERE c.tenant_id=:tenant AND (c.trainer_id = :party OR c.co_trainer_id = :party)
          AND c.enabled = true
          AND c.status IN ('upcoming','running')
          AND c.days_of_week IS NOT NULL
          AND array_length(c.days_of_week, 1) > 0
          AND c.start_time IS NOT NULL
          AND c.end_time   IS NOT NULL
          AND (c.start_date IS NULL OR c.start_date <= CAST(:to_date AS date))
          AND (c.end_date   IS NULL OR c.end_date   >= CAST(:from_date AS date))
