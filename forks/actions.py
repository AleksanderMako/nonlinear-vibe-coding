"""How app actions write (design §8.4): fork, new session, continue / follow-up, terminal launch.

Each action is one BEGIN IMMEDIATE transaction that inserts every row it implies (session
placeholder, anchor, fork, prompt, images, preferences, run); the child process is spawned
after the commit. "Already running" is the partial unique index run_one_active_per_session.
"""
import base64
import hashlib
import json
import os
import re
import uuid

from . import config, db, labels, merge, permissions, prompts, providers, runs, summarize, terminal
from .ids import is_session_id


class BadRequest(ValueError):
    pass


class NotFound(LookupError):
    pass


class Conflict(Exception):
    pass


def _preset(conn, perm):
    p = perm or "settings"
    if not db.one(conn, "SELECT 1 FROM permission_preset WHERE preset_key = ?", p):
        raise BadRequest("unknown permission preset")
    return p


def _target(launch):
    if launch not in ("inline", "warp", "terminal", "none"):
        raise BadRequest("unknown launch target")
    return launch


def _store_images(conn, prompt_id, image_blocks):
    """Images are content-addressed attachments; the stored stdin payload references them by sha256."""
    stored = []
    for pos, b in enumerate(image_blocks):
        data = base64.b64decode(b["source"]["data"])
        sha = hashlib.sha256(data).hexdigest()
        conn.execute("""INSERT INTO attachment (sha256, kind, media_type, byte_size, content) VALUES (?, 'image', ?, ?, ?)
                        ON CONFLICT (sha256) DO NOTHING""", (sha, b["source"]["media_type"], len(data), data))
        aid = db.one(conn, "SELECT attachment_id FROM attachment WHERE sha256 = ?", sha)
        conn.execute("INSERT INTO prompt_attachment (prompt_id, position, attachment_id) VALUES (?, ?, ?)", (prompt_id, pos, aid))
        stored.append(sha)
    return stored


def _stored_payload(payload, shas):
    if not payload:
        return None
    o = json.loads(payload)
    i = 0
    for b in o["message"]["content"]:
        if b.get("type") == "image":
            b["source"] = {"$attachment": shas[i]}
            i += 1
    return json.dumps(o)


def provider_for_path(path):
    """The provider whose main transcript a request's path= names, or None (docs/features/provider-interface.md)."""
    for p in providers.providers():
        try:
            if p.is_transcript_path(path):
                return p
        except Exception:  # noqa: BLE001 - a provider that cannot tell says no
            continue
    return None


def session_from_path(conn, path):
    provider = provider_for_path(path)
    if provider is None:
        raise BadRequest("bad path")
    sql = """SELECT s.session_id FROM session s JOIN source_file f ON f.file_id = s.file_id
             WHERE s.provider = ? AND f.path IN (?, ?)"""
    args = (provider.key, path, os.path.realpath(path))
    sid = db.one(conn, sql, *args)
    if sid is None and os.path.isfile(path):
        provider.ingest_session_file(conn, path)
        sid = db.one(conn, sql, *args)
    if sid is None:
        raise NotFound("unknown transcript")
    return sid


def session_provider(conn, sid):
    try:
        return providers.for_session(conn, sid)
    except LookupError:
        raise NotFound("unknown session") from None
    except KeyError as e:
        raise BadRequest(str(e)) from None


def need(provider, capability):
    """Rule 5: a 400 naming the provider and the capability it lacks."""
    if not provider.can(capability):
        raise BadRequest(f"provider {provider.key} cannot {capability}")


def _pref(conn, sid, model, preset, target):
    conn.execute("""INSERT INTO session_pref (session_id, model, permission_preset, launch_target, updated_at)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT (session_id) DO UPDATE SET model = excluded.model,
                      permission_preset = excluded.permission_preset,
                      launch_target = coalesce(excluded.launch_target, launch_target), updated_at = excluded.updated_at""",
                 (sid, model, preset, target if target in ("inline", "warp", "terminal") else None, db.now_iso()))


def settings_model(conn, cwd, provider=None):
    """The model the tool's own settings select for a directory, or None (the provider knows its settings)."""
    return (provider or providers.default_for(conn)).default_model(conn, cwd)


CD_RE = re.compile(r"""(?:^|&&|\|\||;|\n)\s*cd\s+("[^"]+"|'[^']+'|[^\s;&|)]+)""")
MAX_ADD_DIRS = 8


def session_dirs(conn, sid, cwd):
    """Directories the session has already worked in besides cwd, passed to claude as --add-dir.

    Without them a headless run is asked about, or denied ("was blocked. For security, ..."), reads
    and commands in directories the session already used. The directories come from the session's own history: the cwd of its entries and the targets of
    `cd` in its Bash commands (absolute or ~ paths that exist). At most MAX_ADD_DIRS.
    """
    home = os.path.expanduser("~")
    skip = {os.path.realpath(cwd) if cwd else "", "/", home}
    out = []

    def add(p):
        p = os.path.realpath(os.path.expanduser((p or "").strip().strip("\"'")))
        if p and p not in skip and p not in out and os.path.isdir(p):
            out.append(p)
    for (p,) in conn.execute("""SELECT DISTINCT d.path FROM entry e JOIN directory d ON d.directory_id = e.directory_id
                                WHERE e.session_id = ? ORDER BY e.seq""", (sid,)):
        add(p)
    for (cmd,) in conn.execute("""SELECT json_extract(b.input_json, '$.command') FROM content_block b
                                  JOIN entry e ON e.entry_id = b.entry_id
                                  WHERE e.session_id = ? AND b.block_type = 'tool_call' AND b.tool_name = 'Bash'
                                    AND b.input_json IS NOT NULL ORDER BY e.seq, b.position""", (sid,)):
        for m in CD_RE.finditer(cmd or ""):
            t = m.group(1).strip("\"'")
            if t.startswith(("/", "~")):
                add(t)
    return out[:MAX_ADD_DIRS]


def _launch(conn, mgr, provider, *, sid, prompt_id, target, mode, model, preset, cwd, prompt, image_blocks, transcript_path,
            add_dirs=()):
    """Insert the run for an inline or terminal launch (inside the transaction); returns a post-commit callable."""
    if target == "none":
        return lambda: {"launched": None}
    preset_argv = runs.preset_argv(conn, preset, provider.key)
    if target == "inline":
        need(provider, "headless")
        if preset != "bypass" and permissions.enabled(conn) and hasattr(provider, "permission_argv"):
            preset_argv = [*preset_argv, *provider.permission_argv(sid, permissions.adapter_env())]
        # "Default (your settings)": a resume without --model keeps the session's last model,
        # so the settings model is passed explicitly; model_requested stays NULL (= default).
        argv, sfmt, payload = provider.build_argv(mode, sid, prompt, model or settings_model(conn, cwd, provider),
                                                  preset_argv, image_blocks, add_dirs=add_dirs)
        shas = _store_images(conn, prompt_id, image_blocks) if image_blocks else []
        try:
            run_id = runs.insert_run(conn, session_id=sid, prompt_id=prompt_id, target="inline", mode=mode, model=model,
                                     preset=preset, argv=argv, cwd=cwd, owner_instance_id=mgr.instance_id,
                                     transcript_path=transcript_path, stdin_format=sfmt,
                                     stdin_payload_stored=_stored_payload(payload, shas),
                                     provider=provider.key, output_format=provider.output_format)
        except runs.RunConflict as e:
            raise Conflict(str(e)) from e
        return lambda: (mgr.spawn(run_id, payload), {"launched": "inline", "run_id": run_id})[1]
    # Interactive terminal: the prompt goes through a file, like the legacy prompts/<id>.txt.
    need(provider, "interactive")
    if image_blocks:
        raise BadRequest("images only work with an inline answer")
    run_uuid_hint = str(uuid.uuid4())
    prompt_file = None
    if prompt:
        os.makedirs(config.runs_dir(), exist_ok=True)
        prompt_file = os.path.join(config.runs_dir(), run_uuid_hint + ".prompt.txt")
        with open(prompt_file, "w") as f:
            f.write(prompt)
        conn.execute("UPDATE app_prompt SET prompt_file_path = ? WHERE prompt_id = ?", (prompt_file, prompt_id))
    command = provider.interactive_command(cwd, mode, sid, model, preset_argv, add_dirs, prompt_file)
    iargv = provider.interactive_argv(mode, sid, model, preset_argv, add_dirs) if hasattr(provider, "interactive_argv") \
        else [provider.key, mode, sid]
    try:
        run_id = runs.insert_run(conn, session_id=sid, prompt_id=prompt_id, target=target, mode=mode, model=model,
                                 preset=preset, argv=iargv, cwd=cwd, owner_instance_id=mgr.instance_id,
                                 transcript_path=transcript_path, shell_command=command, status="launched",
                                 provider=provider.key, output_format=provider.output_format)
    except runs.RunConflict as e:
        raise Conflict(str(e)) from e

    def go():
        launched = terminal.launch_warp(sid, cwd, command) if target == "warp" else terminal.launch_terminal(command)
        if not launched:
            with db.connection() as c2, db.write(c2):
                c2.execute("UPDATE run SET status = 'launch_failed', ended_at = ? WHERE run_id = ?", (db.now_iso(), run_id))
        return {"launched": launched, "run_id": run_id, "command": command}
    return go


# ------------------------------------------------------------------ fork
def fork(conn, mgr, body):
    path = body.get("path") or ""
    sid = body.get("session_id") or body.get("id")
    if path:
        sid = session_from_path(conn, path)
    if not is_session_id(sid):
        raise BadRequest("bad session id")
    provider = session_provider(conn, sid)
    try:
        line = int(body["line"])
    except (KeyError, TypeError, ValueError):
        raise BadRequest("line is required") from None
    want_uuid = body.get("uuid") or None
    question = (body.get("question") or "").strip()
    if not question:
        raise BadRequest("a question is required")
    selection = (body.get("selection") or "").strip()[:2000] or "-"
    offset = body.get("offset") if isinstance(body.get("offset"), int) and body.get("offset") >= 0 else None
    target = _target(body.get("launch") or "inline")
    model = provider.check_model(body.get("model") or None)
    preset = _preset(conn, body.get("perm"))
    image_blocks = provider.clean_images(body.get("images"))
    if image_blocks and target != "inline":
        raise BadRequest("images only work with an inline answer")
    lean = bool(body.get("lean"))
    need(provider, "lean_fork" if lean else "prefix_fork")
    focus_hint = (body.get("focus") or "").strip()[:2000] if lean else ""
    parent_path = provider.session_file_path(conn, sid) if not path else path
    if not parent_path or not os.path.exists(parent_path):
        raise NotFound("parent transcript not found")
    new_id = str(uuid.uuid4())
    copy = None

    def cut_entry():
        pfile = db.one(conn, "SELECT file_id FROM session WHERE session_id = ?", sid)
        e = conn.execute("SELECT native_id, native_type FROM entry WHERE file_id = ? AND seq = ? AND thread_key = ''",
                         (pfile, line)).fetchone()
        if e is None:
            raise NotFound("no message at that line")
        if want_uuid and e["native_id"] != want_uuid:
            raise Conflict("the transcript changed: the message at that line is not the one selected")
        return e
    with db.write(conn):
        provider.ingest_session_file(conn, parent_path)  # the selected line is present even while it is being tailed
        e = cut_entry()
    summary = lean_row = None
    if lean:
        # docs/features/lean-fork.md: summarise outside any transaction (a minute of wall time), through the
        # registered summariser; the lean_summary row exists before the call so the scanner skips its session.
        est = summarize.estimate(conn, sid, line)
        if not est["offer_lean"]:
            raise BadRequest("too small for a lean fork: a full fork inherits "
                             f"{fmt_tokens(est['inherits'])} tokens and a lean one would start at about "
                             f"{fmt_tokens(est['lean_start'])}")
        prefix = summarize.render_prefix(conn, sid, line)
        focus = summarize.Focus(selection=selection if selection != "-" else "", question=question,
                                role=e["native_type"] if e["native_type"] in ("user", "assistant") else "user", hint=focus_hint)
        summ = summarize.summarizer(conn)
        native_sid = str(uuid.uuid4())
        with db.write(conn):
            lean_row = conn.execute("""INSERT INTO lean_summary (native_session_id, parent_session_id, cut_seq, summarizer, model,
                                       focus, status, pre_tokens, predicted_tokens, rendered_chars)
                                       VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?) RETURNING lean_id""",
                                    (native_sid, sid, line, summ.key, summarize.summary_model(conn), focus_hint or None,
                                     est["inherits"], est["lean_start"], prefix.chars)).fetchone()[0]
        try:
            summary = summ.summarize(conn, prefix, focus, model=summarize.summary_model(conn), native_session_id=native_sid)
            summarize.validate(summary, prefix)
        except summarize.SummarizeError as ex:
            with db.write(conn):
                conn.execute("UPDATE lean_summary SET status = 'failed', error = ?, ended_at = ? WHERE lean_id = ?",
                             (str(ex)[:2000], db.now_iso(), lean_row))
            raise BadRequest(f"summarising failed: {ex}") from ex
    try:
        post = _fork_rows(conn, mgr, provider, sid=sid, line=line, new_id=new_id, parent_path=parent_path, cut_entry=cut_entry,
                          lean=lean, summary=summary, lean_row=lean_row, est=est if lean else None, selection=selection,
                          offset=offset, question=question, model=model, preset=preset, target=target,
                          image_blocks=image_blocks)
    except BaseException as ex:
        if lean_row is not None:  # after the rollback: the summary was paid for, the fork was not written
            with db.write(conn):
                conn.execute("UPDATE lean_summary SET status = 'failed', error = ?, ended_at = ? WHERE lean_id = ?",
                             (str(ex)[:2000], db.now_iso(), lean_row))
        raise
    res = post()
    copy, cwd, prompt = post.copy, post.cwd, post.prompt
    command = res.get("command") or provider.resume_command(cwd, new_id)
    out = {"id": new_id, "path": copy["path"], "command": command, "cwd": cwd, "prompt": prompt,
           "launched": res.get("launched"), "run_id": res.get("run_id")}
    if lean:
        out["lean"] = {"pre_tokens": est["inherits"], "predicted_tokens": est["lean_start"], "summarizer": summary.summarizer,
                       "model": summary.model, "cost_usd": summary.cost_usd, "duration_ms": summary.duration_ms,
                       "tail_lines": copy["tail_lines"]}
    return out


def _fork_rows(conn, mgr, provider, *, sid, line, new_id, parent_path, cut_entry, lean, summary, lean_row, est, selection,
               offset, question, model, preset, target, image_blocks):
    """The fork's transaction: transcript, session, anchor, fork, prompt, preferences, run. Returns the
    post-commit launcher, with .copy, .cwd and .prompt set on it."""
    with db.write(conn):
        e = cut_entry()  # the parent may have moved on meanwhile
        if lean:
            copy = provider.write_lean(parent_path, line, new_id, summary.text, est["inherits"])
        else:
            copy = provider.copy_prefix(parent_path, line, new_id)
        try:
            cwd = copy["cwd"] or db.one(conn, """SELECT d.path FROM session s JOIN directory d ON d.directory_id = s.launch_directory_id
                                                 WHERE s.session_id = ?""", sid) or os.path.expanduser("~")
            role = e["native_type"] if e["native_type"] in ("user", "assistant") else "user"
            prompt = prompts.build_prompt(selection, question, role)
            provider.register_session(conn, new_id, cwd)
            anchor_id = conn.execute("""INSERT INTO anchor (session_id, entry_native_id, seq, selection_text, char_offset)
                                        VALUES (?, ?, ?, ?, ?) RETURNING anchor_id""",
                                     (sid, e["native_id"], line, selection, offset)).fetchone()[0]
            conn.execute("""INSERT INTO fork (session_id, parent_session_id, cut_native_id, cut_seq, cut_role, inherited_until_seq,
                            dropped_call_ids, anchor_id, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'app')""",
                         (new_id, sid, e["native_id"], line, role, copy["inherited_until_seq"],
                          json.dumps(copy["dropped_call_ids"]) if copy["dropped_call_ids"] else None, anchor_id))
            if lean:
                conn.execute("""UPDATE lean_summary SET status = 'done', session_id = ?, summary = ?, model = coalesce(?, model),
                                cost_usd = ?, duration_ms = ?, ended_at = ? WHERE lean_id = ?""",
                             (new_id, summary.text, summary.model, summary.cost_usd, summary.duration_ms, db.now_iso(), lean_row))
            prompt_id = conn.execute("""INSERT INTO app_prompt (session_id, kind, template, anchor_id, question, composed_text)
                                        VALUES (?, 'fork_opening', 'fork_quote_v1', ?, ?, ?) RETURNING prompt_id""",
                                     (new_id, anchor_id, question, prompt)).fetchone()[0]
            _pref(conn, new_id, model, preset, target)
            post = _launch(conn, mgr, provider, sid=new_id, prompt_id=prompt_id, target=target, mode="resume", model=model,
                           preset=preset, cwd=cwd, prompt=prompt, image_blocks=image_blocks, transcript_path=copy["path"],
                           add_dirs=session_dirs(conn, sid, cwd))
        except BaseException:
            try:
                os.remove(copy["path"])
            except OSError:
                pass
            raise
    post.copy, post.cwd, post.prompt = copy, cwd, prompt
    return post


def fmt_tokens(n):
    if n is None:
        return "?"
    return f"{n / 1000:.0f}k" if n >= 10_000 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


# ------------------------------------------------------------------ new session
def new_session(conn, mgr, body):
    cwd = os.path.expanduser((body.get("cwd") or "").strip())
    if not cwd or not os.path.isdir(cwd):
        raise BadRequest(f"not a directory: {cwd}")
    cwd = os.path.realpath(cwd)
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise BadRequest("a prompt is required")
    target = _target(body.get("launch") or "inline")
    if target == "none":
        raise BadRequest("unknown launch target")
    pkey = body.get("provider")
    if pkey:
        try:
            provider = providers.get(pkey)
        except KeyError:
            raise BadRequest(f"unknown provider: {pkey}") from None
    else:
        provider = providers.default_for(conn)
    need(provider, "headless" if target == "inline" else "interactive")
    model = provider.check_model(body.get("model") or None)
    preset = _preset(conn, body.get("perm"))
    image_blocks = provider.clean_images(body.get("images"))
    new_id = str(uuid.uuid4())
    tpath = provider.transcript_path(cwd, new_id)
    with db.write(conn):
        provider.register_session(conn, new_id, cwd)
        prompt_id = conn.execute("""INSERT INTO app_prompt (session_id, kind, template, question, composed_text)
                                    VALUES (?, 'new_session', 'verbatim', ?, ?) RETURNING prompt_id""",
                                 (new_id, prompt[:1000], prompt)).fetchone()[0]
        _pref(conn, new_id, model, preset, target)
        post = _launch(conn, mgr, provider, sid=new_id, prompt_id=prompt_id, target=target, mode="new", model=model,
                       preset=preset, cwd=cwd, prompt=prompt, image_blocks=image_blocks, transcript_path=tpath)
    res = post()
    return {"id": new_id, "path": tpath, "cwd": cwd, "provider": provider.key, "launched": res.get("launched"),
            "command": res.get("command"), "run_id": res.get("run_id")}


# ------------------------------------------------------------------ continue / follow-up
def session_cwd(conn, sid):
    cwd = db.one(conn, """SELECT d.path FROM session s JOIN directory d ON d.directory_id = s.launch_directory_id
                          WHERE s.session_id = ?""", sid)
    if not cwd:
        cwd = db.one(conn, """SELECT d.path FROM run r JOIN directory d ON d.directory_id = r.cwd_directory_id
                              WHERE r.session_id = ? ORDER BY r.started_at LIMIT 1""", sid)
    return cwd or os.path.expanduser("~")


def ask(conn, mgr, body, kind):
    """kind: 'continue' (main composer) or 'thread_follow_up' (thread panel)."""
    sid = body.get("id") or body.get("session_id")
    path = body.get("path") or ""
    if path:
        sid = session_from_path(conn, path)
    if not sid or not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
        raise NotFound("unknown fork" if kind == "thread_follow_up" else "unknown session")
    provider = session_provider(conn, sid)
    need(provider, "headless")
    question = (body.get("question") or "").strip()
    if not question:
        raise BadRequest("a question is required")
    model = provider.check_model(body.get("model") or None)
    preset = _preset(conn, body.get("perm"))
    image_blocks = provider.clean_images(body.get("images"))
    cwd = session_cwd(conn, sid)
    tpath = provider.session_file_path(conn, sid)
    with db.write(conn):
        # docs/features/merge-back.md: pending merges into this session go ahead of the question, consumed by this insert
        prompt, merged = merge.take(conn, sid, question)
        prompt_id = conn.execute("""INSERT INTO app_prompt (session_id, kind, template, question, composed_text)
                                    VALUES (?, ?, 'verbatim', ?, ?) RETURNING prompt_id""",
                                 (sid, kind, question, prompt)).fetchone()[0]
        merge.mark_used(conn, merged, prompt_id)
        labels.auto_adopt(conn, merged)   # docs/features/outcome-labels.md rule 4: a used merge adopts its thread
        _pref(conn, sid, model, preset, "inline")
        post = _launch(conn, mgr, provider, sid=sid, prompt_id=prompt_id, target="inline", mode="resume", model=model,
                       preset=preset, cwd=cwd, prompt=prompt, image_blocks=image_blocks, transcript_path=tpath,
                       add_dirs=session_dirs(conn, sid, cwd))
    res = post()
    return {"ok": True, "id": sid, "run_id": res.get("run_id"), "merged": merged}


def open_in_terminal(conn, mgr, body):
    sid = body.get("id") or ""
    if not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
        raise NotFound("unknown fork")
    provider = session_provider(conn, sid)
    need(provider, "interactive")
    target = "warp" if body.get("launch") == "warp" else "terminal"
    cwd = session_cwd(conn, sid)
    with db.write(conn):  # like before: `cd <cwd> && <tool> --resume <id>`, the terminal's own settings apply
        post = _launch(conn, mgr, provider, sid=sid, prompt_id=None, target=target, mode="resume", model=None, preset="settings",
                       cwd=cwd, prompt=None, image_blocks=[], transcript_path=provider.session_file_path(conn, sid),
                       add_dirs=session_dirs(conn, sid, cwd))
    res = post()
    return {"launched": res.get("launched"), "command": res.get("command"), "run_id": res.get("run_id")}


VIEW_KINDS = ("main", "thread")


def record_view(conn, body, instance_id=None):
    """The user opened a session on the main screen ('main') or as a thread ('thread').

    Appends a view_event row for the record. Since migration 0004 a view does not count towards
    last_interacted_at (only prompts do), so recording one does not change the ordering.
    """
    from . import repo
    sid = body.get("id") or body.get("session_id")
    if not sid:
        raise BadRequest("id is required")
    kind = body["kind"] if "kind" in body else "main"  # absent = main; "" / null are bad input
    if kind not in VIEW_KINDS:
        raise BadRequest("kind must be 'main' or 'thread'")
    if not is_session_id(sid) or \
            not db.one(conn, "SELECT 1 FROM session WHERE session_id = ?", sid):
        raise NotFound("unknown session")
    with db.write(conn):
        if instance_id and not db.one(conn, "SELECT 1 FROM app_instance WHERE instance_id = ?", instance_id):
            instance_id = None
        viewed_at = conn.execute("""INSERT INTO view_event (session_id, kind, viewed_at, instance_id) VALUES (?, ?, ?, ?)
                                    RETURNING viewed_at""", (sid, kind, db.now_iso(), instance_id)).fetchone()[0]
    out = {"ok": True, "id": sid, "kind": kind, "viewed_at": db.iso_to_epoch(viewed_at)}
    out.update(repo.interaction(conn, sid) or {})
    return out
