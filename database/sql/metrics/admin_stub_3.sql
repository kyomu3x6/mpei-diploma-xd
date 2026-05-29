-- Метрика 3:
-- 1) Среднее число пользователей в группе
-- 2) Среднее число задач в день и в неделю (по событиям created)
-- 3) Retention пользователей 1/7/14 дней (упрощённо, вокруг :anchor_date)
-- 4) Среднее число запросов пользователя в день (по событиям в task_metric_events)
-- 5) Среднее время между созданием и закрытием задачи

-- Параметры не требуются; используется NOW() как опорная дата

WITH members AS (
  SELECT u.chat_id, COUNT(DISTINCT u.tg_user_id) AS members_cnt
  FROM users u
  WHERE u.chat_id IS NOT NULL
  GROUP BY u.chat_id
),
avg_users AS (
  SELECT ROUND(AVG(members_cnt)::numeric, 2) AS avg_users_per_chat FROM members
),
per_day AS (
  SELECT DATE_TRUNC('day', created_at) AS d, COUNT(*) AS cnt
  FROM task_metric_events
  WHERE event_type = 'created'
  GROUP BY DATE_TRUNC('day', created_at)
),
avg_tasks_day AS (
  SELECT ROUND(AVG(cnt)::numeric, 2) AS avg_tasks_per_day FROM per_day
),
per_week AS (
  SELECT DATE_TRUNC('week', created_at) AS w, COUNT(*) AS cnt
  FROM task_metric_events
  WHERE event_type = 'created'
  GROUP BY DATE_TRUNC('week', created_at)
),
avg_tasks_week AS (
  SELECT ROUND(AVG(cnt)::numeric, 2) AS avg_tasks_per_week FROM per_week
),
active_d AS (
  SELECT DISTINCT user_id
  FROM task_metric_events
  WHERE user_id IS NOT NULL
    AND DATE_TRUNC('day', created_at) = DATE_TRUNC('day', NOW())
),
active_d1 AS (
  SELECT DISTINCT user_id
  FROM task_metric_events
  WHERE user_id IS NOT NULL
    AND DATE_TRUNC('day', created_at) = DATE_TRUNC('day', NOW()) + INTERVAL '1 day'
),
active_d7 AS (
  SELECT DISTINCT user_id
  FROM task_metric_events
  WHERE user_id IS NOT NULL
    AND DATE_TRUNC('day', created_at) = DATE_TRUNC('day', NOW()) + INTERVAL '7 days'
),
active_d14 AS (
  SELECT DISTINCT user_id
  FROM task_metric_events
  WHERE user_id IS NOT NULL
    AND DATE_TRUNC('day', created_at) = DATE_TRUNC('day', NOW()) + INTERVAL '14 days'
),
retention AS (
  SELECT
    ROUND(100.0 * (
      (SELECT COUNT(*) FROM active_d a JOIN active_d1 b USING (user_id))::numeric / GREATEST((SELECT COUNT(*) FROM active_d), 1)
    ), 2) AS r1d_pct,
    ROUND(100.0 * (
      (SELECT COUNT(*) FROM active_d a JOIN active_d7 b USING (user_id))::numeric / GREATEST((SELECT COUNT(*) FROM active_d), 1)
    ), 2) AS r7d_pct,
    ROUND(100.0 * (
      (SELECT COUNT(*) FROM active_d a JOIN active_d14 b USING (user_id))::numeric / GREATEST((SELECT COUNT(*) FROM active_d), 1)
    ), 2) AS r14d_pct
),
requests AS (
  SELECT user_id, DATE_TRUNC('day', created_at) AS d, COUNT(*) AS req_per_day
  FROM task_metric_events
  WHERE user_id IS NOT NULL
  GROUP BY user_id, DATE_TRUNC('day', created_at)
),
avg_requests AS (
  SELECT ROUND(AVG(req_per_day)::numeric, 2) AS avg_requests_per_user_per_day FROM requests
),
created AS (
  SELECT task_id, MIN(created_at) AS created_at
  FROM task_metric_events
  WHERE event_type = 'created'
  GROUP BY task_id
),
closed AS (
  SELECT task_id, MIN(created_at) AS closed_at
  FROM task_metric_events
  WHERE event_type = 'status_changed' AND status = 'done'
  GROUP BY task_id
),
avg_close AS (
  SELECT ROUND(AVG(EXTRACT(EPOCH FROM (c.closed_at - cr.created_at)))::numeric, 2) AS avg_seconds_to_close
  FROM created cr
  JOIN closed c USING (task_id)
)
SELECT u.avg_users_per_chat,
       d.avg_tasks_per_day,
       w.avg_tasks_per_week,
       r.r1d_pct,
       r.r7d_pct,
       r.r14d_pct,
       a.avg_requests_per_user_per_day,
       ac.avg_seconds_to_close
FROM avg_users u
CROSS JOIN avg_tasks_day d
CROSS JOIN avg_tasks_week w
CROSS JOIN retention r
CROSS JOIN avg_requests a
CROSS JOIN avg_close ac;

