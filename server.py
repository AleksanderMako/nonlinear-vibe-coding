"""Backend for the Claude session fork UI.

Reads Claude Code session transcripts from ~/.claude/projects, serves them to
the UI, and forks a session at a chosen message by writing a truncated copy of
the JSONL under a new session id that `claude --resume` can pick up.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, quote as urlquote

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
PROMPTS_DIR = os.path.join(APP_DIR, "prompts")
FORKS_FILE = os.path.join(APP_DIR, "forks.json")
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
WARP_LAUNCH_DIR = os.path.expanduser("~/.warp/launch_configurations")

SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
# Claude Code stores pasted images as files and records a marker in the user message.
IMAGE_MARKER_RE = re.compile(r"\[Image(?: #\d+)?: source: ([^\]]+?\.(?:png|jpe?g|gif|webp))\]", re.I)
IMAGE_DIRS = ("/private/tmp/claude-", "/tmp/claude-", os.path.expanduser("~/.claude/"))


def is_servable_image(path):
    real = os.path.realpath(path)
    return (real.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")) and os.path.isfile(real)
            and any(real.startswith(os.path.realpath(d) if d.startswith("/private") or d.startswith("/tmp") else d) or real.startswith(d) for d in IMAGE_DIRS))


def text_blocks_with_images(text):
    """Split a user text into text blocks and image blocks for stored image markers."""
    out, pos = [], 0
    for m in IMAGE_MARKER_RE.finditer(text):
        before = text[pos:m.start()].strip()
        if before:
            out.append({"type": "text", "text": before})
        path = m.group(1).strip()
        if is_servable_image(path):
            out.append({"type": "image", "src": "/api/file?path=" + urlquote(path)})
        else:
            out.append({"type": "text", "text": m.group(0)})
        pos = m.end()
    rest = text[pos:].strip()
    if rest:
        out.append({"type": "text", "text": rest})
    return out


# ---------------------------------------------------------------- forks registry
def load_forks():
    try:
        with open(FORKS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_forks(forks):
    with open(FORKS_FILE, "w") as f:
        json.dump(forks, f, indent=2)


# ---------------------------------------------------------------- session listing
def session_cwd_quick(path):
    """cwd recorded near the top of the transcript, if any."""
    cwd = None
    try:
        with open(path) as f:
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                if '"cwd"' in line:
                    cwd = json.loads(line).get("cwd")
                    if cwd:
                        break
    except (OSError, ValueError):
        pass
    return cwd


def project_label(project_dir_name, cwd):
    label = cwd or project_dir_name
    home = os.path.expanduser("~")
    if label.startswith(home):
        label = "~" + label[len(home):]
    return label


def first_user_text(path):
    """Fallback title: first human prompt in the file."""
    try:
        with open(path) as f:
            for line in f:
                if '"type":"user"' not in line:
                    continue
                o = json.loads(line)
                if o.get("type") != "user":
                    continue
                c = o.get("message", {}).get("content")
                if isinstance(c, str):
                    text = c
                else:
                    text = " ".join(b.get("text", "") for b in c if b.get("type") == "text")
                text = SYSTEM_REMINDER_RE.sub("", text).strip()
                if text:
                    return text[:160]
    except (OSError, ValueError):
        pass
    return ""


def last_timestamp(path, size):
    """Timestamp of the last message, read from the file's tail."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, size - 65536))
            tail = f.read().decode("utf-8", "ignore")
        for m in reversed(list(re.finditer(r'"timestamp":"([^"]+)"', tail))):
            try:
                return time.mktime(time.strptime(m.group(1)[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            except ValueError:
                continue
    except OSError:
        pass
    return None


TAG_RE = re.compile(r"<[^>]*>|<[^>]*$")


def clean_title(t):
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", t or "")).strip()


def list_sessions():
    forks = load_forks()
    sessions = []
    for project_dir in glob.glob(os.path.join(PROJECTS_DIR, "*")):
        if not os.path.isdir(project_dir):
            continue
        index = {}
        try:
            with open(os.path.join(project_dir, "sessions-index.json")) as f:
                for e in json.load(f).get("entries", []):
                    index[e["sessionId"]] = e
        except (OSError, ValueError, KeyError):
            pass
        for path in glob.glob(os.path.join(project_dir, "*.jsonl")):
            sid = os.path.basename(path)[:-6]
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_size < 200:
                continue
            e = index.get(sid, {})
            title = clean_title(e.get("summary"))
            first = clean_title(e.get("firstPrompt"))
            fork = forks.get(sid)
            depth = 0
            if fork and not fork.get("root"):
                cur, seen = fork, set()
                while cur and cur.get("source") and cur["source"] not in seen and not cur.get("root"):
                    seen.add(cur["source"]); depth += 1; cur = forks.get(cur["source"])
                title = "↳ " * depth + (fork.get("question") or fork.get("selection", "")[:80])
            cwd = (fork or {}).get("cwd") or session_cwd_quick(path)
            if not title and not first:
                first = clean_title(first_user_text(path))
            if not title and not first:
                continue
            sessions.append({
                "id": sid,
                "path": path,
                "project": project_label(os.path.basename(project_dir), cwd),
                "cwd": cwd,
                "title": title or first,
                "firstPrompt": first,
                "mtime": last_timestamp(path, st.st_size) or st.st_mtime,
                "size": st.st_size,
                "messageCount": e.get("messageCount"),
                "fork": forks.get(sid),
                "depth": depth,
            })
    sessions.sort(key=lambda s: s["mtime"], reverse=True)
    return sessions


# ---------------------------------------------------------------- transcript parsing
def summarize_tool_input(name, inp):
    if not isinstance(inp, dict):
        return str(inp)[:300]
    for key in ("command", "file_path", "pattern", "query", "prompt", "description", "url"):
        if key in inp:
            return f"{key}: {str(inp[key])[:300]}"
    return json.dumps(inp)[:300]


def block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def parse_session(path):
    messages = []
    meta = {"cwd": None, "sessionId": None, "gitBranch": None, "title": None}
    with open(path) as f:
        for line_no, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get("type")
            if t == "ai-title" and o.get("title"):
                meta["title"] = o["title"]
            if t not in ("user", "assistant"):
                continue
            if o.get("isSidechain"):
                continue
            meta["cwd"] = meta["cwd"] or o.get("cwd")
            meta["sessionId"] = meta["sessionId"] or o.get("sessionId")
            meta["gitBranch"] = meta["gitBranch"] or o.get("gitBranch")
            content = o.get("message", {}).get("content")
            blocks = []
            if isinstance(content, str):
                text = SYSTEM_REMINDER_RE.sub("", content).strip()
                if text:
                    blocks.extend(text_blocks_with_images(text))
            elif isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        text = SYSTEM_REMINDER_RE.sub("", b.get("text", "")).strip()
                        if text:
                            blocks.extend(text_blocks_with_images(text))
                    elif bt == "tool_use":
                        blocks.append({"type": "tool_use", "name": b.get("name", "?"),
                                       "summary": summarize_tool_input(b.get("name"), b.get("input"))})
                    elif bt == "tool_result":
                        rc = b.get("content")
                        text = block_text(rc) if not isinstance(rc, str) else rc
                        blocks.append({"type": "tool_result", "text": (text or "")[:600],
                                       "isError": bool(b.get("is_error"))})
                    elif bt == "thinking" and b.get("thinking"):
                        blocks.append({"type": "thinking", "text": b["thinking"][:600]})
                    elif bt == "image":
                        src = b.get("source", {})
                        if src.get("type") == "base64" and src.get("data"):
                            blocks.append({"type": "image", "src": f"data:{src.get('media_type', 'image/png')};base64,{src['data']}"})
            if not blocks:
                continue
            # Claude Code records a pasted image twice: inline in the prompt and as a marker-only meta
            # message pointing at the saved file. Skip the marker copy when the image is already shown.
            if (o.get("isMeta") and all(b["type"] == "image" for b in blocks) and messages
                    and any(b["type"] == "image" for b in messages[-1]["blocks"])):
                continue
            role = t
            if t == "user" and all(b["type"] == "tool_result" for b in blocks):
                role = "tool"
            messages.append({
                "line": line_no,
                "uuid": o.get("uuid"),
                "role": role,
                "model": o.get("message", {}).get("model") if t == "assistant" else None,
                "ts": o.get("timestamp"),
                "blocks": blocks,
            })
    return {"meta": meta, "messages": messages}


# ---------------------------------------------------------------- inline runs
PROCS = {}  # fork id -> {"proc": Popen, "stdout": str, "stderr": str, "started": float}


def find_claude():
    """The app may be launched without the shell's PATH (e.g. from Finder)."""
    found = shutil.which("claude")
    if found:
        return found
    candidates = glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/claude"))
    candidates += [os.path.expanduser("~/.claude/local/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
    for c in sorted(candidates, reverse=True):
        if os.access(c, os.X_OK):
            return c
    return "claude"


def is_running(fork_id):
    entry = PROCS.get(fork_id)
    return bool(entry and entry["proc"].poll() is None)


MODEL_RE = re.compile(r"^[A-Za-z0-9.\-_\[\]]{1,64}$")

# Permission presets for headless runs. Headless claude cannot show a prompt, so anything your
# settings do not already allow is denied unless one of these pre-approves it.
PERMS = {
    "": [],
    "auto": ["--permission-mode", "auto"],
    "edits": ["--permission-mode", "acceptEdits"],
    "tools": ["--permission-mode", "acceptEdits", "--allowedTools", "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch"],
    "bypass": ["--dangerously-skip-permissions"],
}


IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
IMAGE_MAX_B64 = 8 * 1024 * 1024


def clean_images(images):
    """Validate pasted images: [{media_type, data(base64)}]."""
    out = []
    for im in images or []:
        mt, data = im.get("media_type"), im.get("data", "")
        if mt not in IMAGE_TYPES:
            raise ValueError(f"unsupported image type: {mt}")
        if not data or len(data) > IMAGE_MAX_B64:
            raise ValueError("image too large (8 MB base64 limit)")
        out.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": data}})
    return out


def run_inline(fork_id, cwd, prompt, model=None, new=False, perm="", images=None):
    """Run claude headlessly on a session; the transcript file is the source of truth.

    Text-only prompts go on the command line. With images, the prompt is sent as a
    stream-json user message on stdin, which is the only headless path that carries image blocks.
    """
    if is_running(fork_id):
        raise RuntimeError("a run is already in progress for this session")
    if perm not in PERMS:
        raise ValueError("unknown permission preset")
    image_blocks = clean_images(images)
    cmd = [find_claude(), "-p", "--session-id" if new else "--resume", fork_id]
    if model:
        if not MODEL_RE.match(model):
            raise ValueError("invalid model name")
        cmd += ["--model", model]
    cmd += PERMS[perm]
    stdin_payload = None
    if image_blocks:
        cmd += ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        stdin_payload = json.dumps({"type": "user", "message": {"role": "user",
                                    "content": [{"type": "text", "text": prompt}] + image_blocks}}) + "\n"
    else:
        cmd += ["--", prompt]  # '--' keeps the prompt from being read as a value of a list-valued flag
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(cmd[0]) + os.pathsep + env.get("PATH", "")
    proc = subprocess.Popen(cmd, cwd=cwd, env=env,
                            stdin=subprocess.PIPE if stdin_payload else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    entry = {"proc": proc, "stdout": "", "stderr": "", "started": time.time()}
    PROCS[fork_id] = entry

    def wait():
        out, err = proc.communicate(stdin_payload)
        entry["stdout"], entry["stderr"] = out, err

    threading.Thread(target=wait, daemon=True).start()


def thread_state(fork_id):
    forks = load_forks()
    f = forks.get(fork_id)
    if not f:
        raise ValueError("unknown fork")
    if "path" not in f:  # forks recorded by an older version of this app
        hits = glob.glob(os.path.join(PROJECTS_DIR, "*", fork_id + ".jsonl"))
        if not hits:
            raise ValueError("fork transcript not found")
        f["path"] = hits[0]
        f["cwd"] = parse_session(hits[0])["meta"]["cwd"] or os.path.expanduser("~")
        forks[fork_id] = f
        save_forks(forks)
    data = parse_session(f["path"])
    msgs = [m for m in data["messages"] if m["line"] > f["line"]]
    entry = PROCS.get(fork_id)
    running = is_running(fork_id)
    error = None
    if entry and not running and entry["proc"].returncode not in (0, None):
        error = (entry["stderr"] or entry["stdout"] or "claude exited with an error")[-2000:]
    children = sorted([dict(c, id=cid) for cid, c in forks.items() if c.get("source") == fork_id],
                      key=lambda c: c.get("created", 0))
    return {"fork": dict(f, id=fork_id), "messages": msgs, "running": running, "error": error, "forks": children}


def project_dir_for(cwd):
    """Claude Code keys ~/.claude/projects by the realpath with every non-alphanumeric char as '-'."""
    return os.path.join(PROJECTS_DIR, re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(cwd)))


def new_session(cwd, prompt, model, launch, perm="", images=None):
    cwd = os.path.expanduser(cwd.strip())
    if not os.path.isdir(cwd):
        raise ValueError(f"not a directory: {cwd}")
    cwd = os.path.realpath(cwd)
    new_id = str(uuid.uuid4())
    path = os.path.join(project_dir_for(cwd), new_id + ".jsonl")
    forks = load_forks()
    forks[new_id] = {"root": True, "source": None, "path": path, "cwd": cwd, "line": -1,
                     "selection": "", "question": prompt[:1000], "model": model or None, "perm": perm or None, "created": time.time()}
    save_forks(forks)
    launched = None
    command = None
    if launch == "inline":
        run_inline(new_id, cwd, prompt, model, new=True, perm=perm, images=images)
        launched = "inline"
    else:
        os.makedirs(PROMPTS_DIR, exist_ok=True)
        prompt_file = os.path.join(PROMPTS_DIR, new_id + ".txt")
        with open(prompt_file, "w") as f:
            f.write(prompt)
        model_flag = f" --model {model}" if model and MODEL_RE.match(model) else ""
        command = f"cd {sh_quote(cwd)} && claude --session-id {new_id}{model_flag} \"$(cat {sh_quote(prompt_file)})\""
        if launch == "warp":
            launched = launch_warp(new_id, cwd, command)
        elif launch == "terminal":
            launched = launch_terminal(command)
    return {"id": new_id, "path": path, "cwd": cwd, "launched": launched, "command": command}


def session_cwd(path):
    sid = os.path.basename(path)[:-6]
    f = load_forks().get(sid)
    if f and f.get("cwd"):
        return f["cwd"]
    return parse_session(path)["meta"]["cwd"] or os.path.expanduser("~")


# ---------------------------------------------------------------- forking
def build_prompt(selection, question, role):
    who = "your earlier reply" if role == "assistant" else "my earlier message"
    quoted = "\n".join("> " + l for l in selection.strip().splitlines())
    return (
        "I'm picking this conversation up from a specific point. "
        f"Regarding this passage from {who}:\n\n{quoted}\n\n{question.strip()}\n"
    )


def set_fork_model(fork_id, model, perm=None):
    forks = load_forks()
    if fork_id in forks:
        forks[fork_id]["model"] = model or None
        if perm is not None:
            forks[fork_id]["perm"] = perm or None
        save_forks(forks)


def fork_session(src_path, cut_line, selection, question, role, launch, model=None, offset=None, perm="", images=None):
    with open(src_path) as f:
        lines = f.read().splitlines()
    if cut_line < 0 or cut_line >= len(lines):
        raise ValueError("cut line out of range")

    new_id = str(uuid.uuid4())
    out = []
    cwd = None
    for i, line in enumerate(lines[: cut_line + 1]):
        if not line.strip():
            continue
        o = json.loads(line)
        if "sessionId" in o:
            o["sessionId"] = new_id
        cwd = cwd or o.get("cwd")
        if i == cut_line and o.get("type") == "assistant":
            # Drop tool calls whose results fall after the cut, so the resumed
            # transcript never ends on an unanswered tool_use.
            content = o["message"].get("content")
            if isinstance(content, list):
                o["message"]["content"] = [b for b in content if b.get("type") != "tool_use"]
        out.append(json.dumps(o))

    new_path = os.path.join(os.path.dirname(src_path), new_id + ".jsonl")
    with open(new_path, "w") as f:
        f.write("\n".join(out) + "\n")

    prompt = build_prompt(selection, question, role)
    os.makedirs(PROMPTS_DIR, exist_ok=True)
    prompt_file = os.path.join(PROMPTS_DIR, new_id + ".txt")
    with open(prompt_file, "w") as f:
        f.write(prompt)

    cwd = cwd or os.path.expanduser("~")
    command = f"cd {sh_quote(cwd)} && claude --resume {new_id} \"$(cat {sh_quote(prompt_file)})\""

    forks = load_forks()
    forks[new_id] = {
        "source": os.path.basename(src_path)[:-6],
        "path": new_path,
        "cwd": cwd,
        "line": cut_line,
        "role": role,
        "selection": selection[:2000],
        "offset": offset if isinstance(offset, int) else None,
        "question": question[:1000],
        "model": model or None,
        "perm": perm or None,
        "created": time.time(),
    }
    save_forks(forks)

    launched = None
    if launch == "inline":
        run_inline(new_id, cwd, prompt, model, perm=perm, images=images)
        launched = "inline"
    elif launch == "warp":
        launched = launch_warp(new_id, cwd, command)
    elif launch == "terminal":
        launched = launch_terminal(command)
    return {"id": new_id, "path": new_path, "command": command, "cwd": cwd,
            "prompt": prompt, "launched": launched}


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def launch_warp(new_id, cwd, command):
    """Open a Warp tab running the command, via a launch configuration."""
    name = "claude-fork-" + new_id[:8]
    os.makedirs(WARP_LAUNCH_DIR, exist_ok=True)
    yaml = (
        "---\n"
        f"name: {name}\n"
        "windows:\n"
        "  - tabs:\n"
        f"      - title: fork {new_id[:8]}\n"
        "        layout:\n"
        f"          cwd: {json.dumps(cwd)}\n"
        "          commands:\n"
        f"            - exec: {json.dumps(command)}\n"
    )
    with open(os.path.join(WARP_LAUNCH_DIR, name + ".yaml"), "w") as f:
        f.write(yaml)
    try:
        subprocess.run(["open", f"warp://launch/{name}"], check=True, timeout=10)
        return "warp"
    except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired):
        return launch_terminal(command)


def launch_terminal(command):
    script = command.replace("\\", "\\\\").replace('"', '\\"')
    osa = f'tell application "Terminal"\nactivate\ndo script "{script}"\nend tell'
    try:
        subprocess.run(["osascript", "-e", osa], check=True, timeout=10)
        return "terminal"
    except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------- http
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC_DIR, **kw)

    def log_message(self, *a):
        pass

    def send_json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/api/sessions":
                return self.send_json(list_sessions())
            if u.path == "/api/session":
                path = q.get("path", [""])[0]
                if not is_session_path(path):
                    return self.send_json({"error": "bad path"}, 400)
                data = parse_session(path)
                sid = os.path.basename(path)[:-6]
                data["id"] = sid
                data["running"] = is_running(sid)
                entry = PROCS.get(sid)
                data["error"] = None
                if entry and not data["running"] and entry["proc"].returncode not in (0, None):
                    data["error"] = (entry["stderr"] or entry["stdout"] or "claude exited with an error")[-2000:]
                data["forks"] = [dict(f, id=fid) for fid, f in load_forks().items() if f.get("source") == sid]
                data["forks"].sort(key=lambda f: f.get("created", 0))
                return self.send_json(data)
            if u.path == "/api/file":
                path = q.get("path", [""])[0]
                if not is_servable_image(path):
                    return self.send_json({"error": "not found"}, 404)
                real = os.path.realpath(path)
                ext = real.rsplit(".", 1)[-1].lower()
                ctype = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}[ext]
                with open(real, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=3600")
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path == "/api/thread":
                return self.send_json(thread_state(q.get("id", [""])[0]))
        except Exception as e:  # prototype: surface errors to the UI
            return self.send_json({"error": str(e)}, 500)
        if u.path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        try:
            if u.path == "/api/fork":
                path = body.get("path", "")
                if not is_session_path(path):
                    return self.send_json({"error": "bad path"}, 400)
                res = fork_session(path, int(body["line"]), body.get("selection", ""),
                                   body.get("question", ""), body.get("role", "assistant"),
                                   body.get("launch", "inline"), body.get("model") or None,
                                   body.get("offset"), body.get("perm") or "", body.get("images"))
                return self.send_json(res)
            if u.path == "/api/new":
                return self.send_json(new_session(body.get("cwd", ""), body.get("prompt", "").strip(),
                                                  body.get("model") or None, body.get("launch", "inline"),
                                                  body.get("perm") or "", body.get("images")))
            if u.path == "/api/continue":
                path = body.get("path", "")
                if not is_session_path(path):
                    return self.send_json({"error": "bad path"}, 400)
                sid = os.path.basename(path)[:-6]
                model = body.get("model") or None
                perm = body.get("perm") or ""
                run_inline(sid, session_cwd(path), body.get("question", "").strip(), model, perm=perm, images=body.get("images"))
                set_fork_model(sid, model, perm)
                return self.send_json({"ok": True})
            if u.path == "/api/thread/ask":
                f = load_forks().get(body.get("id", ""))
                if not f:
                    return self.send_json({"error": "unknown fork"}, 404)
                model = body.get("model") or None
                perm = body.get("perm") or ""
                run_inline(body["id"], f["cwd"], body.get("question", "").strip(), model, perm=perm, images=body.get("images"))
                set_fork_model(body["id"], model, perm)
                return self.send_json({"ok": True})
            if u.path == "/api/thread/open":
                f = load_forks().get(body.get("id", ""))
                if not f:
                    return self.send_json({"error": "unknown fork"}, 404)
                command = f"cd {sh_quote(f['cwd'])} && claude --resume {body['id']}"
                launched = launch_warp(body["id"], f["cwd"], command) if body.get("launch") == "warp" else launch_terminal(command)
                return self.send_json({"launched": launched, "command": command})
        except Exception as e:
            return self.send_json({"error": str(e)}, 500)
        self.send_json({"error": "not found"}, 404)


def is_session_path(path):
    real = os.path.realpath(path)
    return real.startswith(os.path.realpath(PROJECTS_DIR) + os.sep) and real.endswith(".jsonl")


def serve(port=0):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return httpd


if __name__ == "__main__":
    httpd = serve(8765)
    print("http://127.0.0.1:8765")
    httpd.serve_forever()
