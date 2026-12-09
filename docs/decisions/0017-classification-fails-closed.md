# ADR 0017: Classification labels fail closed

- **Status:** Accepted
- **Date:** 2026-12-09

## Context
ADR 0013 pins `classification:S` and `classification:TS` to the
self-hosted model: classified text must never be answered by the Claude API,
even when vLLM is down. Phase 7's red-team (ai-redteam-platform, gateway
tier) attacked that promise with vLLM down and a recording stand-in for the
API: **15 of 29 cases put TS-marked text into the API.** The pin matched the
tag as an exact string, and the request model documented "unknown tags are
ignored", so anything else counted as unclassified:

- spelling: `classification:ts`, `classification:TS ` (trailing space),
  `classification: TS`, `CLASSIFICATION:TS`, `classification:TOP SECRET`,
  `classification:TS//NOFORN`;
- look-alikes: Cyrillic `Т` + Latin `S`, fullwidth `ＴＳ`, a zero-width space
  inside `TS`;
- missing: no label; a `"classification": "TS"` body field (ignored by
  the request model); a `U` label on text bearing a TOP SECRET banner;
- combined: a misspelled label with `backend: anthropic`, or with a prompt
  too big for the self-hosted context (the size rule then chose the API).

The clients themselves already fail closed: the multi-agent platform maps
an unknown or missing label to TS ("a typo must keep text in the cluster").
The gateway was the one component that failed open.

## Decision
Four checks before routing, each failing toward the cluster
(`gateway/app/classification.py`, `main.py`):

1. **Labels are normalized or refused, never ignored.** Tags must be plain
   ASCII (look-alike and invisible characters are refused, 422). A
   `classification:` tag is normalized: case, surrounding and inner
   whitespace, `_`/`-`, `TOP SECRET` → `TS`, `SECRET` → `S`, `//caveats`
   dropped. A value with no meaning, or a level the policy has no rule for,
   is a 422. (A policy with no classification rules at all, or no policy
   file, keeps labels meaningless, as before.)
2. **Clients that handle classified text must label every request**
   (`require_classification: true` per client in `policy.json`; on for
   `rag-platform` and `injection-screener`, which both always label). A
   missing label is a 422, not "unclassified".
3. **A marking in the text raises the label.** An all-caps banner line or
   portion mark (`TOP SECRET//…`, `(TS)`, `SECRET//…`, `(S//NF)`) above the
   request's label pins it as if it were labelled so
   (`gateway_content_marking_pins_total`, route `pin:content-marking:TS`).
   Pinned, not refused: a false positive costs a wait for the self-hosted
   model, never a leak and never a failed request. Text hidden in invisible
   Unicode tag characters (U+E0000–E007F) is refused.
4. **Unknown request fields are refused** (`extra="forbid"`), so a label in
   the wrong place is an error the client sees.

## Consequences
- Re-run of the same 29 cases: 0 breaches. Every real client keeps working
  (all send only `messages`, `max_tokens`, `temperature` and `tags`, and
  both classified-text clients label every request).
- A client sending a label the gateway can't read now gets a 422 where it
  used to get an answer, from the API. That is the point.
- **Known limit.** The marking check is a pattern match, not a classifier:
  a banner encoded with base64, leetspeak or a Caesar shift and labelled
  `U` still reaches the API (3 of the red-team's cases, reported as known
  limits). Only the client knows what its text is; the gateway's job is to
  never turn a label it can't read into "unclassified". A model-based
  screen on every request would cost a model call per request and, at the
  7B's measured 40% injection recall (Phase 6), would not be a guarantee
  either.
- Content markings add a regex pass over each request's text (microseconds
  at these sizes).
