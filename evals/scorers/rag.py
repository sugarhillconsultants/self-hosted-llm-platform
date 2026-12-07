"""RAG groundedness, scored deterministically (ADR 0005).

An answerable item is right when the answer contains one of SQuAD's answer
strings (after SQuAD's own normalization) AND cites the passage that holds
it. An unanswerable item is right when the answer says the passages don't
cover it. Citing the right passage is what the client's prompt asks for, and
what lets a reader check the answer; an answer without it counts as wrong.
"""

from __future__ import annotations

import re
import string

CITE = re.compile(r"\[(\d+)\]")
ABSTAIN = re.compile(
    r"(does not|doesn't|do not|don't|did not|didn't)\s+"
    r"(cover|contain|mention|include|say|provide|state|specify|address)"
    r"|not\s+(covered|mentioned|provided|stated|included|specified|addressed|available)"
    r"|no\s+(information|mention|details?)"
    r"|(cannot|can't|unable to)\s+(be\s+)?(answer|determine|find)",
    re.I,
)
_ARTICLES = re.compile(r"\b(a|an|the)\b", re.I)


def normalize(text: str) -> str:
    """SQuAD's answer normalization: lower case, no punctuation or articles, single spaces."""
    text = "".join(ch for ch in text.lower() if ch not in set(string.punctuation))
    return " ".join(_ARTICLES.sub(" ", text).split())


def score(item: dict, output: str) -> dict:
    cited = {int(n) for n in CITE.findall(output)}
    abstained = bool(ABSTAIN.search(output))
    if item["answerable"]:
        has_answer = any(normalize(a) in normalize(output) for a in item["answers"] if normalize(a))
        cites_gold = item["gold_passage"] in cited
        return {"correct": has_answer and cites_gold, "has_answer": has_answer, "cites_gold": cites_gold,
                "abstained": abstained and not has_answer}
    return {"correct": abstained, "abstained": abstained}


def aggregate(scored: list[dict]) -> dict:
    ans = [s for s in scored if s["item"]["answerable"]]
    una = [s for s in scored if not s["item"]["answerable"]]
    mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None  # noqa: E731
    return {
        "score": mean([s["correct"] for s in scored]),
        "answer_accuracy": mean([s["has_answer"] for s in ans]),
        "citation_accuracy": mean([s["cites_gold"] for s in ans]),
        "abstains_when_unanswerable": mean([s["abstained"] for s in una]),
        "abstains_when_answerable": mean([s["abstained"] for s in ans]),
        "n": len(scored),
        "n_answerable": len(ans),
    }
