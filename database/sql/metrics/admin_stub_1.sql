-- Метрика 1:
-- 1) Доля чатов с 3+ пользователями
-- 2) Среднее время (в секундах) от добавления бота до первого запроса от другого пользователя
-- 3) Доля чатов, остающихся активными спустя 3/7/14 дней от момента добавления бота

WITH members AS (
    SELECT c.tg_chat_id,
           COUNT(DISTINCT u.tg_user_id) AS members_cnt
    FROM chats c
    LEFT JOIN users u ON u.chat_id = c.tg_chat_id
    GROUP BY c.tg_chat_id
),
pct_3_plus AS (
    SELECT CASE WHEN COUNT(*) = 0 THEN 0
                ELSE ROUND(100.0 * SUM(CASE WHEN members_cnt >= 3 THEN 1 ELSE 0 END)::numeric / COUNT(*), 2)
           END AS pct_chats_3_plus
    FROM members
),
first_usage AS (
    SELECT
      c.tg_chat_id,
      c.time_start,
      c.first_user,
      MIN(tme.created_at) FILTER (
        WHERE tme.user_id IS NOT NULL AND tme.user_id <> c.first_user
      ) AS first_usage_at
    FROM chats c
    LEFT JOIN task_metric_events tme ON tme.chat_id = c.tg_chat_id
    GROUP BY c.tg_chat_id, c.time_start, c.first_user
),
avg_first_usage AS (
    SELECT ROUND(AVG(EXTRACT(EPOCH FROM (first_usage_at - time_start)))::numeric, 2) AS avg_seconds_to_first_usage
    FROM first_usage
    WHERE first_usage_at IS NOT NULL AND time_start IS NOT NULL
),
per_chat AS (
    SELECT c.tg_chat_id,
           c.time_start,
           MAX(tme.created_at) AS last_event_at
    FROM chats c
    LEFT JOIN task_metric_events tme ON tme.chat_id = c.tg_chat_id
    GROUP BY c.tg_chat_id, c.time_start
),
active_pct AS (
    SELECT
      ROUND(100.0 * AVG(CASE WHEN last_event_at >= time_start + INTERVAL '3 days'  THEN 1 ELSE 0 END)::numeric, 2) AS active_3d_pct,
      ROUND(100.0 * AVG(CASE WHEN last_event_at >= time_start + INTERVAL '7 days'  THEN 1 ELSE 0 END)::numeric, 2) AS active_7d_pct,
      ROUND(100.0 * AVG(CASE WHEN last_event_at >= time_start + INTERVAL '14 days' THEN 1 ELSE 0 END)::numeric, 2) AS active_14d_pct
    FROM per_chat
    WHERE time_start IS NOT NULL
)
SELECT p.pct_chats_3_plus,
       a.avg_seconds_to_first_usage,
       x.active_3d_pct,
       x.active_7d_pct,
       x.active_14d_pct
FROM pct_3_plus p
CROSS JOIN avg_first_usage a
CROSS JOIN active_pct x;