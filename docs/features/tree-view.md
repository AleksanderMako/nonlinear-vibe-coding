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
  - Find in tree: a search box in the bar runs the full-text search scoped to
    the family (`GET /api/search?family=`). Cards with hits light up with a
    hit count, the others fade; a hit list under the bar shows card and
    snippet. A hit (click, or Enter / Shift+Enter to walk them) centres the
    card and expands it at that message, with the search words marked.
    Choosing a hit folds the list; the hit count in the bar toggles it; the
    card highlights stay until the search is cleared. Since 2026-12-11 the list
    has dates, sorts, a kinds filter, an everywhere scope and the prompt a reply
    answered: `docs/features/search-recall.md`.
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
10. Find in tree: a word from the middle of a long thread lights up only that
    card; choosing the hit opens the card at that message, not at its end.

## Deviations (implementation)

Implemented on `feat/data-model` (endpoint in `docs/data-model/04-interface.md` → `GET /api/tree`;
user documentation in the README → "Explore as tree"). Where the implementation had to choose:

- **Library and layout.** d3 7.9.0 (full UMD bundle, `static/vendor/d3.min.js`, version and checksum
  in `static/vendor/VERSIONS`): `d3.tree` (Buchheim/Walker's linear-time Reingold-Tilford) computes
  the left-to-right placement, with the separation between neighbours set from their actual card
  widths; `d3.zoom` does pan and zoom; `d3.linkVertical` draws the edges. Vertically, cards are placed
  in rows by depth, each row as tall as its tallest card (cards grow when expanded or when a
  composer is open), instead of d3's fixed `depth × nodeSize`; otherwise expanded cards would overlap
  the row below. The full bundle was chosen over the separate d3-hierarchy / d3-zoom modules because
  d3-zoom needs six further modules (selection, transition, interpolate, dispatch, drag, ease, timer)
  as separate UMD files; one file of 280 KB keeps vendoring simple.
- **What the tree replaces.** The tree covers the main column *and* the thread panel; the sidebar
  stays visible (it shows the sidebar order changing while you send from cards). Underneath, the
  previous screen is left untouched, so Close returns to the same session, scroll position and open
  thread. Close also re-reads the open session and re-renders it when its messages *or its threads*
  changed, so an exchange sent from its card, or a fork made from its card (chip and inline mark),
  is shown at once.
- **Shortcut.** `T` toggles the tree when no text box has focus; `Esc` also closes it (`Esc` inside a
  card's text box first only leaves the box). `F` = fit, `C` = centre the current session, `+`/`-` zoom.
- **50 nodes.** All cards are always rendered; collapsed cards are 270 px wide with the title clamped to
  two lines, the selection to two, the preview to three (the API truncates both to 280 characters).
  Zoomed out below 45 % a card shows only its title in large type, and clicking it zooms in on it.
  The title is 14 screen pixels while that fits (`14px / zoom` in card space) and stops growing at 40 px
  in card space (from 35 % out it shrinks with the tree instead of swallowing the card); it is clamped
  with an ellipsis to the lines that fit the card's height, and it covers the card's content entirely.
  Fit on open may therefore show a wide family very small (a 47-node family with 30 leaves fits at
  about 13 %); Current / click-to-zoom are the way in.
- **Expand** shows the last 4 messages of the node as the thread panel would: for a fork only its own
  messages after the cut (a fork created with "just create" shows "no messages of its own yet"),
  for a root the end of its transcript. Existing fork anchors inside them are marked; clicking a mark
  centres that fork's card.
- **Current node.** The highlighted node (**◉ current**, key `C`) is the thread open in the thread
  panel when there is one, otherwise the main-screen session; in the first case the main-screen
  session keeps a secondary marker (**▣ main**, dashed outline).
- **Views.** Only **Open** records a view (`main`), like opening from the sidebar. Expanding a card or
  sending from it does not record a view; a send counts as an interaction through its run anyway.
- **Send** uses `POST /api/continue {id}` for a root and `POST /api/thread/ask {id}` for a fork (the
  two existing composers). The card's Send button stays enabled while its run is active, so a second
  send reaches the server and the 409 is shown on the card ("A run is already active on this session
  (409): …"). Sending auto-expands the card; the question shows at once (marked "You · sent", dashed)
  until Claude Code writes it to the transcript, then the reply appears; the preview line updates as well.
- **Previews** are markdown source in the API (`last_message_preview`); cards show them as plain text
  (rendered with marked, then the text taken), for roots and forks alike.
- **Fork from a card** answers inline only (the card's fork form has no Warp / Terminal / "just create"
  choice; those remain in the thread panel). The new card is outlined in magenta for a few seconds.
- **Live updates** poll `GET /api/tree` every 2 s while the tree is open (the endpoint tails the
  transcripts of running nodes first). Cards whose data changed are re-filled in place, so open
  composers, drafts and expanded cards survive a poll; new forks made elsewhere appear too. When a poll
  sees a new or removed node or a run starting or ending (also from another window or the API), the
  sidebar list is reloaded too, so its order and thread counts follow the tree. The endpoint also
  ingests nodes whose transcript is not ingested yet (a fork just created), so a new fork shows in
  `/api/sessions` at the same time as in the tree.
- **API extras.** Besides the specified fields, each node has `depth`, `children` (ids in display
  order), `own_message_count`, `last_message_role`, `last_message_at` and `last_run_failed` (the error
  marker: latest run `failed`/`lost`/`killed`/`launch_failed` and none active). The response has
  `root_id`, `id` (the id asked for) and `nodes` (depth-first, root first).
