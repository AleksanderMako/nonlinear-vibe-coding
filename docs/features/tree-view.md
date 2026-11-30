# Feature: explore a conversation as a tree, and talk to any node

Branch: `feat/data-model`. Builds on the drill-down sidebar and the
last-interacted ordering. Shared spec for the implementer and the black-box
tester.

## What it is

From any open session (root or fork), an "Explore as tree" action opens a tree
view of that session's whole conversation family: the root at the top, then
every fork as a child node, forks of forks below, to any depth. The default UI
(sidebar drill-down, transcript, thread panel) stays as it is; the tree is on
demand and replaces the main screen until closed.

## Required behaviour

- **Entry points:** a button in the main header of an open session ("Explore
  as tree"), and a keyboard shortcut documented in the README. The tree opens
  for the family of the current session (always from the root, with the
  current session highlighted). A "Close" control returns to the previous
  main screen state.
- **Layout:** a top-down tree with one card per session, edges from a parent
  to each fork. Children are ordered by `effective_last_interacted_at`
  descending, left to right. The layout must be computed by a well-known
  library or algorithm (for example d3-hierarchy's tree layout, vendored
  locally like the other libraries under `static/vendor/`), not an ad-hoc
  layout. The tree is pannable and zoomable, and fits to the viewport on open.
  Families with 50 nodes must stay usable.
- **Card content:** title, time of last interaction, model of the last reply,
  the anchored passage (for forks, the selection text, truncated), the last
  message preview (truncated), message count, a running indicator while a run
  is active, and an error marker when the last run failed.
- **Card actions:**
  - Open: shows that session on the main screen (closes the tree) and syncs
    the sidebar to its level.
  - Expand: shows the last few messages of the node inline on the card
    (collapsible) without leaving the tree.
  - Send: a composer on the card (text, model picker, permission picker,
    image paste) that continues that session, exactly like the existing
    continue composer. The reply appears on the card when it arrives, and the
    card shows the running indicator meanwhile. Sending on several cards at
    once must work, one active run per session as today (409 on a second one).
  - Fork from a card: highlight text in the card's expanded messages and fork
    from there, like in the thread panel; the new node appears in the tree
    without a reload.
- **Live updates:** while the tree is open, running cards poll and update, and
  new forks appear. Ordering of siblings updates when interactions happen.
- **Data:** the tree is served by one endpoint, `GET /api/tree?id=<any session
  id in the family>`, returning the root id and a list of nodes
  `{id, parent_id, title, last_interacted_at, effective_last_interacted_at,
  last_model, selection, last_message_preview, message_count, running,
  last_run_status, cut_line}` for the whole family. The endpoint is documented
  in `docs/data-model/04-interface.md`.
- **No regressions:** all existing features keep working; the test suite
  passes; health stays `ok`.

## Acceptance checks (black-box)

1. `GET /api/tree?id=<fork id>` returns the same family as `?id=<its root>`,
   with every session in the family exactly once and parent ids consistent
   with `/api/sessions`.
2. Open a root with at least two levels of forks: the tree shows all nodes,
   current node highlighted, siblings ordered by effective last interaction.
3. Pan, zoom, fit; Close returns to the transcript as it was.
4. Expand a card: its last messages render with markdown.
5. Send a haiku message from a fork card: the card shows running, then the
   reply; the session's transcript (main screen) contains the new exchange;
   the sidebar order moved it to the top.
6. Send on a second card while the first is running: both run; a second send
   on the same card gets a 409.
7. Fork from highlighted text in a card: the new child appears under that card
   without reload and in the sidebar after BACK/forward.
8. Open from a card: main screen shows that session, sidebar at its level.
9. Keyboard shortcut and README documented; `04-interface.md` documents the
   endpoint; test suite passes; health `ok`.
