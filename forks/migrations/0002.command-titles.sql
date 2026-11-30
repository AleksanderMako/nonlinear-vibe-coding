-- Migration 0002: a session whose prompts are only slash commands (e.g. "/review PR 42")
-- takes its first-prompt title from the first command; the ingester indexes a command's
-- name and arguments as a 'prompt' search_doc. Also records the schema version
-- (PRAGMA user_version = number of the latest migration).
-- depends: 0001.baseline

DROP VIEW v_session_title;

-- Title candidates and the effective title.
-- Precedence: custom > fork question > latest AI title > provider summary > first prompt.
CREATE VIEW v_session_title AS
SELECT session_id,
       coalesce(custom_title, fork_question, ai_title, provider_summary, first_prompt) AS title,
       CASE WHEN custom_title     IS NOT NULL THEN 'custom'
            WHEN fork_question    IS NOT NULL THEN 'fork_question'
            WHEN ai_title         IS NOT NULL THEN 'ai'
            WHEN provider_summary IS NOT NULL THEN 'provider_summary'
            WHEN first_prompt     IS NOT NULL THEN 'first_prompt' END AS source,
       custom_title, fork_question, ai_title, provider_summary, first_prompt
FROM (
    SELECT s.session_id,
           (SELECT st.title FROM session_title st
             WHERE st.session_id = s.session_id AND st.source = 'custom' ORDER BY st.seq DESC LIMIT 1)    AS custom_title,
           (SELECT p.question FROM app_prompt p JOIN fork f ON f.session_id = p.session_id
             WHERE p.session_id = s.session_id AND p.kind = 'fork_opening' LIMIT 1)                      AS fork_question,
           (SELECT st.title FROM session_title st
             WHERE st.session_id = s.session_id AND st.source = 'ai' ORDER BY st.seq DESC LIMIT 1)        AS ai_title,
           coalesce(
             (SELECT st.title FROM session_title st
               WHERE st.session_id = s.session_id AND st.source = 'provider_summary' ORDER BY st.seq DESC LIMIT 1),
             (SELECT i.summary FROM cc_sessions_index_entry i
               WHERE s.provider = 'claude_code' AND i.native_session_id = s.native_session_id
                 AND i.summary <> '' LIMIT 1))                                                            AS provider_summary,
           coalesce(
             (SELECT d.body FROM entry e
                JOIN content_block b ON b.entry_id = e.entry_id
                JOIN search_doc d ON d.block_id = b.block_id AND d.kind = 'prompt'
               WHERE e.session_id = s.session_id AND e.thread_key = '' AND e.role = 'human'
               ORDER BY e.seq, b.position LIMIT 1),
             (SELECT d.body FROM entry e                    -- no typed prompt: the first slash command
                JOIN content_block b ON b.entry_id = e.entry_id
                JOIN search_doc d ON d.block_id = b.block_id AND d.kind = 'prompt'
               WHERE e.session_id = s.session_id AND e.thread_key = '' AND e.role = 'command'
               ORDER BY e.seq, b.position LIMIT 1))                                                       AS first_prompt
    FROM session s
);

PRAGMA user_version = 2;
