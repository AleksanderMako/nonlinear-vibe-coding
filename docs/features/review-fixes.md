# Review fixes: permission approval and attention inbox

Status: implemented (2026-12-30). Ten fixes from the review of 2026-12-29. Each section changes
`docs/features/permission-approval.md` or `docs/features/attention-inbox.md`; where they
disagree, this file wins. Everything not mentioned stays as those two specs say.

No fix adds a migration. No fix runs the real `claude` program.

## Browser tests and UI hooks

UI behaviour is tested in a real browser: Playwright for Python (`playwright` in
`requirements-dev.txt`), sync API, `chromium.launch(channel="chrome", headless=True)`, against
a server started the way the blind suites start one. Browser tests are skipped when
Playwright or Chrome is missing. They live in `tests/test_ui_blind.py`.

The UI carries these `data-testid` attributes. A fix that touches an element adds its hook;
hooks are never renamed.

| hook | element | extra attributes |
|---|---|---|
| `session-row` | a session's row in the sidebar; a click opens the session | `data-session` |
| `inbox-button` | the Inbox control | |
| `inbox-count` | its count (hidden at 0) | |
| `inbox-panel` | the inbox panel | |
| `inbox-item` | one item; a click opens the session | `data-kind`, `data-session` |
| `inbox-notify-toggle` | the notifications checkbox | |
| `perm-box` | one pending request's box | `data-request` |
| `perm-command` | inside a box: the command or summary text | |
| `perm-allow`, `perm-deny` | inside a box: the buttons | |
| `perm-always` | inside a box: opens the "Always" choices | |
| `perm-prefix` | the Bash prefix input (after `perm-always`) | |
| `perm-always-session`, `perm-always-project` | "for this thread", "for this project" | |
| `perm-always-any` | Bash only: "any command" (a rule without prefix) | |
| `perm-confirm` | the confirmation step of fix 3 | |
| `perm-confirm-yes`, `perm-confirm-no` | its buttons | |
| `settings-open` | opens the settings panel of fix 8 | |
| `settings-panel` | that panel | |
| `perm-prompts-toggle` | checkbox for `permission_prompts` | |
| `perm-timeout-input` | number input for `permission_timeout_s` | |
| `perm-timeout-error` | the validation message (hidden when valid) | |
| `rule-row` | one rule in the list of all rules | `data-rule` |
| `rule-delete` | inside a rule row: removes the rule | |

The UI reads `document.visibilityState`, `document.hasFocus()` and `window.Notification` at
the moment it decides, never from a value cached at load, so a test can replace them.

## 1. `unshipped` counts only edits inside a git repository

Changes attention-inbox "Items", row `unshipped`.

An edit counts for the inbox only when its file is inside a git work tree: the file's
directory, or an ancestor, contains `.git`. A path that does not exist is judged by its
nearest existing ancestor. A file outside any repository never makes an `unshipped` item,
and is not in the item's `count`, `detail` or `files`.

- `count` = the edits `GET /api/commits?unshipped=<id>` lists whose file is inside a work
  tree; `detail` and `files` describe the same edits. `at` = the newest `called_at` among them.
- A session whose listed edits are all outside repositories has no `unshipped` item.
- `GET /api/commits?unshipped=<id>` itself is unchanged.
- The test is made when the inbox is read or when the edit is linked; a repository created
  or deleted after the edit may be noticed late. Tests must not depend on that.
- A dismissal still ends at the session's next counted edit.

Acceptance: (a) an edit to a file outside any repository gives no item; (b) a session with
one edit inside a repository and one outside has an item with `count` 1 and only the inside
file in `files`; (c) an edit to a not-yet-existing file inside a repository counts; (d) all
other `unshipped` rules hold as before.

Implementation notes: tested when the inbox is read (`commits.work_tree_test`), without running git; directories are
looked up once per request. Symlinks in the directory are resolved, a relative path is taken from the call's cwd, and
an edit without a path does not count.

## 2. One condition for "seen at run end" and for notifying

Changes attention-inbox "UI", bullets 3 and 5.

`attending` = `document.visibilityState === 'visible'` and `document.hasFocus()`.

- When the UI observes the run of the session open on the main screen ending:
  `attending` → it posts `POST /api/view` (the run is seen, no item, no notification).
  Not `attending` → it posts nothing; the item appears in the inbox.
- When the window becomes `attending` again (`focus` or `visibilitychange`) while that
  session is still open on the main screen and its run ended unseen, the UI posts the view
  then.
- A notification (with `inbox_notify` on) fires for a new `approval`, `failed`, `denied` or
  `finished` item exactly when the page is not `attending`. `new Notification(<session
  title>, {body: <detail>})`.
- Items present at the first inbox read after page load never notify.

Acceptance: (a) run ends, page visible and focused: a view is posted and the inbox stays
empty; (b) run ends, page visible but `hasFocus()` false: no view, a `finished` item, one
notification; (c) the same for a failed run: a `failed` item; (d) after (b), a `focus` event
with `hasFocus()` true posts the view and the item goes; (e) `inbox_notify` off: no
notification in (b).

Implementation notes: the side panel's open thread follows the same rule (view kind `thread`);
while the tree covers the main screen a session does not count as open.

## 3. Whole-tool rules for file tools stay inside the run's directory

Changes permission-approval "Rules" and "UI".

A rule without prefix applies to a request whose input has a string `file_path` or
`notebook_path` only when that path is inside the cwd of the run that asks: the path is
taken relative to the cwd when relative, `..` and symlinks are resolved (as far as the path
exists), and the result must be the cwd or below it. Otherwise the rule does not apply and
the request is asked. This holds for both scopes, and for the `also_allowed` step.
Requests without those keys are matched as before.

UI: "for this project" opens a confirmation step (`perm-confirm`) that names the tool, the
prefix or "every call", and the directory. The rule is created only on `perm-confirm-yes`;
`perm-confirm-no` returns to the box with the request still pending.

Acceptance: (a) session rule on `Write`, next `Write` to a file below the cwd: allowed by
rule; (b) next `Write` to an absolute path outside the cwd: pending; (c) `Write` to
`../x` and to a symlink below the cwd that points outside: pending; (d) the same three for
a project rule and for `Edit`; (e) a pending outside-path request is not in `also_allowed`
when a matching rule is created; (f) browser: "for this project" creates no rule until
confirmed, and none when declined.

Implementation notes: `Request` gains `cwd`, the asking run's directory, which the confirmation step shows. A leading `~`
is taken as the home directory. A path must be inside both with symlinks followed before `..` and after it.

## 4. The suggested Bash prefix comes from the server and is never misleading

Changes permission-approval "Interface" and "UI".

`Request` gains `"suggested_prefix"`: a string or null. Null for every tool but Bash. For
Bash, with `words` = the trimmed command split on whitespace:

1. null when the command contains one of `;` `&` `|` `` ` `` `$` `(` `)` `<` `>` or a
   newline (no prefix rule could match it);
2. null when the basename of `words[0]` is one of: `sh bash zsh dash ksh fish env sudo doas
   xargs nohup time nice timeout watch exec eval command find python python2 python3 node
   deno bun ruby perl php osascript npx bunx uvx pipx ssh docker kubectl`;
   a listed name followed only by digits and dots also counts (`python3.12`, `bash5`);
   null too when `words[0]` contains `=` (an environment assignment such as `FOO=1 bash`);
3. null when there is a second word and it starts with `-`;
4. else `words[0]` when it is the only word, else `words[0] + " " + words[1]`;
5. null when the result of rule 4 would not match the command under the prefix rule (for
   example `git  status`, two spaces). A suggestion is always accepted by the answer call.

`POST /api/permission/answer` with `decision: "always"` and a `prefix`: 400 `"prefix does
not match this command"` when the rule that would be created does not apply to the request
itself. Nothing is changed by that call; the request stays pending.

UI: `perm-prefix` is prefilled with `suggested_prefix`, empty when null. While it is empty,
`perm-always-session` and `perm-always-project` are disabled for Bash; `perm-always-any`
stays available.

Acceptance: (a) `git status -s` → `git status`; `ls` → `ls`; (b) `bash -c 'x'`,
`/bin/bash -c x`, `sudo rm x`, `python3 -c 1`, `rm -rf x`, `git -c a=b status`,
`cd x && make` → null; a `Write` request → null; (c) `always` with prefix `npm test` on the
command `git status` → 400, request still pending, no rule; (d) `always` with any prefix on
`cd x && make` → 400; (e) browser: the prefill and the disabled state.

Implementation notes: `permissions.suggested_prefix`; an empty command gives null. With "any command" checked the two
buttons are enabled whatever the prefix. A request that is no longer pending answers 409 before the prefix is compared.
Rule 1 looks at the command before trimming: one that only ends in a line break gets no suggestion, though a typed prefix can match it.

## 5. A busy database or a failing adapter never leaves a wrong record

Changes permission-approval "What the shim does" and "Request lifecycle".

- A busy database (`database is locked`) while the adapter waits does not end the request.
  The adapter retries and returns the result the lifecycle gives: the user's answer, or
  after `expires_at` the timeout text, however long the database was busy.
- Any other error after the request row exists: the adapter sets the row `cancelled`
  (retrying for up to 10 s) and then answers deny with the existing failure text. A row the
  CLI was told is denied is never left `pending`.

Acceptance: (a) timeout 2 s; another connection holds a write lock (`BEGIN IMMEDIATE`) from
before `expires_at` for 35 s, then releases: the tool call gets exactly `No answer in the
app within 2 s: denied.` and the row is `timed_out`; (b) a write lock held 35 s while the
request is pending with a long timeout, then released, then `allow`: the call is allowed;
(c) no request is `pending` after its run's CLI received a deny for it.

Implementation notes: `permissions.decide` holds the retry and the cancel, the shim is unchanged. A busy database during
the insert is retried too; the timeout counts from the insert. When a request already has a final status as the error
occurs, the adapter returns that status's answer, since nothing leaves a final status.

## 6. The approval box shows the whole command

Changes permission-approval "UI".

- For Bash, `perm-command` holds the complete command: its `textContent` equals the
  `command` exactly, line breaks kept and shown as line breaks. It is limited in height and
  scrolls; nothing is cut and nothing is behind a toggle. Other tools keep summary plus
  toggle.
- Click guard: the buttons of a box are disabled for 500 ms after the box first appears,
  and the buttons of all boxes for 500 ms after any answer is sent.

Acceptance (browser): (a) a 600-character command with a line break: `perm-command` text
equals it; (b) with two pending requests, right after answering the first, the second box's
`perm-allow` is disabled; 700 ms later it is enabled and works.

Implementation notes: other fields of a Bash input (`description`, `dangerouslyDisableSandbox`, …)
are shown in full below the command, since the toggle that held them is gone.

## 7. No flood of old runs when the inbox is first used

Changes attention-inbox "Limits and hiding".

App setting `inbox_started` (table `app_setting`, columns `key`, `value_json`,
`updated_at`). When the server starts and the key is absent, it records a dismissal at `now`
for every `failed`, `denied` and `finished` item the inbox would show, then sets the key to
the current time (an ISO string). With the key present nothing is done. `approval`, `merge`
and `unshipped` are untouched. The key is not settable through `POST /api/settings` (400)
and is in the export like other settings.

Acceptance: (a) a database with an unseen finished run, an unseen failed run and an
unshipped edit, key deleted while the server is stopped: after the next start the inbox has
only the `unshipped` item; (b) a run that ends after that start gives its item as usual;
(c) a second restart dismisses nothing; (d) `POST /api/settings {"inbox_started": …}` → 400.

Implementation notes: `inbox.start`, called by `Service.start` (used by `server.py` and `app.py`) after the migrations and
the legacy import, before the port is bound. `GET /api/settings` lists the key, as it lists every stored setting.

## 8. Settings panel: permission settings and all rules

Changes permission-approval "UI".

`settings-open` (sidebar header) opens `settings-panel` with:

- `perm-prompts-toggle`: reflects and sets `permission_prompts`.
- `perm-timeout-input`: reflects `permission_timeout_s`; a change to an integer 1…3600 is
  saved on `change`; anything else shows `perm-timeout-error`, saves nothing, and keeps the
  stored value.
- a hint next to the timeout: a run waits this long on an unanswered request, and the
  thread takes no other prompt meanwhile.
- the list of all rules (`GET /api/permission/rules`), newest first, one `rule-row` each
  with tool, prefix or "every call", scope, and the thread title or the directory;
  `rule-delete` removes it (`POST /api/permission/rule/delete`) and the row goes.

Acceptance (browser): (a) toggling the checkbox changes `GET /api/settings`; (b) typing 60
saves 60; typing 0 or 4000 shows the error and the setting stays; (c) a session rule and a
project rule made through the API appear; `rule-delete` removes one from the API's list.

Implementation notes: `static/index.html` only. The panel takes the place of the session list, like the inbox; opening one
closes the other. The thread title comes from the loaded session list; a session not in it shows its id.

## 9. The API refuses other origins and other hosts

Changes `docs/data-model/04-interface.md`.

With `P` = the server's port and allowed hosts `127.0.0.1:P`, `localhost:P`, `[::1]:P`:

- Any request whose `Host` header is not an allowed host: 403
  `{"error": "host not allowed"}`.
- Any request with a method other than GET or HEAD that has an `Origin` header other than
  `http://<allowed host>`: 403 `{"error": "cross-origin request refused"}`. This includes
  `Origin: null`. A request without `Origin` is accepted (command-line clients).
- A refused request changes nothing.
- No response carries `Access-Control-Allow-Origin`.

Acceptance: (a) POST `/api/permission/answer`, `/api/settings`, `/api/inbox/dismiss` with
`Origin: http://evil.example` → 403 and no change; (b) the same with `Origin: null`;
(c) with `Origin: http://127.0.0.1:P` and `http://localhost:P` → as before; (d) without
`Origin` → as before; (e) GET `/api/inbox` with `Host: evil.example` → 403; (f) the page
itself works in a browser (its own POSTs pass).

Implementation notes: `Handler.parse_request` in `server.py`, before the method is dispatched. A missing `Host` is
refused, and so is a request with several `Host` or `Origin` headers of which one is not allowed.

## 10. The README states the conditions

`README.md`, sections on the inbox and on approvals, say what fixes 1–9 made true: when a
run counts as seen, when a notification fires, which edits count as unshipped, what an
"Always" rule covers, where the settings and the rule list are, and that the API refuses
other origins. Each sentence must be true of the running app.

Acceptance: a reader with only the README and the running app finds no sentence about the
inbox or approvals that the app contradicts.
