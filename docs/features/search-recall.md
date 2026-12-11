# Search recall

Status: implemented (2026-12-11). Builds on the full-text index (README "Search") and find in tree
(`docs/features/tree-view.md`). Migration `0011.search-recall`.

## Problem

On 2026-12-11 a paper list was hunted for an hour through five headless continuations (about
68 USD) because the search could not find a message one remembers *roughly*. The message was in
the open family, four days old, and reachable by its paper's author name. What one remembered
was the question ("papers where they do QAT with a step size instead of a bit depth") and that
it was "the original list", older than the re-asks. The search failed that recall in five ways:

1. every word had to be in the message, with no stemming: "papers quantisation step size" missed
   a reply that never says "size", "learning" did not find "learned";
2. the re-asks of that morning, short prompts quoting the paper's title, outranked the original
   under BM25, and each search made it worse;
3. the hit list had no date and no sort, when "original" and "back then" mean oldest;
4. a hit was one block: a reply did not show the prompt it answered, which is what one remembers;
5. thinking and tool output mixed into the list, and a candidate in another family was out of
   reach (the tree search is family-scoped, the sidebar box filters titles only).

Nothing recorded what was searched, so the failure could only be reconstructed from transcripts.

## Feature

The search (`repo.search`, `GET /api/search`, `python -m forks search`) recalls instead of
matching:

- **Stemming.** `search_fts` is rebuilt with the porter stemmer: paper/papers, learn/learned/
  learning, quantise/quantised are one term. Prefix search (`word*`) still works.
- **Stop words dropped** ("the", "of", "to", ...) unless nothing else remains (`SEARCH_STOP`).
- **Tiers instead of all-or-nothing.** Every message holding any word is a candidate; it is
  tiered by how many of the words it holds (`matched` of `words`), down to half of them. Tiers
  go full matches first, then fewer; the sort orders inside a tier. The UI tags a partial hit
  with `k/n words`.
- **A reply holds its question's words.** For a reply or thinking block the words of the prompt
  it answered (nearest earlier human prompt in the session) count towards the tier, and the hit
  shows that prompt (`asked`, fork preamble stripped, capped). The question is what one remembers.
- **Date on every hit, three sorts.** `sort=rank` (best first, the default), `oldest`, `newest`.
- **Kinds.** `kinds=prompt,reply` (the UI default "messages") leaves thinking and tool output
  out; "everything" brings them back.
- **Scope.** `family=` as before, or none for everywhere; the UI has "this family / everywhere".
  A hit from another family is tagged with its project; choosing it switches the tree to that
  family, keeping the search, and opens the card at the hit.
- **Recorded.** Each `GET /api/search` (unless `log=0`) writes a `search_event` row (query,
  scope, sort, kinds, hit count, instance); `POST /api/search/pick {search_id, session_id,
  uuid, rank}` records which hit was opened. `search_event` is an app table (exported, backed
  up). This is how the next search problem gets diagnosed from data.

The three UI choices (scope, sort, kinds) persist in `localStorage` (`find.scope`, `find.sort`,
`find.kinds`).

## Interface

`GET /api/search?q=&family=&sort=rank|oldest|newest&kinds=prompt,reply&limit=&log=0|1`
returns hits `{session_id, uuid, line, role, ts, kind, snippet, matched, words, all, title,
project, asked, asked_line, search_id?}`. 400 on an unknown sort or a malformed family.

`POST /api/search/pick {search_id, session_id, uuid?, rank?}` -> `{ok}`. 400 without
`search_id` or `session_id`; `ok: false` for an unknown search.

`python -m forks search WORDS [--sort rank|oldest|newest] [--kinds prompt,reply] [--family SESSION]
[--limit N]`: the same hits as JSON. A headless run can call it to find a message instead of
grepping transcripts.

## Measured (the 2026-12-11 case, family of the root session, kinds prompt,reply, limit 100)

| query typed that morning                           | before (rank of the wanted reply) | after, best | after, oldest |
|----------------------------------------------------|-----------------------------------|-------------|---------------|
| papers quantisation step size                      | missing                           | 10          | 1             |
| learn the quantisation step size                   | missing                           | 17          | 4             |
| step size instead of bit depth                     | missing                           | 11          | 5             |
| papers QAT step size                               | missing                           | 4           | 2             |
| Oktay                                              | 5                                 | 4           | 2             |

A search over the whole index takes under 200 ms (7 k blocks).

## Deviations / not done

- The tokenizer change is in the migration, not in `docs/data-model/03-schema.sql`: that file
  mirrors the baseline migration line for line (`test_migration_file_matches_design_schema`).
- Headless runs are not told about `python -m forks search`; the prompt composition is unchanged.
- A prompt hit and the hit of its reply are two rows; the `asked` line is the visual link.
