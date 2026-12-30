"""A machine is its OS account, not its hostname (migration 0005): a hostname change neither
registers a new machine nor re-ingests anything, and a database split by the old behaviour is
merged back so the sessions list again."""
import socket
import uuid


def counts(c, *tables):
    return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}


def test_hostname_change_keeps_one_machine(scanned, monkeypatch):
    from forks import repo
    from forks.providers.claude_code import ingest
    before = [s["id"] for s in repo.list_sessions(scanned)]
    assert len(before) > 3
    n = counts(scanned, "machine", "source_file", "transcript_line", "entry", "directory", "cc_project")
    assert n["machine"] == 1
    monkeypatch.setattr(socket, "gethostname", lambda: "renamed.localdomain")
    ingest.full_scan(scanned)
    assert counts(scanned, *n) == n
    assert scanned.execute("SELECT hostname FROM machine").fetchone()[0] == "renamed.localdomain"
    assert [s["id"] for s in repo.list_sessions(scanned)] == before


def test_0005_merges_machines_split_by_hostname(env):
    from forks import db, migrate, repo
    from forks.providers.claude_code import ingest
    assert migrate.migrate(upto="0004.prompt-ordering")[-1] == "0004.prompt-ordering"
    c = db.connect()
    ingest.full_scan(c)
    # the list as v_session_list sees it (repo.list_sessions needs the views of later migrations)
    listed = lambda c: sorted(r[0] for r in c.execute("SELECT session_id FROM v_session_list WHERE title IS NOT NULL AND message_count > 0"))
    before = listed(c)
    assert len(before) > 3
    n = counts(c, "machine", "source_file", "transcript_line", "entry", "directory", "cc_project", "git_repo")
    files_of = lambda: dict(c.execute("SELECT session_id, file_id FROM session WHERE file_id IS NOT NULL").fetchall())
    orig_files = files_of()
    # What the old code did once gethostname() changed: a second machine row and a full scan under
    # it, whose lines all failed as duplicates while the sessions were re-pointed at the new files.
    with db.write(c):
        c.execute("INSERT INTO machine (hostname, os_user, uid, home_dir) SELECT 'renamed.local', os_user, uid, home_dir FROM machine")
        c.execute("INSERT INTO git_repo (machine_id, common_dir) SELECT 2, common_dir FROM git_repo WHERE machine_id = 1")
        c.execute("INSERT INTO directory (machine_id, path, exists_on_disk) SELECT 2, path, exists_on_disk FROM directory WHERE machine_id = 1")
        c.execute("INSERT INTO directory (machine_id, path) VALUES (2, '/seen/only/after/the/rename')")
        c.execute("INSERT INTO cc_project (machine_id, encoded_name, dir_path) SELECT 2, encoded_name, dir_path FROM cc_project WHERE machine_id = 1")
        c.execute("""UPDATE cc_session SET cc_project_id = (SELECT p2.cc_project_id FROM cc_project p1
                        JOIN cc_project p2 ON p2.encoded_name = p1.encoded_name AND p2.machine_id = 2
                        WHERE p1.cc_project_id = cc_session.cc_project_id)""")
        c.execute("""INSERT INTO source_file (machine_id, provider, kind, path, size_bytes, mtime_ns, ingested_offset, ingested_lines, status)
                     SELECT 2, provider, kind, path, size_bytes, mtime_ns, ingested_offset, ingested_lines, status
                     FROM source_file WHERE machine_id = 1""")
        c.execute("""INSERT INTO transcript_line (file_id, line_no, byte_offset, byte_length, line_type, parse_error, raw)
                     SELECT f2.file_id, t.line_no, t.byte_offset, t.byte_length, t.line_type, 'duplicate id', '{}'
                     FROM transcript_line t JOIN source_file f1 ON f1.file_id = t.file_id
                     JOIN source_file f2 ON f2.path = f1.path AND f2.machine_id = 2""")
        c.execute("""UPDATE session SET file_id = (SELECT f2.file_id FROM source_file f1
                        JOIN source_file f2 ON f2.path = f1.path AND f2.machine_id = 2 WHERE f1.file_id = session.file_id)
                     WHERE file_id IS NOT NULL""")
        c.execute("""UPDATE session SET launch_directory_id = (SELECT d2.directory_id FROM directory d1
                        JOIN directory d2 ON d2.path = d1.path AND d2.machine_id = 2 WHERE d1.directory_id = session.launch_directory_id)
                     WHERE launch_directory_id IS NOT NULL""")
        c.execute("""INSERT INTO app_instance (instance_id, machine_id, pid, proc_started_at, entrypoint, stopped_at)
                     VALUES (?, 2, 1, 'x', 'test', 'x')""", (str(uuid.uuid4()),))
    assert listed(c) == []                        # the symptom: every session hidden
    assert counts(c, "machine")["machine"] == 2
    c.close()
    assert migrate.migrate() == ["0005.machine-identity", "0006.context-usage", "0007.lean-fork", "0008.merge-back",
                                 "0009.commit-link", "0010.outcome-labels", "0011.search-recall",
                                 "0012.permission-approval", "0013.attention-inbox"]
    c = db.connect()
    assert sorted(s["id"] for s in repo.list_sessions(c)) == before
    merged = counts(c, *n)
    assert merged == {**n, "directory": n["directory"] + 1}   # the directory only the new row knew moved over
    assert files_of() == orig_files
    assert c.execute("SELECT count(*) FROM directory WHERE path = '/seen/only/after/the/rename' AND machine_id = 1").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM transcript_line WHERE parse_error = 'duplicate id'").fetchone()[0] == 0
    assert c.execute("""SELECT count(*) FROM cc_session cs JOIN cc_project p ON p.cc_project_id = cs.cc_project_id
                        WHERE p.machine_id <> 1""").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM session s JOIN directory d ON d.directory_id = s.launch_directory_id WHERE d.machine_id <> 1").fetchone()[0] == 0
    assert c.execute("SELECT machine_id FROM app_instance").fetchone()[0] == 1
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    c.close()
