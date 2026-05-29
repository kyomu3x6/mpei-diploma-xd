-- UTM initiator tree
-- ------------------
-- Builds a readable referral-like tree using:
--   users_new(source_label) -> groups(first_user, tg_chat_id) -> users_group(tg_user_id, chat_id)
--
-- Rules implemented:
-- 1) Roots: users from users_new with source_label IS NOT NULL and who are real initiators.
-- 2) Child candidate: group member from users_group for initiator's group, excluding initiator himself.
-- 3) Child must also be an initiator (exists in groups.first_user).
-- 4) Time rule: child_min_time_start >= parent_min_time_start.
-- 5) Dedup: each child appears once globally, attached to earliest edge_time parent.
-- 6) Recursive traversal with cycle guard and max_depth.
--
-- Optional filters are set in params CTE.
WITH RECURSIVE
params AS (
    SELECT
        NULL::bigint AS root_user_id_filter,   -- set конкретный root user_id или NULL
        NULL::text AS source_label_filter,      -- set конкретную source_label или NULL
        10::int AS max_depth                    -- глубина только по USER-узлам
),
initiator_profile AS (
    SELECT
        g.first_user AS initiator_id,
        MIN(g.time_start) AS initiator_min_time_start
    FROM groups g
    WHERE g.first_user IS NOT NULL
      AND g.time_start IS NOT NULL
    GROUP BY g.first_user
),
roots AS (
    SELECT
        ip.initiator_id AS root_user_id,
        un.source_label AS root_source_label
    FROM initiator_profile ip
    JOIN users_new un
      ON un.tg_user_id = ip.initiator_id
    CROSS JOIN params p
    WHERE un.source_label IS NOT NULL
      AND (p.root_user_id_filter IS NULL OR ip.initiator_id = p.root_user_id_filter)
      AND (p.source_label_filter IS NULL OR un.source_label = p.source_label_filter)
),
raw_edges AS (
    SELECT
        g.first_user AS parent_id,
        ug.tg_user_id AS child_id,
        g.tg_chat_id AS via_group_id,
        COALESCE(NULLIF(g.tg_group_name, ''), g.tg_chat_id::text) AS via_group_name,
        g.time_start AS edge_time
    FROM groups g
    JOIN users_group ug
      ON ug.chat_id = g.tg_chat_id
    WHERE g.first_user IS NOT NULL
      AND ug.tg_user_id IS NOT NULL
      AND ug.tg_user_id <> g.first_user
),
filtered_edges AS (
    SELECT
        re.parent_id,
        re.child_id,
        re.via_group_id,
        re.via_group_name,
        re.edge_time
    FROM raw_edges re
    JOIN initiator_profile parent_ip
      ON parent_ip.initiator_id = re.parent_id
    JOIN initiator_profile child_ip
      ON child_ip.initiator_id = re.child_id
    WHERE child_ip.initiator_min_time_start >= parent_ip.initiator_min_time_start
),
dedup_edges AS (
    SELECT
        x.parent_id,
        x.child_id,
        x.via_group_id,
        x.via_group_name,
        x.edge_time
    FROM (
        SELECT
            fe.*,
            ROW_NUMBER() OVER (
                PARTITION BY fe.child_id
                ORDER BY fe.edge_time ASC, fe.parent_id ASC, fe.via_group_id ASC
            ) AS rn
        FROM filtered_edges fe
    ) x
    WHERE x.rn = 1
),
walk AS (
    SELECT
        r.root_user_id,
        r.root_source_label,
        r.root_user_id AS current_user_id,
        NULL::bigint AS parent_user_id,
        NULL::bigint AS via_group_id,
        NULL::text AS via_group_name,
        NULL::timestamptz AS edge_time,
        0::int AS depth_user,
        ARRAY[r.root_user_id]::bigint[] AS path_user_ids,
        LPAD(r.root_user_id::text, 20, '0')::text AS path_sort
    FROM roots r

    UNION ALL

    SELECT
        w.root_user_id,
        w.root_source_label,
        de.child_id AS current_user_id,
        de.parent_id AS parent_user_id,
        de.via_group_id,
        de.via_group_name,
        de.edge_time,
        (w.depth_user + 1) AS depth_user,
        (w.path_user_ids || de.child_id)::bigint[] AS path_user_ids,
        (w.path_sort || '>' || LPAD(de.child_id::text, 20, '0'))::text AS path_sort
    FROM walk w
    JOIN dedup_edges de
      ON de.parent_id = w.current_user_id
    CROSS JOIN params p
    WHERE w.depth_user < p.max_depth
      AND NOT (de.child_id = ANY(w.path_user_ids))
),
user_labels AS (
    SELECT
        uu.tg_user_id,
        MAX(NULLIF(uu.username, '')) AS username,
        MAX(NULLIF(uu.nickname, '')) AS nickname,
        MAX(uu.source_label) AS source_label
    FROM users_new uu
    GROUP BY uu.tg_user_id
),
tree_nodes AS (
    -- Root user row
    SELECT
        w.root_user_id,
        w.root_source_label,
        w.path_sort,
        0::int AS node_depth,
        'user'::text AS node_type,
        ('U:' || w.current_user_id::text) AS node_id,
        NULL::text AS parent_node_id,
        w.current_user_id AS user_id,
        NULL::bigint AS group_id,
        COALESCE(
            NULLIF(ul.username, ''),
            NULLIF(ul.nickname, ''),
            w.current_user_id::text
        ) AS node_label,
        w.edge_time
    FROM walk w
    LEFT JOIN user_labels ul
      ON ul.tg_user_id = w.current_user_id
    WHERE w.depth_user = 0

    UNION ALL

    -- Group row for each edge parent -> child
    SELECT
        w.root_user_id,
        w.root_source_label,
        (w.path_sort || '.1')::text AS path_sort,
        ((w.depth_user * 2) - 1)::int AS node_depth,
        'group'::text AS node_type,
        (
            'G:' || w.root_user_id::text || ':' ||
            COALESCE(w.parent_user_id::text, '0') || ':' ||
            COALESCE(w.current_user_id::text, '0') || ':' ||
            COALESCE(w.via_group_id::text, '0')
        ) AS node_id,
        ('U:' || w.parent_user_id::text) AS parent_node_id,
        NULL::bigint AS user_id,
        w.via_group_id AS group_id,
        COALESCE(NULLIF(w.via_group_name, ''), w.via_group_id::text) AS node_label,
        w.edge_time
    FROM walk w
    WHERE w.depth_user > 0

    UNION ALL

    -- Child user row for each edge parent -> child
    SELECT
        w.root_user_id,
        w.root_source_label,
        (w.path_sort || '.2')::text AS path_sort,
        (w.depth_user * 2)::int AS node_depth,
        'user'::text AS node_type,
        (
            'U:' || w.root_user_id::text || ':' ||
            COALESCE(w.parent_user_id::text, '0') || ':' ||
            w.current_user_id::text
        ) AS node_id,
        (
            'G:' || w.root_user_id::text || ':' ||
            COALESCE(w.parent_user_id::text, '0') || ':' ||
            COALESCE(w.current_user_id::text, '0') || ':' ||
            COALESCE(w.via_group_id::text, '0')
        ) AS parent_node_id,
        w.current_user_id AS user_id,
        NULL::bigint AS group_id,
        COALESCE(
            NULLIF(ul.username, ''),
            NULLIF(ul.nickname, ''),
            w.current_user_id::text
        ) AS node_label,
        w.edge_time
    FROM walk w
    LEFT JOIN user_labels ul
      ON ul.tg_user_id = w.current_user_id
    WHERE w.depth_user > 0
)
SELECT
    tn.root_user_id,
    tn.root_source_label AS source_label,
    tn.node_depth AS depth,
    tn.node_type,
    tn.node_id,
    tn.parent_node_id,
    tn.user_id,
    tn.group_id,
    tn.node_label,
    tn.edge_time,
    (REPEAT('  ', tn.node_depth) ||
     CASE WHEN tn.node_type = 'user' THEN '[U] ' ELSE '[G] ' END ||
     tn.node_label) AS tree_line
FROM tree_nodes tn
ORDER BY tn.root_user_id, tn.path_sort;


-- =====================================================================
-- Sanity checks (run separately)
-- =====================================================================

-- 1) Orphan initiators: groups.first_user missing in users_new
-- SELECT
--     g.first_user,
--     COUNT(*) AS groups_cnt
-- FROM groups g
-- LEFT JOIN users_new un
--   ON un.tg_user_id = g.first_user
-- WHERE g.first_user IS NOT NULL
--   AND un.tg_user_id IS NULL
-- GROUP BY g.first_user
-- ORDER BY groups_cnt DESC, g.first_user;

-- 2) Orphan memberships: users_group.chat_id missing in groups
-- SELECT
--     ug.chat_id,
--     COUNT(*) AS rows_cnt
-- FROM users_group ug
-- LEFT JOIN groups g
--   ON g.tg_chat_id = ug.chat_id
-- WHERE g.tg_chat_id IS NULL
-- GROUP BY ug.chat_id
-- ORDER BY rows_cnt DESC, ug.chat_id;

-- 3) Duplicate rows in users_group by (tg_user_id, chat_id)
-- SELECT
--     ug.tg_user_id,
--     ug.chat_id,
--     COUNT(*) AS dup_cnt
-- FROM users_group ug
-- GROUP BY ug.tg_user_id, ug.chat_id
-- HAVING COUNT(*) > 1
-- ORDER BY dup_cnt DESC, ug.tg_user_id, ug.chat_id;

-- 4) Effect of time-rule filter (how many candidate edges were removed)
-- WITH
-- initiator_profile AS (
--     SELECT g.first_user AS initiator_id, MIN(g.time_start) AS initiator_min_time_start
--     FROM groups g
--     WHERE g.first_user IS NOT NULL AND g.time_start IS NOT NULL
--     GROUP BY g.first_user
-- ),
-- raw_edges AS (
--     SELECT g.first_user AS parent_id, ug.tg_user_id AS child_id
--     FROM groups g
--     JOIN users_group ug ON ug.chat_id = g.tg_chat_id
--     WHERE g.first_user IS NOT NULL AND ug.tg_user_id IS NOT NULL AND ug.tg_user_id <> g.first_user
-- ),
-- candidate_edges AS (
--     SELECT re.parent_id, re.child_id
--     FROM raw_edges re
--     JOIN initiator_profile parent_ip ON parent_ip.initiator_id = re.parent_id
--     JOIN initiator_profile child_ip ON child_ip.initiator_id = re.child_id
-- ),
-- dropped_edges AS (
--     SELECT ce.parent_id, ce.child_id
--     FROM candidate_edges ce
--     JOIN initiator_profile parent_ip ON parent_ip.initiator_id = ce.parent_id
--     JOIN initiator_profile child_ip ON child_ip.initiator_id = ce.child_id
--     WHERE child_ip.initiator_min_time_start < parent_ip.initiator_min_time_start
-- )
-- SELECT
--     (SELECT COUNT(*) FROM candidate_edges) AS candidate_edges_cnt,
--     (SELECT COUNT(*) FROM dropped_edges) AS dropped_by_time_rule_cnt,
--     CASE
--         WHEN (SELECT COUNT(*) FROM candidate_edges) = 0 THEN 0
--         ELSE ROUND(
--             100.0 * (SELECT COUNT(*) FROM dropped_edges)::numeric
--             / (SELECT COUNT(*) FROM candidate_edges)::numeric,
--             2
--         )
--     END AS dropped_by_time_rule_pct;


-- =====================================================================
-- Grafana Table-friendly projection (optional)
-- =====================================================================
-- Wrap the main SELECT as subquery and return only readable columns:
--
-- SELECT
--     t.root_user_id,
--     t.source_label,
--     t.depth,
--     t.node_type,
--     t.node_label,
--     t.tree_line
-- FROM (
--     -- paste the main SELECT from this file
-- ) t
-- ORDER BY t.root_user_id, t.depth, t.node_type, t.node_label;
