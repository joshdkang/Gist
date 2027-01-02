# Backend code review plan

A code review of the backend (`src/`), end to end, before deployment: one review followed from upload
to answer, in eight sessions. The backend is about 12,400 lines in 47 files, with about 4,000 lines of
tests and 15 migrations. Each session lists what to read, in order, how to see it run, the questions to
answer by the end, and what to look for as a reviewer. Everything is free to run unless marked as
costing money.

Findings go in `docs/review_notes.md` (one line each: file, what, why it matters), to be fixed or
recorded as decisions before deploying.

## Before starting (30 minutes)

- [ ] Read CLAUDE.md's target schema and design decisions, with [models.py](../src/models.py) open beside
  it. Every table comes up again later.
- [ ] Run `pytest` from `src/` once (about 90 seconds).

## 1. The skeleton: configuration, database, app, sign-in and access (1.5 hours)

Read:
- [config.py](../src/config.py): every setting and limit
- [database.py](../src/database.py), [main.py](../src/main.py)
- [auth.py](../src/auth.py): `get_current_user`, `get_or_create_user`
- [access.py](../src/access.py): `get_readable_entity`, `get_owned_entity`
- [check_rls.py](../src/check_rls.py) and migration `415000255ba0` in `src/alembic/versions/`

See it run:
- `GET /me` at http://localhost:8000/docs with a token from `python create_user.py EMAIL --print-token`.
- How `tests/conftest.py` signs in alice and bob with a key generated for the run.

Answer:
- [x] Why is an entity the user can't see a 404 even when it exists?
- [x] Why does the API connect as `postgres`, and what stops anyone reading the tables directly?
- [x] What happens on a user's first request?

Review for: the token checks (algorithm, audience, issuer, expiry); any endpoint without
`get_current_user`; anything that lets ids be probed.

## 2. Getting reviews in: entities, ingestion, uploads, the queue (2 hours)

Read:
- [entities.py](../src/entities.py), [routers/entities.py](../src/routers/entities.py)
- [ingestion.py](../src/ingestion.py): `normalize_text`, `compute_content_hash`, `parse_date`,
  `parse_rating`, `ingest_rows`
- [routers/imports.py](../src/routers/imports.py)
- [queueing.py](../src/queueing.py): `queue_analysis`
- [load_yelp.py](../src/load_yelp.py): the scripts take the same path as uploads

See it run:
- The upload, limit and queue tests in `tests/test_entities_api.py`
  (`pytest tests/test_entities_api.py -k upload`).
- An upload of a small CSV through the frontend to an entity of your own (it queues a run; nothing costs
  money until the worker runs).

Answer:
- [x] How does uploading the same file twice avoid duplicates when files have no review ids?
- [x] When does an upload queue nothing?
- [x] Why only one waiting job per entity, and why is a running job never reused?

Review for: the size and row limits; a file that isn't UTF-8; rating scales; what a malformed row does.

## 3. The worker and run tracking (1.5 hours)

Read:
- [worker.py](../src/worker.py): `claim_next_run`, `recover_stale_runs`, `process_run`, `analyze`,
  `analyze_items`, `recent_failure`
- [tracking.py](../src/tracking.py): `begin_step`, the heartbeat
- [routers/runs.py](../src/routers/runs.py)

See it run:
- `analysis_runs` and `run_steps` for entity 157 (the Fire Tablet): each row is one step the worker took.
- The worker tests in `tests/test_items.py`.

Answer:
- [x] What does `FOR UPDATE SKIP LOCKED` give?
- [x] How does a stopped worker's job get back into the queue?
- [x] Why is "never discovered" read from the saved discover step, not from the themes?
- [x] Why is a failed step skipped for an hour?

Review for: the order of the steps in `analyze`; two workers at once (never tried); a job interrupted
part way.

## 4. Analysis, part 1: discovery, classification, confirmation (2.5 hours)

The core of the system.

Read:
- [discover_themes.py](../src/discover_themes.py): `fetch_sample`, `build_system_prompt`,
  `request_themes`, `run_discovery`
- [classify_reviews.py](../src/classify_reviews.py): `load_theme_set`, `build_output_schema`,
  `classify_chunk`, `clean_assignments`, `resolve_review`, `save_classifications`
- [confirm_themes.py](../src/confirm_themes.py)
- The discovery and classification prompt versions in `docs/decisions.md`: why each rule exists.

See it run (costs a few cents): `python classify_reviews.py 11 --limit 20 --dry-run --include-processed` (every Cochon review is already tagged, so without it nothing is sent) classifies 20
reviews without saving and writes a report to read.

Answer:
- [x] How is the output's structure guaranteed (the schema, then `model_validate_json`)?
- [x] How does a new title become a candidate, or reuse one?
- [x] What happens to a review the model returns invalid twice?
- [x] Why are discovered themes provisional, and what demotes one?

Review for: review text steering the model (prompt injection); partial saves when a chunk fails; the
4% and 25-review threshold applied the same way everywhere.

## 5. Analysis, part 2: consolidation, promotion, items, embeddings (2 hours)

Read:
- [consolidate_themes.py](../src/consolidate_themes.py): `trigger_status`, `request_consolidation`,
  `apply_consolidation`, `promote_candidates`, `undo_consolidation`
- [describe_themes.py](../src/describe_themes.py)
- [extract_items.py](../src/extract_items.py), [group_items.py](../src/group_items.py)
- [embeddings.py](../src/embeddings.py), [embed_reviews.py](../src/embed_reviews.py)

See it run:
- `python consolidate_themes.py 11 --status` (free).
- `tests/test_items.py` and `tests/test_embeddings.py`.

Answer:
- [x] Why is a merge a pointer (`merged_into_id`), never a move? How is one undone?
- [x] What does `restates_theme` do to item counts?
- [x] What happens to an analysis when Voyage can't be reached?

Review for: merges staying one level deep; a grouping report applied after its names changed.

## 6. Reading results: counts, statistics, search (2.5 hours)

Read:
- [theme_stats.py](../src/theme_stats.py): `combine_sentiments`, `per_review_theme_sentiment`,
  `theme_sentiment_counts_by`, `theme_trend` (every count on every page goes through these)
- [routers/themes.py](../src/routers/themes.py): `list_themes`, the changes and ratings endpoints, a
  theme's reviews, items
- [rating_stats.py](../src/rating_stats.py): `bucket_ranges`, `rating_condition`
- [significance.py](../src/significance.py)
- [search.py](../src/search.py), [representative.py](../src/representative.py)
- [routers/reviews.py](../src/routers/reviews.py), [routers/exports.py](../src/routers/exports.py),
  [routers/ratings.py](../src/routers/ratings.py)

See it run:
- `tests/test_results_api.py`, `tests/test_reviews_api.py`, `tests/test_logic.py` (the significance
  tests).
- A number on a theme's page against its endpoint's response in the browser's network tab.

Answer:
- [x] How does a review raising two merged candidates count once, and with which sentiment?
- [x] Why Fisher's exact test, and why the Benjamini-Hochberg correction?
- [x] How does search by meaning choose its cutoff?
- [x] Why does every export call the JSON endpoint instead of counting again?

Review for: filters combining correctly (ratings, periods, search, item); queries per request; formula
escaping in the CSVs.

## 7. The chat assistant (2.5 hours)

Read:
- [routers/chat.py](../src/routers/chat.py): the limits, streaming, saving
- [chat.py](../src/chat.py): `INSTRUCTIONS` (prompt v22), `build_context`, `describe_page`,
  `answer_question`, `check_and_correct`
- [chat_tools.py](../src/chat_tools.py): `run_tool`, then `theme_items` and `search_reviews` in depth
- [verify_answer.py](../src/verify_answer.py), [answer_checks.py](../src/answer_checks.py)

See it run:
- `tests/test_chat.py`: its scripted client shows the order of events without calling the model.
- Any `src/chat_reports/chat_eval_*.json`: one answer's tool calls, draft, check and corrected answer.
- One question in the chat window (about 6 cents when the prompt cache is cold, and 1 of the account's 10 a day).

Answer:
- [x] How is the entity kept out of the model's hands?
- [x] Why is the tool loop written out instead of using the SDK's tool runner?
- [x] What happens to an answer when the check times out?
- [x] How are the daily spending ceiling and the question limit enforced?

Review for: review text treated as data, never as instructions; citations filtered to reviews shown;
the cost counted with the check's.

## 8. Evals and tests as a whole (1.5 hours)

Read:
- [evals/chat_questions.py](../src/evals/chat_questions.py) (the cases),
  [evals/verify_answers.py](../src/evals/verify_answers.py)
- `evals/labels.py`, `evals/codebook.py`, `evals/classification.py`, skimmed: how hand labels score
  discovery and classification

Answer:
- [x] What separates the development sets from the test sets, and why is a test set scored once?
- [x] What do the chat eval's automatic checks catch, and what can't they?

Review for: the gaps CLAUDE.md lists as untested (the rest of the worker, and classification and
consolidation with a stubbed model).

---

About 15 to 16 hours in all. Sessions 4, 6 and 7 are the heart of the system.
