-- Метрика 2:
-- 1) Доля голосовых задач от всех задач
-- 2) Средняя длина голосового (секунды) по voice_received
-- 3) % голосовых, конвертировавшихся в задачу без clarify

WITH voice AS (
  SELECT 
    COUNT(*) AS voice_total,
    ROUND(AVG(COALESCE((payload->>'duration')::numeric, 0)), 2) AS avg_voice_duration_sec
  FROM task_metric_events
  WHERE event_type = 'voice_received'
),
created_all AS (
  SELECT COUNT(*) AS created_total
  FROM task_metric_events
  WHERE event_type = 'created'
),
created_voice AS (
  SELECT COUNT(*) AS created_voice_total
  FROM task_metric_events
  WHERE event_type = 'created'
    AND COALESCE(payload->>'from_voice', 'false')::boolean = true
),
created_voice_no_clarify AS (
  SELECT COUNT(*) AS created_voice_no_clarify_total
  FROM task_metric_events
  WHERE event_type = 'created'
    AND COALESCE(payload->>'from_voice', 'false')::boolean = true
    AND COALESCE(payload->>'clarify_needed', 'false')::boolean = false
)
SELECT
  ROUND(100.0 * (SELECT created_voice_total FROM created_voice)::numeric / GREATEST((SELECT created_total FROM created_all), 1), 2) AS voice_tasks_share_pct,
  (SELECT avg_voice_duration_sec FROM voice) AS avg_voice_duration_sec,
  ROUND(100.0 * (SELECT created_voice_no_clarify_total FROM created_voice_no_clarify)::numeric / GREATEST((SELECT voice_total FROM voice), 1), 2) AS voice_to_task_without_clarify_pct;

