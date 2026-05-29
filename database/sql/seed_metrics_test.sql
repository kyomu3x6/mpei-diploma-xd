-- Seed deterministic test data for metrics debugging and validation
-- Tables: chats, users, task_metric_events (and cleanup of tasks, *_daily_metrics)
-- Safe to run multiple times; uses TRUNCATE and fixed timestamps

BEGIN;

-- Cleanup existing data to avoid duplicates
TRUNCATE TABLE task_metric_events RESTART IDENTITY CASCADE;
TRUNCATE TABLE users RESTART IDENTITY CASCADE;
TRUNCATE TABLE chats RESTART IDENTITY CASCADE;
TRUNCATE TABLE tasks RESTART IDENTITY CASCADE;
TRUNCATE TABLE user_daily_metrics RESTART IDENTITY CASCADE;
TRUNCATE TABLE chat_daily_metrics RESTART IDENTITY CASCADE;

-- Insert two chats with fixed timestamps
INSERT INTO chats (chat_id, tg_chat_id, first_user, time_start, time_first_usage, is_active, source_label)
VALUES
  (1001, 1001, 2001, NOW() - INTERVAL '20 days', (NOW() - INTERVAL '20 days') + INTERVAL '2 hours', TRUE, 'direct'),
  (1002, 1002, 3001, NOW() - INTERVAL '6 days',  (NOW() - INTERVAL '6 days') + INTERVAL '6 hours',  TRUE, 'direct');

-- Insert users: chat 1001 has 3 users, chat 1002 has 2 users
INSERT INTO users (user_id, tg_user_id, username, chat_id, role)
VALUES
  (2001, 2001, 'user_2001', 1001, 'member'),
  (2002, 2002, 'user_2002', 1001, 'member'),
  (2003, 2003, 'user_2003', 1001, 'moderator'),
  (3001, 3001, 'user_3001', 1002, 'member'),
  (3002, 3002, 'user_3002', 1002, 'member');

-- Voice events to drive Metric 1 (first usage and activity) and Metric 2 (avg duration)
INSERT INTO task_metric_events (task_id, user_id, chat_id, event_type, status, priority, expiration, "from", "to", task_text, source, payload, created_at)
VALUES
  -- Chat 1001: first usage by non-first user at +2h from start, duration 10
  (NULL, 2002, 1001, 'voice_received', NULL, NULL, NULL, NULL, NULL, NULL, NULL, json_build_object('duration', 10), (NOW() - INTERVAL '20 days') + INTERVAL '2 hours'),
  -- Chat 1001: late activity at +15 days from start, duration 20 (ensures active_14d)
  (NULL, 2003, 1001, 'voice_received', NULL, NULL, NULL, NULL, NULL, NULL, NULL, json_build_object('duration', 20), (NOW() - INTERVAL '20 days') + INTERVAL '15 days'),
  -- Chat 1002: early activity by non-first user at +3h from start, duration 15 (sets first usage)
  (NULL, 3002, 1002, 'voice_received', NULL, NULL, NULL, NULL, NULL, NULL, NULL, json_build_object('duration', 15), (NOW() - INTERVAL '6 days') + INTERVAL '3 hours'),
  -- Chat 1002: activity 1 day ago, duration 30 (keeps recent activity for 3d)
  (NULL, 3002, 1002, 'voice_received', NULL, NULL, NULL, NULL, NULL, NULL, NULL, json_build_object('duration', 30), NOW() - INTERVAL '1 day'),
  -- Chat 1002: today, duration 40 (to have active users today for retention base)
  (NULL, 3002, 1002, 'voice_received', NULL, NULL, NULL, NULL, NULL, NULL, NULL, json_build_object('duration', 40), NOW());

-- Created tasks (3 total): two from voice (one w/o clarify), one not from voice
INSERT INTO task_metric_events (task_id, user_id, chat_id, event_type, status, priority, expiration, "from", "to", task_text, source, payload, created_at)
VALUES
  (1, 2002, 1001, 'created', NULL, 'low',   NULL, NULL, 'alice', 'Task 1', 'user', json_build_object('from_voice', true,  'clarify_needed', false), NOW() - INTERVAL '2 days'),
  (2, 3002, 1002, 'created', NULL, 'medium',NULL, NULL, 'bob',   'Task 2', 'user', json_build_object('from_voice', true,  'clarify_needed', true),  NOW() - INTERVAL '1 day'),
  (3, 2003, 1001, 'created', NULL, 'high',  NULL, NULL, 'carol', 'Task 3', 'user', json_build_object('from_voice', false, 'clarify_needed', false), NOW());

-- Clarify event for Task 1 (to affect Metric 4 clarified_pct)
INSERT INTO task_metric_events (task_id, user_id, chat_id, event_type, status, priority, expiration, "from", "to", task_text, source, payload, created_at)
VALUES
  (1, 2002, 1001, 'clarify', NULL, NULL, NULL, NULL, NULL, NULL, 'bot', NULL, NOW() - INTERVAL '2 days' + INTERVAL '1 hour');

-- Close Task 1 and Task 2 with matching "to" to measure avg close time and correct assignee
INSERT INTO task_metric_events (task_id, user_id, chat_id, event_type, status, priority, expiration, "from", "to", task_text, source, payload, created_at)
VALUES
  (1, 2002, 1001, 'status_changed', 'done', NULL, NULL, NULL, 'alice', NULL, 'system', NULL, NOW() - INTERVAL '2 days' + INTERVAL '4 hours'),
  (2, 3002, 1002, 'status_changed', 'done', NULL, NULL, NULL, 'bob',   NULL, 'system', NULL, NOW() - INTERVAL '1 day'  + INTERVAL '2 hours');

-- Extra ping events to drive retention 1d/7d (do not affect metrics 2/4)
INSERT INTO task_metric_events (task_id, user_id, chat_id, event_type, status, priority, expiration, "from", "to", task_text, source, payload, created_at)
VALUES
  (NULL, 3002, 1002, 'ping', NULL, NULL, NULL, NULL, NULL, NULL, 'system', NULL, NOW() + INTERVAL '1 day'),
  (NULL, 3002, 1002, 'ping', NULL, NULL, NULL, NULL, NULL, NULL, 'system', NULL, NOW() + INTERVAL '7 days');

COMMIT;

-- How to run (example):
--   psql "postgresql://USER:PASSWORD@HOST:PORT/DBNAME" -f database/sql/seed_metrics_test.sql
-- After seeding, you can run metric scripts in database/sql/metrics/*.sql
