-- Migration 0006: context size and usage per session (docs/features/context-usage.md).
-- Every assistant reply carries the API usage of its call; the context that call was given is
-- input + cache_read + cache_write tokens of that one response. The last main-thread response
-- of a session is therefore "how full is this chat now" (a lower bound: the next prompt and any
-- tool output since are not in it until the model answers). The usage totals are the session's
-- own main-thread responses (a fork's copied prefix excluded, subagents excluded); compactions
-- are counted over the whole transcript, prefix included, because the model's memory went
-- through them either way. The context window per model is not stored here: it comes from Claude
-- Code's own model table (forks/providers/claude_code/models.py; app_setting 'cc_model_table'),
-- overridable through app_setting 'context_windows'.
-- depends: 0005.machine-identity

CREATE VIEW v_session_usage AS
SELECT s.session_id,
       md.name                                                               AS context_model,
       lr.requested_model                                                    AS context_requested_model,
       lr.input_tokens + lr.cache_read_tokens + lr.cache_write_tokens         AS context_tokens,
       lr.first_timestamp                                                    AS context_at,
       (SELECT count(*) FROM compaction c JOIN entry e ON e.entry_id = c.entry_id
         WHERE e.session_id = s.session_id AND e.file_id = s.file_id)        AS compactions,
       coalesce(own.responses, 0)                                            AS responses,
       coalesce(own.input_tokens, 0)                                         AS input_tokens,
       coalesce(own.output_tokens, 0)                                        AS output_tokens,
       coalesce(own.cache_write_tokens, 0)                                   AS cache_write_tokens,
       coalesce(own.cache_read_tokens, 0)                                    AS cache_read_tokens,
       (SELECT c.total_cost_usd FROM cost_snapshot c
         WHERE c.session_id = s.session_id AND c.file_id = s.file_id
         ORDER BY c.seq DESC LIMIT 1)                                        AS reported_cost_usd
FROM session s
LEFT JOIN model_response lr ON lr.response_id = (
    SELECT r.response_id FROM model_response r
    WHERE r.session_id = s.session_id AND r.file_id = s.file_id AND r.subagent_id IS NULL
      AND r.is_error = 0 AND r.input_tokens + r.cache_read_tokens + r.cache_write_tokens > 0
    ORDER BY r.last_seq DESC LIMIT 1)
LEFT JOIN model md ON md.model_id = lr.model_id
LEFT JOIN (SELECT r.session_id, r.file_id, count(*) AS responses,
                  sum(r.input_tokens) AS input_tokens, sum(r.output_tokens) AS output_tokens,
                  sum(r.cache_write_tokens) AS cache_write_tokens, sum(r.cache_read_tokens) AS cache_read_tokens
           FROM model_response r LEFT JOIN fork f ON f.session_id = r.session_id
           WHERE r.subagent_id IS NULL AND r.first_seq >= coalesce(f.inherited_until_seq, 0)
           GROUP BY r.session_id, r.file_id) own ON own.session_id = s.session_id AND own.file_id = s.file_id;

PRAGMA user_version = 6;
