"""The permission shim (docs/features/permission-approval.md): an MCP server over stdio that `claude -p` starts and
asks before a tool call it would prompt for. It writes the request to the app's database and waits there for the
answer; it exits when the CLI closes its stdin.

    python -P -m forks.providers.claude_code.permission_shim --session <session id>
"""
import argparse
import json
import sys
import threading

from forks import db, permissions

from .runner import PERMISSION_SERVER, PERMISSION_TOOL

TOOLS = [{"name": PERMISSION_TOOL, "description": "Ask the user of the app to allow a tool call.",
          "inputSchema": {"type": "object", "required": ["tool_name", "input"],
                          "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                                         "tool_use_id": {"type": "string"}}}}]


def deny(message):
    return {"behavior": "deny", "message": message}


class Shim:
    def __init__(self, session_id):
        self.session_id = session_id
        self.run = None
        self.out_lock = threading.Lock()

    def find_run(self, conn):
        """Looked up once, so a shim that outlives its run never speaks for the session's next one."""
        if self.run is None:
            self.run = permissions.active_run(conn, self.session_id)
        return self.run

    def decide(self, args):
        tool_input = args.get("input")
        if not isinstance(args.get("tool_name"), str) or not isinstance(tool_input, dict):
            return deny("Malformed permission request.")
        with db.connection() as conn:
            run = self.find_run(conn)
            if run is None:
                return deny("No active run in the app for this session.")
            allowed, message = permissions.decide(conn, run, args["tool_name"], tool_input, args.get("tool_use_id"))
        return {"behavior": "allow", "updatedInput": tool_input} if allowed else deny(message)

    def reply(self, msg_id, result):
        line = json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n"
        with self.out_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def call(self, msg_id, args):
        try:
            decision = self.decide(args)
        except Exception as e:  # noqa: BLE001 - without a reply the CLI would wait forever
            decision = deny(f"The permission request failed: {type(e).__name__}: {e}")
        self.reply(msg_id, {"content": [{"type": "text", "text": json.dumps(decision)}]})

    def handle(self, msg):
        if msg.get("id") is None or "method" not in msg:
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if msg["method"] == "tools/call" and params.get("name") == PERMISSION_TOOL:
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            threading.Thread(target=self.call, args=(msg["id"], args), daemon=True).start()
        elif msg["method"] == "initialize":
            self.reply(msg["id"], {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                                   "serverInfo": {"name": PERMISSION_SERVER, "version": "1"}})
        elif msg["method"] == "tools/list":
            self.reply(msg["id"], {"tools": TOOLS})
        else:
            self.reply(msg["id"], {})

    def serve(self):
        with db.connection() as conn:
            self.find_run(conn)
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.handle(msg)


def main():
    p = argparse.ArgumentParser(prog="python -m forks.providers.claude_code.permission_shim")
    p.add_argument("--session", required=True)
    Shim(p.parse_args().session).serve()


if __name__ == "__main__":
    main()
