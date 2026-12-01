-- Migration 0005: a machine is its OS account, not its hostname (docs/data-model/01-design.md §4.1).
-- macOS's gethostname() follows the network ("MacBookPro", "MacBookPro.localdomain",
-- "<Computer Name>.local"), and every new name registered a new machine row, under which the
-- scanner re-ingested every file from scratch: the entries could not be inserted twice (same
-- native ids), the raw lines were kept as 'duplicate id' parse errors (hundreds of MB), and each
-- session's file_id was re-pointed at the new, entry-less file, so v_main_entry (s.file_id =
-- e.file_id) saw no messages and the session list went empty. The row is now looked up by
-- (os_user, home_dir); hostname is informational and refreshed when it changes.
-- This migration merges the rows of one account into its oldest row: per-machine rows the oldest
-- lacks move over, twins are mapped onto the oldest's rows (a file twin keeps whichever holds
-- the entries), sessions point at the file that holds their entries again, and the duplicate
-- files' rows go. yoyo runs with foreign_keys off, so the cascades are spelled out.
-- depends: 0004.prompt-ordering

CREATE TEMP TABLE machine_merge AS
SELECT m.machine_id AS dup_id, k.keep_id
FROM machine m
JOIN (SELECT os_user, home_dir, min(machine_id) AS keep_id FROM machine GROUP BY os_user, home_dir) k
  ON k.os_user = m.os_user AND k.home_dir = m.home_dir
WHERE m.machine_id <> k.keep_id;

-- git_repo: move what the kept row lacks, map the twins, drop them.
UPDATE git_repo SET machine_id = (SELECT keep_id FROM machine_merge mm WHERE mm.dup_id = git_repo.machine_id)
WHERE machine_id IN (SELECT dup_id FROM machine_merge)
  AND NOT EXISTS (SELECT 1 FROM git_repo k JOIN machine_merge mm ON mm.dup_id = git_repo.machine_id
                  WHERE k.machine_id = mm.keep_id AND k.common_dir = git_repo.common_dir);
CREATE TEMP TABLE git_repo_merge AS
SELECT g.git_repo_id AS dup_id, k.git_repo_id AS keep_id
FROM git_repo g JOIN machine_merge mm ON mm.dup_id = g.machine_id
JOIN git_repo k ON k.machine_id = mm.keep_id AND k.common_dir = g.common_dir;
UPDATE directory SET git_repo_id = (SELECT keep_id FROM git_repo_merge x WHERE x.dup_id = directory.git_repo_id)
WHERE git_repo_id IN (SELECT dup_id FROM git_repo_merge);
DELETE FROM git_repo WHERE git_repo_id IN (SELECT dup_id FROM git_repo_merge);

-- directory: same; every column that points at a directory is remapped.
UPDATE directory SET machine_id = (SELECT keep_id FROM machine_merge mm WHERE mm.dup_id = directory.machine_id)
WHERE machine_id IN (SELECT dup_id FROM machine_merge)
  AND NOT EXISTS (SELECT 1 FROM directory k JOIN machine_merge mm ON mm.dup_id = directory.machine_id
                  WHERE k.machine_id = mm.keep_id AND k.path = directory.path);
CREATE TEMP TABLE directory_merge AS
SELECT d.directory_id AS dup_id, k.directory_id AS keep_id
FROM directory d JOIN machine_merge mm ON mm.dup_id = d.machine_id
JOIN directory k ON k.machine_id = mm.keep_id AND k.path = d.path;
UPDATE session SET launch_directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = session.launch_directory_id)
WHERE launch_directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE entry SET directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = entry.directory_id)
WHERE directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE history_prompt SET directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = history_prompt.directory_id)
WHERE directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE instruction_file SET directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = instruction_file.directory_id)
WHERE directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE cc_settings_file SET directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = cc_settings_file.directory_id)
WHERE directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE cc_process SET directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = cc_process.directory_id)
WHERE directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE cc_project SET directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = cc_project.directory_id)
WHERE directory_id IN (SELECT dup_id FROM directory_merge);
UPDATE run SET cwd_directory_id = (SELECT keep_id FROM directory_merge x WHERE x.dup_id = run.cwd_directory_id)
WHERE cwd_directory_id IN (SELECT dup_id FROM directory_merge);
DELETE FROM directory WHERE directory_id IN (SELECT dup_id FROM directory_merge);

-- cc_project: same; cc_session follows.
UPDATE cc_project SET machine_id = (SELECT keep_id FROM machine_merge mm WHERE mm.dup_id = cc_project.machine_id)
WHERE machine_id IN (SELECT dup_id FROM machine_merge)
  AND NOT EXISTS (SELECT 1 FROM cc_project k JOIN machine_merge mm ON mm.dup_id = cc_project.machine_id
                  WHERE k.machine_id = mm.keep_id AND k.encoded_name = cc_project.encoded_name);
CREATE TEMP TABLE cc_project_merge AS
SELECT p.cc_project_id AS dup_id, k.cc_project_id AS keep_id
FROM cc_project p JOIN machine_merge mm ON mm.dup_id = p.machine_id
JOIN cc_project k ON k.machine_id = mm.keep_id AND k.encoded_name = p.encoded_name;
UPDATE cc_session SET cc_project_id = (SELECT keep_id FROM cc_project_merge x WHERE x.dup_id = cc_session.cc_project_id)
WHERE cc_project_id IN (SELECT dup_id FROM cc_project_merge);
DELETE FROM cc_project WHERE cc_project_id IN (SELECT dup_id FROM cc_project_merge);

-- source_file: of two rows for one path the one that holds entries survives (the older on a tie);
-- the other goes with everything that hangs off it. Files the kept machine never saw move over.
CREATE TEMP TABLE file_doomed AS
SELECT CASE WHEN EXISTS (SELECT 1 FROM entry e WHERE e.file_id = d.file_id)
             AND NOT EXISTS (SELECT 1 FROM entry e WHERE e.file_id = k.file_id)
            THEN k.file_id ELSE d.file_id END AS file_id
FROM source_file d JOIN machine_merge mm ON mm.dup_id = d.machine_id
JOIN source_file k ON k.machine_id = mm.keep_id AND k.path = d.path;
CREATE TEMP TABLE entry_doomed AS SELECT entry_id FROM entry WHERE file_id IN (SELECT file_id FROM file_doomed);
CREATE TEMP TABLE block_doomed AS SELECT block_id FROM content_block WHERE entry_id IN (SELECT entry_id FROM entry_doomed);
DELETE FROM search_doc WHERE block_id IN (SELECT block_id FROM block_doomed);
DELETE FROM cc_image_marker WHERE block_id IN (SELECT block_id FROM block_doomed);
DELETE FROM tool_call WHERE call_block_id IN (SELECT block_id FROM block_doomed);
UPDATE tool_call SET result_block_id = NULL WHERE result_block_id IN (SELECT block_id FROM block_doomed);
DELETE FROM content_block WHERE block_id IN (SELECT block_id FROM block_doomed);
DELETE FROM cc_entry WHERE entry_id IN (SELECT entry_id FROM entry_doomed);
DELETE FROM compaction WHERE entry_id IN (SELECT entry_id FROM entry_doomed);
DELETE FROM entry WHERE entry_id IN (SELECT entry_id FROM entry_doomed);
DELETE FROM cc_response WHERE response_id IN (SELECT response_id FROM model_response WHERE file_id IN (SELECT file_id FROM file_doomed));
DELETE FROM model_response WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cost_snapshot_model WHERE snapshot_id IN (SELECT snapshot_id FROM cost_snapshot WHERE file_id IN (SELECT file_id FROM file_doomed));
DELETE FROM cost_snapshot WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM history_paste WHERE history_id IN (SELECT history_id FROM history_prompt WHERE file_id IN (SELECT file_id FROM file_doomed));
DELETE FROM history_prompt WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cc_permission_rule WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cc_settings_file WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM session_title WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM pr_link WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM instruction_file WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cc_session_state WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cc_artifact_link WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cc_sessions_index_entry WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM cc_process WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM transcript_line WHERE file_id IN (SELECT file_id FROM file_doomed);
UPDATE session SET file_id = NULL WHERE file_id IN (SELECT file_id FROM file_doomed);
UPDATE subagent SET file_id = NULL WHERE file_id IN (SELECT file_id FROM file_doomed);
DELETE FROM source_file WHERE file_id IN (SELECT file_id FROM file_doomed);
UPDATE source_file SET machine_id = (SELECT keep_id FROM machine_merge mm WHERE mm.dup_id = source_file.machine_id)
WHERE machine_id IN (SELECT dup_id FROM machine_merge);

-- A session (subagent) whose file went points at the file that holds its entries.
UPDATE session SET file_id = (SELECT e.file_id FROM entry e WHERE e.session_id = session.session_id AND e.thread_key = ''
                              ORDER BY e.seq LIMIT 1)
WHERE file_id IS NULL
  AND EXISTS (SELECT 1 FROM entry e WHERE e.session_id = session.session_id AND e.thread_key = '')
  AND NOT EXISTS (SELECT 1 FROM session o JOIN entry e ON e.file_id = o.file_id
                  WHERE e.session_id = session.session_id AND e.thread_key = '' AND o.session_id <> session.session_id);
UPDATE subagent SET file_id = (SELECT e.file_id FROM entry e WHERE e.subagent_id = subagent.subagent_id ORDER BY e.seq LIMIT 1)
WHERE file_id IS NULL
  AND EXISTS (SELECT 1 FROM entry e WHERE e.subagent_id = subagent.subagent_id)
  AND NOT EXISTS (SELECT 1 FROM subagent o JOIN entry e ON e.file_id = o.file_id
                  WHERE e.subagent_id = subagent.subagent_id AND o.subagent_id <> subagent.subagent_id);

UPDATE app_instance SET machine_id = (SELECT keep_id FROM machine_merge mm WHERE mm.dup_id = app_instance.machine_id)
WHERE machine_id IN (SELECT dup_id FROM machine_merge);
DELETE FROM machine WHERE machine_id IN (SELECT dup_id FROM machine_merge);

DROP TABLE block_doomed;
DROP TABLE entry_doomed;
DROP TABLE file_doomed;
DROP TABLE cc_project_merge;
DROP TABLE directory_merge;
DROP TABLE git_repo_merge;
DROP TABLE machine_merge;

-- One row per account from now on (UNIQUE (hostname, os_user) stays; it is never violated).
CREATE UNIQUE INDEX machine_account ON machine (os_user, home_dir);

PRAGMA user_version = 5;
