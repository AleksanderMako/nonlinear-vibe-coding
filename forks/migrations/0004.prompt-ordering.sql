-- Migration 0004: order sessions by the last prompt only (docs/features/last-interacted-ordering.md).
-- A session's own last_interacted_at is now the latest of its last own prompt in the transcript
-- and the start of the app's last prompted run on it. Opening a session or a thread (view_event)
-- and the assistant's replies, tool results and run endings no longer count, so the order does not
-- change when a chat is merely opened. view_event stays recorded (exported, restored) for the
-- record; v_session_interaction still reports last_view_at for information.
-- PRAGMA user_version = number of the latest migration.
-- depends: 0003.last-interacted

DROP VIEW v_session_effective;
DROP VIEW v_session_interaction;

-- A session's own last interaction = the latest of
--   last_prompt_at: its last own main-thread prompt: role 'human' (typed or sent via the app)
--                   or 'command' (a slash command); a fork's copied prefix excluded
--                   (seq >= fork.inherited_until_seq);
--   last_run_at:    started_at of the app's last run that carried a prompt (fork, follow-up,
--                   continue, new session), so the session moves at once, before the prompt
--                   line is in the transcript. Resuming in a terminal (no prompt) does not count.
-- last_view_at (the last view_event) is reported but not part of last_interacted_at.
-- All are ISO-8601 UTC strings of the same shape, so max() over the text is max() in time.
CREATE VIEW v_session_interaction AS
SELECT session_id, last_prompt_at, last_run_at, last_view_at,
       (SELECT max(t) FROM (SELECT last_prompt_at AS t UNION ALL SELECT last_run_at)) AS last_interacted_at
FROM (
    SELECT s.session_id,
           (SELECT e.timestamp FROM entry e
             WHERE e.session_id = s.session_id AND e.thread_key = ''
               AND e.role IN ('human', 'command')
               AND e.seq >= coalesce(f.inherited_until_seq, 0)
             ORDER BY e.timestamp DESC LIMIT 1)                                         AS last_prompt_at,
           (SELECT max(r.started_at) FROM run r
             WHERE r.session_id = s.session_id AND r.prompt_id IS NOT NULL)             AS last_run_at,
           (SELECT max(v.viewed_at) FROM view_event v WHERE v.session_id = s.session_id) AS last_view_at
    FROM session s
    LEFT JOIN fork f ON f.session_id = s.session_id
);

-- Unchanged from 0003: effective_last_interacted_at = max(own, every descendant's own) along the
-- fork lineage, to any depth. Recreated because it reads v_session_interaction.
CREATE VIEW v_session_effective AS
WITH RECURSIVE
    own AS MATERIALIZED (SELECT session_id, last_interacted_at FROM v_session_interaction),
    below (session_id, descendant_id) AS (
        SELECT session_id, session_id FROM session
        UNION
        SELECT f.parent_session_id, b.descendant_id
        FROM below b JOIN fork f ON f.session_id = b.session_id
    )
SELECT b.session_id,
       (SELECT o.last_interacted_at FROM own o WHERE o.session_id = b.session_id) AS last_interacted_at,
       max(o.last_interacted_at)                                                    AS effective_last_interacted_at
FROM below b
JOIN own o ON o.session_id = b.descendant_id
GROUP BY b.session_id;

PRAGMA user_version = 4;
