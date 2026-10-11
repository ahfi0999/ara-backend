
        SELECT
          wi.id              AS id,
          wi.number          AS number,
          p.id               AS "partyId",
          p.name             AS name,
          p.email            AS email,
          p.phone            AS phone,
          l.program          AS program,
          l.source           AS source,
          l.source_label     AS "sourceLabel",
          l.score            AS score,
          l.heat             AS heat,
          l.rating           AS rating,
          u.name             AS "advisorName",
          pr.valid_to        AS "deletedAt"
        FROM party_role pr
        JOIN party p     ON p.id = pr.party_id
        JOIN work_item wi ON wi.party_id = p.id AND wi.type = 'lead'
        JOIN lead l      ON l.work_item_id = wi.id
        LEFT JOIN app_user u ON u.party_id = l.advisor_id
        WHERE pr.tenant_id = :tenant AND pr.role = 'lead'
          AND pr.valid_to IS NOT NULL
          -- Exclude leads that were converted to learners (the convert path
          -- also end-dates the lead role, so the row looks the same as a
          -- soft-delete from the SQL alone). A current learner role on the
          -- same party is the cheap distinguishing signal.
          AND NOT EXISTS (
            SELECT 1 FROM party_role learner
            WHERE learner.party_id = p.id
              AND learner.role = 'learner'
              AND learner.valid_to IS NULL
          )
        ORDER BY pr.valid_to DESC NULLS LAST, wi.created_at DESC
