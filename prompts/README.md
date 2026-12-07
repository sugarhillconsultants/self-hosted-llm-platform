# Prompts

The prompt templates the eval gate measures (`evals/`, ADR 0005). A change to
any file here runs `.github/workflows/eval-gate.yml` on the pull request,
which fails if a capability's score drops beyond its tolerance.

| File | Used by | Capability scored |
|---|---|---|
| `rag-answer.system.txt`, `rag-answer.user.txt` | `enterprise-rag-platform`'s `POST /ask` (`app/generation.py`) | RAG groundedness |
| `injection-screen.user.txt` | `multi-agent-security-platform`'s injection screener (`guardrails/injection_screening.py`) | Injection screening |
| `assistant.system.txt` | The platform's default assistant prompt (new in Phase 5) | Refusal correctness |

Templates use `{{name}}` placeholders, filled by `evals/prompts.py`; an unknown
or unfilled placeholder is an error, not an empty string.

The first two are copies of the prompts in the client repos, made when
Phase 5 started. `rag-answer.system.txt` has since changed here (PR #12:
answer first, then cite, with an example of the format), which raised the
1.5B model's RAG score from 0.025 to 0.250 with Claude unchanged within its
noise; `enterprise-rag-platform` still has the original until it is ported. The gate measures these copies: a client that edits its own
copy is not gated until the change is made here too. Making the clients load
their prompts from this directory (or a published package) would close that
gap; it is listed in the README's next steps.
