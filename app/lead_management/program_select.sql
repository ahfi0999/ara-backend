SELECT
    p.id,
    p.name,
    p.description,
    p.price::text AS price,
    p.duration_value AS "durationValue",
    p.duration_unit  AS "durationUnit",
    p.enabled,
    p.stack_id       AS "stackId",
    s.name           AS "stackName",
    (SELECT COUNT(*)::int FROM lead l               WHERE l.program_id = p.id)                                        AS "leadCount",
    (SELECT COUNT(*)::int FROM program_course pc    WHERE pc.program_id = p.id)                                       AS "courseCount",
    (SELECT COUNT(*)::int FROM cohort c
       JOIN program_course pc ON pc.course_id = c.course_id
       WHERE pc.program_id = p.id)                                                                                    AS "batchCount",
    (SELECT COUNT(*)::int FROM enrolment e          WHERE e.program_id = p.id)                                        AS "enrolmentCount",
    COALESCE(
      (SELECT json_agg(json_build_object('id', co.id, 'name', co.name, 'rank', pc.rank) ORDER BY pc.rank, co.name)
         FROM program_course pc
         JOIN course co ON co.id = pc.course_id
         WHERE pc.program_id = p.id),
      '[]'::json
    ) AS courses
  FROM program p
  LEFT JOIN stack s ON s.id = p.stack_id
