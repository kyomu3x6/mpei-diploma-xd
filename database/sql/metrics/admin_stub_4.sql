-- Метрика 4:
-- 1) % задач, дополненных после уточнения бота (есть событие clarify)
-- 2) % задач, где бот правильно определил ответственного (to_ в created совпал с to_ при закрытии)

WITH totals AS (
  SELECT COUNT(*) AS total_created
  FROM task_metric_events
  WHERE event_type = 'created'
),
clarified AS (
  SELECT COUNT(DISTINCT task_id) AS clarified_tasks
  FROM task_metric_events
  WHERE event_type = 'clarify'
),
created_to AS (
  SELECT task_id, MAX(to_) AS to_created
  FROM task_metric_events
  WHERE event_type = 'created'
  GROUP BY task_id
),
final_to AS (
  SELECT task_id, MAX(to_) AS to_final
  FROM task_metric_events
  WHERE event_type = 'status_changed' AND status = 'done'
  GROUP BY task_id
),
joined AS (
  SELECT c.task_id, c.to_created, f.to_final
  FROM created_to c
  JOIN final_to f USING (task_id)
  WHERE c.to_created IS NOT NULL AND f.to_final IS NOT NULL
)
SELECT
  ROUND(100.0 * clarified_tasks::numeric / GREATEST(total_created, 1), 2) AS clarified_pct,
  ROUND(100.0 * AVG(CASE WHEN to_created = to_final THEN 1 ELSE 0 END)::numeric, 2) AS correct_assignee_pct
FROM totals, clarified, joined;

