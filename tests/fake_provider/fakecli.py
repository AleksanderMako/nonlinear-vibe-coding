#!/usr/bin/env python3
"""The fake CLI behind tests/fake_provider: appends one user and one assistant line to
$FAKE_PROVIDER_DIR/<session>.jsonl (or --dir) and prints two JSON lines on stdout.

    fakecli.py --mode new|resume --session SID [--dir DIR] [--model M] [--perm P]... [--add-dir D]... -- PROMPT

FAKE_CLI_SLEEP=<s> delays the reply; FAKE_CLI_EXIT=<n> sets the exit code (status "error")."""
import json
import os
import sys
import time


def main(argv):
    opts = {"--mode": "new", "--session": None, "--model": "fake-1", "--dir": None}
    perms, add_dirs, prompt = [], [], ""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            prompt = " ".join(argv[i + 1:])
            break
        if a in opts:
            opts[a] = argv[i + 1]
            i += 2
        elif a == "--perm":
            perms.append(argv[i + 1])
            i += 2
        elif a == "--add-dir":
            add_dirs.append(argv[i + 1])
            i += 2
        else:
            i += 1
    sid, model, mode = opts["--session"], opts["--model"], opts["--mode"]
    d = opts["--dir"] or os.environ.get("FAKE_PROVIDER_DIR") or os.getcwd()
    path = os.path.join(d, sid + ".jsonl")
    print(json.dumps({"event": "init", "session": sid, "model": model, "version": "0.1-fake"}), flush=True)
    time.sleep(float(os.environ.get("FAKE_CLI_SLEEP", "0")))
    os.makedirs(d, exist_ok=True)
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    lines.append(json.loads(line))
    n = len(lines)
    parent = lines[-1]["id"] if lines else None
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cwd = os.getcwd()
    user = {"id": "m%d" % (n + 1), "parent": parent, "role": "user", "text": prompt, "ts": now, "cwd": cwd}
    reply = "fake reply to: " + prompt
    asst = {"id": "m%d" % (n + 2), "parent": user["id"], "role": "assistant", "text": reply, "ts": now, "cwd": cwd,
            "model": model, "usage": {"input_tokens": 3, "output_tokens": 4}}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(user) + "\n")
        f.write(json.dumps(asst) + "\n")
    code = int(os.environ.get("FAKE_CLI_EXIT", "0"))
    print(json.dumps({"event": "done", "status": "success" if code == 0 else "error", "cost": 0.01, "turns": 1,
                      "ms": 5, "api_ms": 3, "text": reply}), flush=True)
    if code:
        print("fake cli failure", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
