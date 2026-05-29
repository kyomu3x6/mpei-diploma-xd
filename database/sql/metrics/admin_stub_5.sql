-- Метрика 5:
-- 1) % чатов, где >= 5 вызовов бота за 3 дня от time_start (created/clarify)
-- 2) Количество active задач / done задач

WITH win AS (
  SELECT c.tg_chat_id,
         c.time_start,
         (c.time_start + INTERVAL '3 days') AS until_at
  FROM chats c
  WHERE c.time_start IS NOT NULL
),
calls AS (
  SELECT w.tg_chat_id, COUNT(*) AS cnt_calls
  FROM win w
  JOIN task_metric_events tme
    ON tme.chat_id = w.tg_chat_id
   AND tme.created_at >= w.time_start
   AND tme.created_at <  w.until_at
   AND tme.event_type IN ('created','clarify')
  GROUP BY w.tg_chat_id
),
pct_calls AS (
  SELECT ROUND(100.0 * SUM(CASE WHEN cnt_calls >= 5 THEN 1 ELSE 0 END)::numeric / GREATEST((SELECT COUNT(*) FROM win), 1), 2) AS chats_5_calls_3d_pct
  FROM calls
)
SELECT 
  (SELECT chats_5_calls_3d_pct FROM pct_calls) AS chats_5_calls_3d_pct,
  (SELECT SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) FROM tasks) AS active_cnt,
  (SELECT SUM(CASE WHEN status='done'   THEN 1 ELSE 0 END) FROM tasks) AS done_cnt;

