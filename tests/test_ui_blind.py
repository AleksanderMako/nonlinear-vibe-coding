"""Blind browser suite for docs/features/review-fixes.md, written from the specs alone.

The author did not read the implementation. The page is driven only through the documented `data-testid` hooks, its
network requests and the HTTP API. See docs/features/review-fixes.test-plan.md for the harness and the readings assumed.
"""
import json
import socket
import time

import pytest

from conftest import A, B, C, D
from test_attention_inbox_blind import DENIAL, Transcript, app, edited, g, iso, repo, utc  # noqa: F401 (fixtures)
from test_permission_approval_blind import bash, on_file

sync_api = pytest.importorskip("playwright.sync_api")

WAIT = 15.0
INBOX_POLL = 5.0
RUN_S = 5  # long enough for the page to load and open the session while the run is active

CONTROLS = """
window.__test = {focused: %s, visible: true, notes: []};
document.hasFocus = () => window.__test.focused;
Object.defineProperty(document, 'visibilityState', {get: () => window.__test.visible ? 'visible' : 'hidden'});
Object.defineProperty(document, 'hidden', {get: () => !window.__test.visible});
window.Notification = class {
  static permission = 'granted';
  static requestPermission() { return Promise.resolve('granted'); }
  constructor(title, options) { window.__test.notes.push({title, body: (options || {}).body}); }
  addEventListener() {}
  close() {}
};
"""


class UI:
    """One loaded page. `views` has the ids it posted to /api/view, `inbox_reads` its finished GET /api/inbox."""

    def __init__(self, page, base, focused):
        self.page, self.views, self.inbox_reads = page, [], 0
        page.add_init_script(CONTROLS % ("true" if focused else "false"))
        page.route(lambda url: not url.startswith(base), lambda route: route.abort())  # no web fonts: tests stay offline
        page.on("request", self._request)
        page.on("requestfinished", self._finished)
        page.goto(base + "/")
        self.wait(lambda: self.inbox_reads, "the page's first inbox read")

    def _request(self, r):
        if r.method == "POST" and r.url.endswith("/api/view"):
            self.views.append(r.post_data_json["id"])

    def _finished(self, r):
        self.inbox_reads += r.method == "GET" and r.url.endswith("/api/inbox")

    def wait(self, probe, what, cap=WAIT):
        """Like `poll`, but lets Playwright deliver its events while waiting."""
        end = time.time() + cap
        while time.time() < end:
            value = probe()
            if value:
                return value
            self.page.wait_for_timeout(100)
        raise AssertionError("timed out after %ss waiting for %s" % (cap, what))

    def settle(self):
        """Before asserting that something did not happen: the page has polled the session and the inbox again."""
        reads, start = self.inbox_reads, time.time()
        self.wait(lambda: self.inbox_reads >= reads + 2 and time.time() - start > INBOX_POLL,
                  "two more inbox reads by the page", 2 * WAIT)

    def hook(self, name, **data):
        extra = "".join('[data-%s="%s"]' % kv for kv in data.items())
        return self.page.locator('[data-testid="%s"]%s' % (name, extra))

    def open_session(self, sid):
        """Clicks the sidebar row and waits for the view that click posts."""
        before = len(self.views)
        self.hook("session-row", session=sid).click(timeout=WAIT * 1000)
        self.wait(lambda: sid in self.views[before:], "the view posted by opening " + sid)

    def attention(self, focused=True, visible=True):
        """Changes what the page reads, without an event."""
        self.page.evaluate("s => Object.assign(window.__test, s)", {"focused": focused, "visible": visible})

    def fire(self, event):
        target = "document" if event == "visibilitychange" else "window"
        self.page.evaluate("%s.dispatchEvent(new Event('%s'))" % (target, event))

    def notes(self):
        return self.page.evaluate("window.__test.notes")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            chrome = p.chromium.launch(channel="chrome", headless=True)
        except sync_api.Error as e:
            pytest.skip("Chrome cannot be launched: %s" % str(e).splitlines()[0])
        yield chrome
        chrome.close()


@pytest.fixture
def load(app, browser):  # noqa: F811
    """`load(focused=True)` opens the app in a fresh browser profile and returns its UI; `host` replaces 127.0.0.1."""
    contexts = []

    def open_page(focused=True, host="127.0.0.1"):
        contexts.append(browser.new_context())
        return UI(contexts[-1].new_page(), app.base.replace("127.0.0.1", host), focused)
    yield open_page
    for c in contexts:
        c.close()


# ---------------------------------------------------------------- Fix 2: seen at run end, notifying


def open_during_run(app, load, **attention):  # noqa: F811
    """A page with A open on the main screen and A's run active; afterwards `attention` holds."""
    run_id = app.ask(A, {"sleep": RUN_S})
    ui = load()
    ui.open_session(A)
    ui.attention(**attention)
    assert app.run(run_id)["status"] == "running", "precondition: the run is active when the page has it open"
    ui.views.clear()
    return ui, run_id


def assert_unseen(app, ui, run_id, kind):  # noqa: F811
    """The run ended, no view was posted, and its item is in the inbox; returns the item."""
    app.wait_run(run_id)
    ui.settle()
    assert ui.views == []
    assert app.kinds(A) == [kind]
    return app.item(A, kind)


def test_fix2_a_attending_run_end_is_seen(app, load):  # noqa: F811
    """Fix 2 (a): visible and focused: a view is posted, the inbox stays empty, nothing notifies."""
    app.settings(inbox_notify=True)
    ui, run_id = open_during_run(app, load)
    app.wait_run(run_id)
    ui.wait(lambda: A in ui.views, "the view posted at run end")
    ui.settle()
    assert app.items() == [] and ui.notes() == []


@pytest.mark.parametrize("kind", ["finished", "failed"])
def test_fix2_bc_visible_but_unfocused(app, load, monkeypatch, kind):  # noqa: F811
    """Fix 2 (b), (c): no view, the item, and one notification with the session title and the item's detail."""
    app.settings(inbox_notify=True)
    if kind == "failed":
        monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    ui, run_id = open_during_run(app, load, focused=False)
    item = assert_unseen(app, ui, run_id, kind)
    assert ui.notes() == [{"title": item["title"], "body": item["detail"]}]


def test_fix2_focused_but_hidden(app, load):  # noqa: F811
    """Fix 2: `attending` needs both: hidden with `hasFocus()` true is unseen; `visibilitychange` then posts the view."""
    app.settings(inbox_notify=True)
    ui, run_id = open_during_run(app, load, visible=False)
    assert_unseen(app, ui, run_id, "finished")
    assert len(ui.notes()) == 1
    ui.attention()
    ui.fire("visibilitychange")
    ui.wait(lambda: A in ui.views, "the view posted on visibilitychange")
    ui.wait(lambda: app.items(A) == [], "the item to go")


def test_fix2_d_focus_posts_the_view(app, load):  # noqa: F811
    """Fix 2 (d): a `focus` event posts the view once `hasFocus()` is true, not while it is false."""
    ui, run_id = open_during_run(app, load, focused=False)
    assert_unseen(app, ui, run_id, "finished")
    ui.fire("focus")
    ui.settle()
    assert ui.views == [] and app.kinds(A) == ["finished"]
    ui.attention()
    ui.fire("focus")
    ui.wait(lambda: A in ui.views, "the view posted on focus")
    ui.wait(lambda: app.items(A) == [], "the item to go")


def test_fix2_focus_after_leaving_the_session(app, load):  # noqa: F811
    """Fix 2, bullet 2: "while that session is still open on the main screen": with B open, focus leaves A unseen."""
    ui, run_id = open_during_run(app, load, focused=False)
    assert_unseen(app, ui, run_id, "finished")
    ui.open_session(B)
    ui.attention()
    ui.fire("focus")
    ui.settle()
    assert A not in ui.views and app.kinds(A) == ["finished"]


def test_fix2_e_notify_off(app, load):  # noqa: F811
    """Fix 2 (e): with `inbox_notify` off the item comes without a notification."""
    app.settings(inbox_notify=False)
    ui, run_id = open_during_run(app, load, focused=False)
    assert_unseen(app, ui, run_id, "finished")
    assert ui.notes() == []


def test_fix2_first_read_does_not_notify(app, load):  # noqa: F811
    """Fix 2, bullet 4: items there at page load stay silent; a later one, of a session not open, notifies."""
    app.settings(inbox_notify=True)
    app.finish(D)
    ui = load(focused=False)
    ui.settle()
    assert app.kinds(D) == ["finished"] and ui.notes() == []
    app.finish(C)
    item = app.item(C, "finished")
    ui.wait(ui.notes, "the notification for the later item")
    ui.settle()
    assert ui.notes() == [{"title": item["title"], "body": item["detail"]}]


def test_fix2_approval_and_denied_notify(app, load):  # noqa: F811
    """Fix 2, bullet 3: the kinds `approval` and `denied`, one notification each."""
    app.settings(inbox_notify=True, permission_timeout_s=10)
    ui = load(focused=False)
    run_id = app.ask(D, bash("npm install"))
    approval = ui.wait(lambda: app.items(D), "the approval item")[0]
    ui.wait(ui.notes, "the notification for the approval")
    app.wait_run(run_id)
    denied = app.item(D, "denied")
    ui.wait(lambda: len(ui.notes()) == 2, "the notification for the denied run")
    ui.settle()
    assert ui.notes() == [{"title": i["title"], "body": i["detail"]} for i in (approval, denied)]
    assert approval["kind"] == "approval"


def test_fix2_merge_does_not_notify(app, load):  # noqa: F811
    """Fix 2, bullet 3: `merge` is not among the kinds that notify."""
    app.settings(inbox_notify=True)
    ui = load(focused=False)
    app.merge(C)
    ui.settle()
    assert app.kinds(A) == ["merge"] and ui.notes() == []


def test_fix2_attending_never_notifies(app, load):  # noqa: F811
    """Fix 2, bullet 3: an item of a session not open, new while attending, is silent then and after focus is lost."""
    app.settings(inbox_notify=True)
    ui = load()
    app.finish(D)
    ui.settle()
    assert app.kinds(D) == ["finished"] and ui.notes() == [] and D not in ui.views
    ui.attention(focused=False)
    ui.fire("blur")
    ui.settle()
    assert ui.notes() == []


# ---------------------------------------------------------------- Fix 3: confirming a project rule


def click(ui, name):
    ui.hook(name).click(timeout=WAIT * 1000)


def choose_project(app, load, step, prefix=None):  # noqa: F811
    """A waits on `step` and "Always", "for this project" was clicked; returns the page and the request."""
    app.ask(A, step)
    request = app.one_pending()
    ui = load()
    ui.open_session(A)
    ui.hook("perm-box", request=request["request_id"]).wait_for(timeout=WAIT * 1000)
    click(ui, "perm-always")
    if prefix:
        ui.hook("perm-prefix").fill(prefix, timeout=WAIT * 1000)
    click(ui, "perm-always-project")
    ui.hook("perm-confirm").wait_for(timeout=WAIT * 1000)
    return ui, request


def assert_unanswered(app, request):  # noqa: F811
    assert app.rules() == [] and app.pending() == [request]


def assert_project_rule(app, ui, tool, prefix):  # noqa: F811
    rule = ui.wait(app.rules, "the rule")[0]
    assert (rule["scope"], rule["directory"], rule["tool_name"], rule["prefix"]) == ("project", app.env.cwd, tool, prefix)
    assert app.pending() == [] and app.history(A)[0]["rule_id"] == rule["rule_id"]


def test_fix3_f_no_project_rule_until_confirmed(app, load):  # noqa: F811
    """Fix 3 (f): the step names tool, "every call" and directory, outlives the page's re-reads, and only yes answers."""
    ui, request = choose_project(app, load, on_file("Write", "notes.txt"))
    text = ui.hook("perm-confirm").text_content()
    assert "Write" in text and "every call" in text.lower() and app.env.cwd in text, text
    ui.settle()
    assert ui.hook("perm-confirm").is_visible(), "the confirmation went away when the page re-read"
    assert_unanswered(app, request)
    click(ui, "perm-confirm-yes")
    assert_project_rule(app, ui, "Write", None)
    ui.hook("perm-box").wait_for(state="hidden", timeout=WAIT * 1000)


def test_fix3_f_declined(app, load):  # noqa: F811
    """Fix 3 (f): no returns to the box, no rule, the request still pending and still answerable."""
    ui, request = choose_project(app, load, on_file("Write", "notes.txt"))
    click(ui, "perm-confirm-no")
    ui.hook("perm-confirm").wait_for(state="hidden", timeout=WAIT * 1000)
    ui.settle()
    assert ui.hook("perm-box", request=request["request_id"]).is_visible()
    assert not ui.hook("perm-confirm").is_visible()
    assert_unanswered(app, request)
    click(ui, "perm-allow")
    ui.wait(lambda: app.pending() == [], "the answer")
    assert app.history(A)[0]["status"] == "allowed" and app.rules() == []


def test_fix3_f_confirmation_names_the_prefix(app, load):  # noqa: F811
    """Fix 3, UI: for Bash the step names the edited prefix, which is the one the rule gets."""
    ui, request = choose_project(app, load, bash("npm run build --watch"), prefix="npm run build")
    text = ui.hook("perm-confirm").text_content()
    assert "Bash" in text and "npm run build" in text and app.env.cwd in text, text
    assert_unanswered(app, request)
    click(ui, "perm-confirm-yes")
    assert_project_rule(app, ui, "Bash", "npm run build")


def test_fix3_thread_rule_needs_no_confirmation(app, load):  # noqa: F811
    """Fix 3, UI: only "for this project" has the step; "for this thread" creates its rule at once."""
    app.ask(A, on_file("Write", "notes.txt"))
    app.one_pending()
    ui = load()
    ui.open_session(A)
    click(ui, "perm-always")
    click(ui, "perm-always-session")
    rule = ui.wait(app.rules, "the rule")[0]
    assert (rule["scope"], rule["session_id"], rule["tool_name"]) == ("session", A, "Write")


# ---------------------------------------------------------------- Fix 4: the suggested Bash prefix


def open_always(app, load, step):  # noqa: F811
    """A waits on `step` and its "Always" choices are open; returns the page and the request."""
    app.ask(A, step)
    request = app.one_pending()
    ui = load()
    ui.open_session(A)
    click(ui, "perm-always")
    ui.hook("perm-always-session").wait_for(timeout=WAIT * 1000)
    return ui, request


def wait_scopes(ui, enabled):
    """Waits until both scope buttons are enabled, or both disabled."""
    ui.wait(lambda: [ui.hook(h).is_enabled() for h in ("perm-always-session", "perm-always-project")] == [enabled] * 2,
            "both scope buttons to be " + ("enabled" if enabled else "disabled"))


def test_fix4_e_prefilled_with_the_suggestion(app, load):  # noqa: F811
    """Fix 4 (e): the field holds `suggested_prefix`, the scope buttons are enabled, the rule gets that prefix."""
    ui, request = open_always(app, load, bash("git status -s"))
    assert ui.hook("perm-prefix").input_value() == "git status" == request["suggested_prefix"]
    wait_scopes(ui, True)
    click(ui, "perm-always-session")
    assert ui.wait(app.rules, "the rule")[0]["prefix"] == "git status"


def test_fix4_e_no_suggestion(app, load):  # noqa: F811
    """Fix 4 (e): null: empty field, scope buttons disabled, also after re-reads; "any command" enables them."""
    ui, request = open_always(app, load, bash("cd x && make"))
    assert ui.hook("perm-prefix").input_value() == "" and request["suggested_prefix"] is None
    wait_scopes(ui, False)
    ui.settle()
    wait_scopes(ui, False)
    assert ui.hook("perm-always-any").is_enabled()
    ui.hook("perm-always-any").check(timeout=WAIT * 1000)
    wait_scopes(ui, True)
    ui.hook("perm-always-any").uncheck(timeout=WAIT * 1000)
    wait_scopes(ui, False)
    ui.hook("perm-always-any").check(timeout=WAIT * 1000)
    click(ui, "perm-always-session")
    rule = ui.wait(app.rules, "the rule")[0]
    assert (rule["scope"], rule["tool_name"], rule["prefix"]) == ("session", "Bash", None)


def test_fix4_e_typed_prefix(app, load):  # noqa: F811
    """Fix 4 (e): typing enables the buttons, clearing disables them; the text outlives re-reads, focused or not."""
    ui, _ = open_always(app, load, bash("rm -rf x"))
    field = ui.hook("perm-prefix")
    wait_scopes(ui, False)
    field.press_sequentially("rm -rf", timeout=WAIT * 1000)
    wait_scopes(ui, True)
    field.fill("")
    wait_scopes(ui, False)
    field.fill("rm -rf")
    for state in ("focused", "not focused"):
        ui.settle()
        assert field.input_value() == "rm -rf", "the typed text was lost while the field was " + state
        wait_scopes(ui, True)
        field.blur()
    click(ui, "perm-always-session")
    assert ui.wait(app.rules, "the rule")[0]["prefix"] == "rm -rf"


def test_fix4_other_tools_are_not_disabled(app, load):  # noqa: F811
    """Fix 4, UI: "disabled for Bash": a `Write` request has no suggestion, no prefix field, and usable buttons."""
    ui, request = open_always(app, load, on_file("Write", "notes.txt"))
    assert request["suggested_prefix"] is None and not ui.hook("perm-prefix").is_visible()
    wait_scopes(ui, True)


# ---------------------------------------------------------------- Fix 6: the whole command, the click guard

LONG = ("echo " + "first-part " * 30)[:289] + "\n" + ("echo " + "second-part " * 30)[:293] + " THE-DISTINCT-END"
SIXTY_LINES = "\n".join("echo line-%02d" % n for n in range(60))

SCROLL_TO_END = """e => {
  e.scrollIntoView({block: 'nearest'});
  e.scrollTop = e.scrollHeight;
  e.scrollLeft = e.scrollWidth;
  const texts = document.createTreeWalker(e, NodeFilter.SHOW_TEXT);
  let last = null;
  while (texts.nextNode()) last = texts.currentNode;
  const end = document.createRange();
  end.setStart(last, last.length - 1);
  end.setEnd(last, last.length);
  const c = end.getBoundingClientRect(), box = e.getBoundingClientRect(), style = getComputedStyle(e);
  return {height: e.clientHeight, content: e.scrollHeight, whiteSpace: style.whiteSpace, overflow: style.overflowY,
          lineHeight: parseFloat(style.lineHeight) || parseFloat(style.fontSize),
          endShown: c.height > 0 && c.top >= box.top - 1 && c.bottom <= box.bottom + 1 && c.right <= box.right + 1};
}"""

# Clicks `click` (if given), then records in the same task, on every DOM change and every 20 ms, how many of the three
# buttons of the box are disabled. Times are ms since the box was first seen.
WATCH = """([box, click]) => {
  const buttons = ['perm-allow', 'perm-deny', 'perm-always'].map(b => `[data-testid="${b}"]`).join();
  const samples = window.__samples = [];
  let start = null;
  const sample = () => {
    const found = document.querySelector(box);
    if (!found) return;
    start ??= performance.now();
    const all = [...found.querySelectorAll(buttons)];
    samples.push({t: performance.now() - start, buttons: all.length, disabled: all.filter(b => b.matches(':disabled')).length});
  };
  if (click) document.querySelector(click).click();
  sample();
  new MutationObserver(sample).observe(document, {subtree: true, childList: true, attributes: true});
  setInterval(sample, 20);
  return samples[0];
}"""

ALL_DISABLED = {"buttons": 3, "disabled": 3}


def selector(name, request=None):
    return '[data-testid="%s"]' % name + ('[data-request="%s"]' % request["request_id"] if request else "")


def wait_guard_over(ui, cap_ms):
    """The watched buttons were disabled for about 500 ms and all of them enabled by `cap_ms`.

    Judged by the page's own clock: a slow machine gives fewer samples, not wrong ones."""
    ui.wait(lambda: ui.page.evaluate("window.__samples.some(s => s.disabled === 0)"), "the buttons to be enabled")
    samples = ui.page.evaluate("window.__samples")
    enabled_at = next(s["t"] for s in samples if s["disabled"] == 0)
    assert enabled_at >= 450, "enabled again after only %d ms" % enabled_at
    disabled_until = max(s["t"] for s in samples if s["disabled"])
    assert disabled_until < cap_ms, "still disabled after %d ms" % disabled_until


def show_box(app, load, step):  # noqa: F811
    """A waits on `step` and is open; returns the page, the request and its `perm-command`."""
    app.ask(A, step)
    request = app.one_pending()
    ui = load()
    ui.open_session(A)
    command = ui.hook("perm-box", request=request["request_id"]).locator(selector("perm-command"))
    command.wait_for(timeout=WAIT * 1000)
    return ui, request, command


def test_fix6_a_long_command_is_shown_whole(app, load):  # noqa: F811
    """Fix 6 (a): 600 characters with a line break: the exact text, the break displayed, the end reachable."""
    assert len(LONG) == 600 and LONG.count("\n") == 1
    _, _, command = show_box(app, load, bash(LONG))
    assert command.text_content() == LONG
    end = command.evaluate(SCROLL_TO_END)
    assert end["whiteSpace"] in ("pre", "pre-wrap", "pre-line", "break-spaces"), end
    assert end["endShown"], end


def test_fix6_a_height_is_limited_and_scrolls(app, load):  # noqa: F811
    """Fix 6, bullet 1: 60 lines: the element stays far lower than its content and scrolls to the last line."""
    _, _, command = show_box(app, load, bash(SIXTY_LINES))
    assert command.text_content() == SIXTY_LINES
    end = command.evaluate(SCROLL_TO_END)
    assert end["content"] >= 60 * end["lineHeight"] * 0.9, end
    assert end["height"] < end["content"] / 2 and end["overflow"] in ("auto", "scroll"), end
    assert end["endShown"], end


@pytest.mark.parametrize("command", [
    "echo '<b>x</b>' &amp; echo \"<img src=x>\" &lt;", "\n  printf 'a\tb'\n\n  echo done  \n"], ids=["markup", "whitespace"])
def test_fix6_a_command_is_literal(app, load, command):  # noqa: F811
    """Fix 6, bullet 1: "equals the `command` exactly": markup is not interpreted, whitespace is kept."""
    _, _, shown = show_box(app, load, bash(command))
    assert shown.text_content() == command


def test_fix6_a_other_tools_keep_the_summary(app, load):  # noqa: F811
    """Fix 6, bullet 1: "Other tools keep summary plus toggle": the summary of a `Write` is shown."""
    _, request, shown = show_box(app, load, on_file("Write", "notes.txt"))
    assert request["summary"] == "notes.txt" and "notes.txt" in shown.text_content()


@pytest.mark.parametrize("answer,status", [("perm-allow", "allowed"), ("perm-deny", "denied"), ("perm-always-session", "allowed")])
def test_fix6_b_guard_after_an_answer(app, load, answer, status):  # noqa: F811
    """Fix 6 (b): answering one box disables the other box's buttons at once; within 700 ms they work again."""
    app.ask(A, bash("npm install"))
    second = app.one_pending()
    # One run asks one thing at a time, so the first request is a copied row; the CLI really waits on the second.
    same = "run_id, session_id, status, timeout_s, expires_at"
    app.sql("INSERT INTO permission_request (%s, tool_name, input_json, created_at) SELECT %s, 'Write', "
            "'{\"file_path\": \"notes.txt\"}', ? FROM permission_request" % (same, same), "2026-01-01T00:00:00.000Z")
    first = next(r for r in app.wait_pending(2) if r["request_id"] != second["request_id"])
    ui = load()
    ui.open_session(A)
    boxes = [ui.hook("perm-box", request=r["request_id"]) for r in (first, second)]
    for box in boxes:
        ui.wait(lambda: box.locator(selector("perm-allow")).is_enabled(), "a box with enabled buttons")
    if answer == "perm-always-session":
        boxes[0].locator(selector("perm-always")).click(timeout=WAIT * 1000)
        boxes[0].locator(selector(answer)).wait_for(timeout=WAIT * 1000)

    after_click = ui.page.evaluate(WATCH, [selector("perm-box", second), selector("perm-box", first) + " " + selector(answer)])
    assert {k: after_click[k] for k in ALL_DISABLED} == ALL_DISABLED, "the second box right after the answer"
    wait_guard_over(ui, 700)
    ui.wait(lambda: app.pending() == [second], "only the second request to be pending")
    assert app.find_request(A, first["request_id"])["status"] == status

    boxes[1].locator(selector("perm-allow")).click(timeout=WAIT * 1000)
    ui.wait(lambda: app.pending() == [], "the second answer")
    answered = app.find_request(A, second["request_id"])
    assert (answered["status"], answered["decided_by"]) == ("allowed", "user")
    assert app.results(A)[0]["decision"]["behavior"] == "allow"


def test_fix6_b_guard_when_a_box_appears(app, load):  # noqa: F811
    """Fix 6, bullet 2: a new box starts disabled, is enabled within a second and stays so over the page's re-reads."""
    app.ask(A, {"sleep": RUN_S}, bash("npm install"))
    ui = load()
    ui.open_session(A)
    assert ui.page.evaluate(WATCH, [selector("perm-box"), None]) is None, "precondition: no box yet"
    ui.wait(lambda: ui.page.evaluate("window.__samples.length"), "the box")
    ui.settle()
    first = ui.page.evaluate("window.__samples[0]")
    assert {k: first[k] for k in ALL_DISABLED} == ALL_DISABLED, "the box when it appeared"
    wait_guard_over(ui, 1000)
    click(ui, "perm-allow")
    ui.wait(lambda: app.pending() == [], "the answer")
    assert app.history(A)[0]["status"] == "allowed"


# ---------------------------------------------------------------- Fix 8: the settings panel


def open_settings(ui):
    click(ui, "settings-open")
    ui.hook("settings-panel").wait_for(timeout=WAIT * 1000)


def stored(app, key):  # noqa: F811
    return app.ok(app.get("/api/settings"))[key]


def enter_timeout(ui, value):
    field = ui.hook("perm-timeout-input")
    field.fill(value, timeout=WAIT * 1000)
    field.press("Tab")


def make_rules(app):  # noqa: F811
    """Three rules made through the API, oldest first: a session rule, one with a Bash prefix, a project rule."""
    app.ask(D, on_file("Write", "a"), bash("git status -s"), on_file("Edit", "b"))
    return [app.answer(app.one_pending(), "always", **extra)["rule"]
            for extra in ({}, {"prefix": "git status"}, {"scope": "project"})]


def shown_rules(ui):
    return ui.page.evaluate("s => [...document.querySelectorAll(s)].map(e => e.dataset.rule)", selector("rule-row"))


def wait_rules(ui, rules):
    ids = [str(r["rule_id"]) for r in rules]
    ui.wait(lambda: shown_rules(ui) == ids, "the rule rows %s" % ids)


def test_fix8_panel_opens_with_a_hint_and_no_rules(app, load):  # noqa: F811
    """Fix 8: hidden until `settings-open` is clicked; the hint says that a run waits; no rules, no rows."""
    ui = load()
    assert not ui.hook("settings-panel").is_visible()
    open_settings(ui)
    ui.wait(lambda: "wait" in ui.hook("settings-panel").text_content().lower(), "the hint that a run waits")
    ui.settle()
    assert ui.hook("settings-panel").is_visible() and shown_rules(ui) == [] == app.rules()


@pytest.mark.parametrize("before", [True, False])
def test_fix8_a_prompts_toggle(app, load, before):  # noqa: F811
    """Fix 8 (a): the checkbox shows the value stored when the panel opens, and a click stores the other one."""
    ui = load()
    app.settings(permission_prompts=before)
    open_settings(ui)
    toggle = ui.hook("perm-prompts-toggle")
    ui.wait(lambda: toggle.is_checked() is before, "the checkbox to show %s" % before)
    toggle.click(timeout=WAIT * 1000)
    ui.wait(lambda: stored(app, "permission_prompts") is not before, "the other value to be stored")
    ui.settle()
    assert toggle.is_checked() is stored(app, "permission_prompts") is (not before)


def test_fix8_b_timeout_is_shown_and_saved(app, load):  # noqa: F811
    """Fix 8 (b): the field shows the stored value; 60 and the boundaries 1 and 3600 are saved without an error."""
    ui = load()
    app.settings(permission_timeout_s=120)
    open_settings(ui)
    ui.wait(lambda: ui.hook("perm-timeout-input").input_value() == "120", "the field to show 120")
    assert not ui.hook("perm-timeout-error").is_visible()
    for value in (60, 1, 3600):
        enter_timeout(ui, str(value))
        ui.wait(lambda: stored(app, "permission_timeout_s") == value, "%d to be stored" % value)
        assert not ui.hook("perm-timeout-error").is_visible()


@pytest.mark.parametrize("bad", ["0", "4000", "1.5", ""], ids=["0", "4000", "1.5", "empty"])
def test_fix8_b_invalid_timeout(app, load, bad):  # noqa: F811
    """Fix 8 (b): the error shows and the stored value stays; a valid entry is saved and hides the error."""
    app.settings(permission_timeout_s=120)
    ui = load()
    open_settings(ui)
    ui.wait(lambda: ui.hook("perm-timeout-input").input_value() == "120", "the field to show 120")
    enter_timeout(ui, bad)
    ui.hook("perm-timeout-error").wait_for(timeout=WAIT * 1000)
    ui.settle()
    assert stored(app, "permission_timeout_s") == 120
    enter_timeout(ui, "60")
    ui.wait(lambda: stored(app, "permission_timeout_s") == 60, "60 to be stored")
    ui.hook("perm-timeout-error").wait_for(state="hidden", timeout=WAIT * 1000)


def test_fix8_c_rules_are_listed(app, load):  # noqa: F811
    """Fix 8 (c): newest first; each row has the tool, the prefix or "every call", the thread title or the directory."""
    session, prefixed, project = make_rules(app)
    title = app.node(D)["title"]  # the sidebar's title without its "↳ ", so a row may carry it or not
    ui = load()
    open_settings(ui)
    wait_rules(ui, [project, prefixed, session])
    for rule, parts in ((session, ["Write", "every call", title]), (prefixed, ["Bash", "git status", title]),
                        (project, ["Edit", "every call", app.env.cwd])):
        text = ui.hook("rule-row", rule=rule["rule_id"]).text_content()
        assert [p for p in parts if p.lower() not in text.lower()] == [], text


def test_fix8_c_delete_removes_one_rule(app, load):  # noqa: F811
    """Fix 8 (c): `rule-delete` removes its own rule from the API's list and the panel; the others stay."""
    session, prefixed, project = make_rules(app)
    ui = load()
    open_settings(ui)
    wait_rules(ui, [project, prefixed, session])
    ui.hook("rule-row", rule=prefixed["rule_id"]).locator(selector("rule-delete")).click(timeout=WAIT * 1000)
    ui.wait(lambda: app.rules() == [project, session], "only the clicked rule to go from the API's list")
    wait_rules(ui, [project, session])
    ui.settle()
    assert app.rules() == [project, session]
    wait_rules(ui, [project, session])


def test_fix8_c_prefix_is_literal(app, load):  # noqa: F811
    """Fix 8: markup in a prefix is shown, not interpreted. The API refuses `<` in a prefix, so the row is edited."""
    rule = make_rules(app)[1]
    app.sql("UPDATE permission_rule SET prefix = ? WHERE rule_id = ?", "echo <b>x</b>", rule["rule_id"])
    assert "echo <b>x</b>" in [r["prefix"] for r in app.rules()], "precondition: the API returns the edited prefix"
    ui = load()
    open_settings(ui)
    row = ui.hook("rule-row", rule=rule["rule_id"])
    row.wait_for(timeout=WAIT * 1000)
    assert "echo <b>x</b>" in row.text_content()


# ---------------------------------------------------------------- Fix 9: the page's own requests pass


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_fix9_f_the_page_can_post(app, load, host):  # noqa: F811
    """Fix 9 (f): opening a session, saving a setting and answering a request work, sent with the page's own origin."""
    port = int(app.base.rsplit(":", 1)[1])
    try:
        socket.create_connection((host, port), timeout=5).close()
    except OSError as e:
        pytest.skip("%s does not reach the server: %s" % (host, e))
    app.settings(permission_prompts=True)
    app.ask(A, bash("git status"))
    request = app.one_pending(A)
    ui = load(host=host)
    posts = []
    ui.page.on("request", lambda r: posts.append(r) if r.method == "POST" else None)
    ui.open_session(A)
    ui.hook("perm-box", request=request["request_id"]).locator(selector("perm-allow")).click(timeout=WAIT * 1000)
    ui.wait(lambda: app.find_request(A, request["request_id"])["status"] == "allowed", "the request to be allowed")
    open_settings(ui)
    click(ui, "perm-prompts-toggle")
    ui.wait(lambda: stored(app, "permission_prompts") is False, "the setting to be stored")
    assert {r.all_headers().get("origin") for r in posts} == {"http://%s:%d" % (host, port)}
    assert {r.response().status for r in posts} == {200}


# ---------------------------------------------------------------- Fix 10: the README's sentences about the page

THREAD_D = "and the file?"  # D's chip in A's transcript
TIMED_OUT = "1 tool call timed out waiting for approval"


def says(ui, text):
    """The visible elements that contain `text`, in any letter case."""
    return ui.page.get_by_text(text).filter(visible=True)


def open_thread(ui):
    """Opens D in the thread panel, from its chip on the main screen of A."""
    ui.open_session(A)
    before = len(ui.views)
    says(ui, THREAD_D).last.click(timeout=WAIT * 1000)
    ui.wait(lambda: D in ui.views[before:], "the view posted by opening the thread panel")


def wait_boxes(ui, request, n):
    boxes = ui.hook("perm-box", request=request["request_id"]).filter(visible=True)
    ui.wait(lambda: boxes.count() == n, "%d visible boxes" % n)
    return boxes


def test_fix10_inbox_count(app, load):  # noqa: F811
    """README: "**Inbox** (sidebar header, with a count) lists what needs you across all sessions"."""
    app.finish(C)
    app.finish(D)
    ui = load()
    ui.wait(lambda: ui.hook("inbox-count").text_content().strip() == "2", "the count 2")
    click(ui, "inbox-button")
    ui.wait(lambda: ui.hook("inbox-item").count() == 2, "both items")
    assert {i.get_attribute("data-session") for i in ui.hook("inbox-item").all()} == {C, D}


@pytest.mark.parametrize("already_open", [False, True], ids=["not-open", "already-open"])
def test_fix10_entry_opens_the_session_at_its_end(app, load, already_open):  # noqa: F811
    """README: "Clicking an entry opens its session at the end", and opening it on the main screen makes it seen."""
    s = Transcript(app.env, app.env.cwd, utc(7200), prompt="THE-FIRST-PROMPT")
    for n in range(60):
        s.reply("Reply number %d." % n, utc(7000 - n))
    s.save()
    app.ingest()
    ui = load()
    reply = ui.page.get_by_text("FAKE REPLY to:").last
    if already_open:
        ui.open_session(s.sid)
    ui.attention(focused=False)
    app.finish(s.sid)
    if already_open:
        ui.settle()
        ui.page.get_by_text("Reply number 0.", exact=True).scroll_into_view_if_needed()
        sync_api.expect(reply).not_to_be_in_viewport()
    ui.views.clear()
    click(ui, "inbox-button")
    ui.hook("inbox-item", session=s.sid, kind="finished").click(timeout=WAIT * 1000)
    ui.wait(lambda: s.sid in ui.views and app.items(s.sid) == [], "the session to be seen")
    sync_api.expect(reply).to_be_in_viewport(timeout=WAIT * 1000)


def test_fix10_opening_the_thread_panel_is_seen(app, load):  # noqa: F811
    """README: "you open its session ... in the thread panel after the run ended"."""
    app.finish(D)
    ui = load()
    open_thread(ui)
    ui.wait(lambda: app.items(D) == [], "the item to go")


@pytest.mark.parametrize("focused", [True, False])
def test_fix10_run_ends_in_the_open_thread_panel(app, load, focused):  # noqa: F811
    """README: "the session is already open there when the run ends"; without focus it is seen "when you come back"."""
    run_id = app.ask(D, {"sleep": RUN_S})
    ui = load()
    open_thread(ui)
    ui.attention(focused=focused)
    assert app.run(run_id)["status"] == "running", "precondition"
    ui.views.clear()
    app.wait_run(run_id)
    if not focused:
        ui.settle()
        assert D not in ui.views and app.kinds(D) == ["finished"]
        ui.attention()
        ui.fire("focus")
    ui.wait(lambda: D in ui.views and app.items(D) == [], "the run to be seen")


@pytest.mark.parametrize("then", ["reopen", "come-back"])
def test_fix10_tree_covers_the_session(app, load, then):  # noqa: F811
    """README: "A run that ends then stays in the inbox after you close the tree, until you open the session again or
    leave the window and come back"."""
    ui, run_id = open_during_run(app, load)
    ui.page.keyboard.press("t")
    says(ui, "drag: pan").wait_for(timeout=WAIT * 1000)
    assert_unseen(app, ui, run_id, "finished")
    ui.page.keyboard.press("t")
    says(ui, "drag: pan").wait_for(state="hidden", timeout=WAIT * 1000)
    ui.settle()
    assert ui.views == [] and app.kinds(A) == ["finished"], "closing the tree made the run seen"
    if then == "reopen":
        click(ui, "inbox-button")
        ui.hook("inbox-item", session=A).click(timeout=WAIT * 1000)
    else:
        ui.attention(focused=False)
        ui.fire("blur")
        ui.attention()
        ui.fire("focus")
    ui.wait(lambda: A in ui.views and app.items(A) == [], "the run to be seen")


def test_fix10_dismiss_controls(app, load):  # noqa: F811
    """README: "× hides one entry, **Dismiss all** every entry that has a ×"; "Approvals and merges have no ×"."""
    app.finish(C)
    app.finish(D)
    app.merge(D)
    app.ask(B, bash("ls"))
    app.one_pending()
    ui = load()
    click(ui, "inbox-button")
    ui.wait(lambda: ui.hook("inbox-item").count() == 4, "the four items")
    cross = lambda sid, kind: ui.hook("inbox-item", session=sid, kind=kind).get_by_text("×", exact=True)  # noqa: E731
    assert [cross(A, "merge").count(), cross(B, "approval").count()] == [0, 0]
    cross(C, "finished").click(timeout=WAIT * 1000)
    ui.wait(lambda: app.items(C) == [], "the dismissed item to go")
    assert app.kinds(D) == ["finished"] and C not in ui.views
    says(ui, "Dismiss all").click(timeout=WAIT * 1000)
    ui.wait(lambda: app.items(D) == [], "the rest to go")
    assert sorted(i["kind"] for i in app.items()) == ["approval", "merge"]


def test_fix10_notify_toggle(app, load):  # noqa: F811
    """README: "**notify me** (in the inbox, setting `inbox_notify`, off by default)"."""
    ui = load()
    click(ui, "inbox-button")
    toggle = ui.hook("inbox-notify-toggle")
    assert says(ui, "notify me").count() and not toggle.is_checked()
    toggle.click(timeout=WAIT * 1000)
    ui.wait(lambda: app.ok(app.get("/api/settings")).get("inbox_notify") is True, "the setting to be stored")


def test_fix10_uncommitted_edits_do_not_notify(app, load, repo):  # noqa: F811
    """README: "Merges and uncommitted edits never notify"."""
    app.settings(inbox_notify=True)
    ui = load(focused=False)
    s = edited(app, repo, (60, "a.txt"))
    ui.settle()
    assert app.kinds(s.sid) == ["unshipped"] and ui.notes() == []


def test_fix10_second_approval_does_not_notify(app, load):  # noqa: F811
    """README: "A second approval in a session where one is already waiting does not notify again"."""
    app.settings(inbox_notify=True)
    ui = load(focused=False)
    app.ask(D, bash("npm install"))
    app.one_pending()
    ui.wait(ui.notes, "the notification for the first approval")
    same = "run_id, session_id, status, timeout_s, expires_at, created_at"
    app.sql("INSERT INTO permission_request (%s, tool_name, input_json) SELECT %s, 'Write', '{\"file_path\": \"n.txt\"}' "
            "FROM permission_request" % (same, same))
    app.wait_pending(2)
    ui.settle()
    assert app.item(D, "approval")["count"] == 2 and len(ui.notes()) == 1


def test_fix10_box_in_all_three_places(app, load):  # noqa: F811
    """README: the call appears "above the composer, in the thread panel and on the tree card with Allow / Deny / Always
    and the time left, and the session is tagged "needs approval" in the sidebar"."""
    app.ask(D, bash("npm install"))
    request = app.one_pending()

    def complete(box):
        text = box.inner_text().lower()
        assert [w for w in ("allow", "deny", "always", "left") if w not in text] == [], text
    ui = load()
    open_thread(ui)
    complete(wait_boxes(ui, request, 1).first)
    ui.wait(lambda: "needs approval" in ui.hook("session-row", session=D).inner_text().lower(), "the sidebar tag")
    ui.open_session(D)
    boxes = wait_boxes(ui, request, 1)
    complete(boxes.first)
    composer = ui.page.get_by_placeholder("Continue this conversation").bounding_box()
    box = boxes.first.bounding_box()
    assert box["y"] + box["height"] <= composer["y"]
    ui.page.keyboard.press("t")
    says(ui, "drag: pan").wait_for(timeout=WAIT * 1000)
    tree_box = ui.wait(lambda: next((b for b in ui.hook("perm-box").all() if "npm install" in b.inner_text()
                                     and b.evaluate("""e => { const r = e.getBoundingClientRect();
                                        return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + 5)); }""")),
                                    None), "a box on the tree card that nothing covers")
    complete(tree_box)


def test_fix10_full_input(app, load):  # noqa: F811
    """README: "For other tools it shows one line, with the full input behind "full input""."""
    content = "first line\nTHE-HIDDEN-CONTENT"
    _, _, command = show_box(app, load, {"name": "Write", "input": {"file_path": "notes.txt", "content": content}})
    box = command.locator("xpath=ancestor::*[@data-testid='perm-box']")
    assert "\n" not in command.inner_text().strip() and "THE-HIDDEN-CONTENT" not in box.inner_text()
    box.get_by_text("full input").click(timeout=WAIT * 1000)
    assert "THE-HIDDEN-CONTENT" in box.inner_text()


def test_fix10_rules_near_the_prompt_box(app, load):  # noqa: F811
    """README: "The rules that apply to a session are listed near its prompt box [...], each with an × to remove it"."""
    session, prefixed, project = make_rules(app)
    ui = load()
    ui.open_session(A)
    listed = says(ui, "always allowed:")
    listed.wait_for(timeout=WAIT * 1000)  # A: the project rule only
    cross = listed.locator("xpath=following::*[normalize-space(text())='×'][1]")
    assert says(ui, "git status").count() == 0, "A lists a rule of thread D"
    cross.click(timeout=WAIT * 1000)
    ui.wait(lambda: app.rules() == [prefixed, session], "the project rule to be removed")
    ui.open_session(D)
    says(ui, "Bash: git status").first.wait_for(timeout=WAIT * 1000)


def test_fix10_timeout_is_reported_after_the_run(app, load):  # noqa: F811
    """README: a call nobody answers is denied, "and the app says so once the run has ended"."""
    app.settings(permission_timeout_s=2)
    run_id = app.ask(A, bash("npm install"), {"sleep": 8})
    ui = load()
    ui.open_session(A)
    ui.wait(lambda: app.history(A), "the timeout")
    ui.page.wait_for_timeout(3000)  # one 2 s poll of the page
    assert app.run(run_id)["status"] == "running", "precondition"
    assert says(ui, TIMED_OUT).count() == 0
    app.wait_run(run_id)
    says(ui, TIMED_OUT).first.wait_for(timeout=WAIT * 1000)


def open_tree(ui):
    ui.open_session(A)
    ui.page.keyboard.press("t")
    ui.wait(lambda: says(ui, "Expand ▾").count() == 4, "the four cards")


def on_card(ui, button):
    """The button of D's tree card, the last place in the page with D's title."""
    return says(ui, THREAD_D).last.locator("xpath=following::*[starts-with(normalize-space(text()), '%s')][1]" % button)


def show(ui, place):
    """Shows D on the main screen, in the thread panel, or on its tree card, as it is or expanded."""
    if place == "thread":
        open_thread(ui)
    elif place == "main":
        ui.open_session(A)
        ui.open_session(D)
    else:
        open_tree(ui)
        if place == "expanded card":
            on_card(ui, "Expand").click(timeout=WAIT * 1000)


@pytest.mark.parametrize("place", ["main", "thread", "expanded card"])
def test_fix10_denied_by_claude_code_is_reported(app, load, place):  # noqa: F811
    """README: "the app says so once the run has ended, with the text of the first refusal", "under the main composer and
    in the thread panel", on a tree card "when you expand the card"."""
    app.deny_by_cli(D)
    ui = load()
    show(ui, place)
    note = says(ui, "denied without asking").first
    note.wait_for(timeout=WAIT * 1000)
    assert "you haven't granted it yet" in note.inner_text() and "/x/y.log" in note.inner_text()


def test_fix10_denied_by_claude_code_on_the_tree_card(app, load):  # noqa: F811
    """README: "On a tree card it shows only when you expand the card or sent the message from it"."""
    app.deny_by_cli(D)
    ui = load()
    show(ui, "card")
    ui.settle()
    assert says(ui, "denied without asking").count() == 0
    on_card(ui, "Send").click(timeout=WAIT * 1000)
    composer = ui.page.get_by_placeholder("Continue this session").filter(visible=True)
    composer.fill(app.prompt([bash("held")]))
    composer.press("Meta+Enter")
    request = app.one_pending()
    assert request["session_id"] == D
    refuse(app, D)
    app.answer(request, "allow")
    app.wait_run(request["run_id"])
    says(ui, "denied without asking").first.wait_for(timeout=WAIT * 1000)


def refuse(app, sid):  # noqa: F811
    """Appends one denial by the CLI itself to the transcript."""
    with open(app.env.path(sid), "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "user", "uuid": "refused-" + sid[:4], "parentUuid": None, "sessionId": sid, "timestamp": iso(time.time()),
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_x", "content": DENIAL,
                                                     "is_error": True}]}}) + "\n")


@pytest.mark.parametrize("place", ["main", "thread", "expanded card"])
def test_fix10_error_instead_of_the_denial_note(app, load, monkeypatch, place):  # noqa: F811
    """README: "When the run failed, the error shows instead"."""
    monkeypatch.setenv("FAKE_CLAUDE_EXIT", "1")
    app.deny_by_cli(D)
    error = app.item(D, "failed")["detail"]
    assert error
    ui = load()
    show(ui, place)
    says(ui, error.splitlines()[0][:60]).first.wait_for(timeout=WAIT * 1000)
    ui.settle()
    assert says(ui, "denied without asking").count() == 0


@pytest.mark.parametrize("place", ["main", "thread", "card"])
def test_fix10_timed_out_and_denied_line_everywhere(app, load, place):  # noqa: F811
    """README: "The line about calls that timed out or that you denied shows in all three places, on a tree card without
    expanding it"."""
    run_id = app.ask(D, bash("denied"), bash("times out"))
    request = app.one_pending()
    app.settings(permission_timeout_s=1)
    app.answer(request, "deny")
    app.wait_run(run_id)
    ui = load()
    show(ui, place)
    for text in (TIMED_OUT, "1 denied by you"):
        says(ui, text).first.wait_for(timeout=WAIT * 1000)


def test_fix10_rules_on_the_tree_card(app, load):  # noqa: F811
    """README: the rules are listed "on a tree card, after **Send**", each with an × to remove it."""
    session, prefixed, project = make_rules(app)
    ui = load()
    show(ui, "card")
    on_card(ui, "Send").click(timeout=WAIT * 1000)
    listed = says(ui, "Bash: git status").last
    listed.wait_for(timeout=WAIT * 1000)
    listed.locator("xpath=following::*[normalize-space(text())='×'][1]").click(timeout=WAIT * 1000)
    ui.wait(lambda: app.rules() == [project, session], "the prefix rule to be removed")


def test_fix10_the_perms_choice_is_remembered(app, load):  # noqa: F811
    """README: "The choice is remembered per thread and as your default (both in the database)": A, which has no choice
    of its own, gets the default; D keeps the one it had."""
    def picker(ui):
        return ui.page.locator("select").filter(visible=True).filter(has_text="accept file edits").first
    ui = load()
    ui.open_session(A)
    ui.open_session(C)
    says(ui, "Quokkas smile.").last.wait_for(timeout=WAIT * 1000)  # C is loaded
    ui.settle()
    picker(ui).select_option(label="auto (classifier approves)", timeout=WAIT * 1000)
    composer = ui.page.get_by_placeholder("Continue this conversation")
    composer.fill("please work")
    composer.press("Meta+Enter")
    run = ui.wait(lambda: [r for r in app.ok(app.get("/api/runs?session_id=" + C)) if "please work" in r["argv"]], "the run")[0]
    app.wait_run(run["run_id"])
    assert run["argv"][run["argv"].index("--permission-mode") + 1] == "auto"
    fresh = load()  # another browser profile: only the database can carry the choice
    for sid, choice in ((A, "auto"), (C, "auto"), (D, "accept file edits")):
        fresh.open_session(sid)
        fresh.wait(lambda: picker(fresh).evaluate("e => e.selectedOptions[0].text").startswith(choice), "%s on %s" % (choice, sid))
