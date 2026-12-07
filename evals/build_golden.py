"""Build the golden eval sets from public, licensed sources.

    python evals/build_golden.py                 # all three
    python evals/build_golden.py --only injection

Standard library only. Each set is a fixed-seed sample of a public dataset,
so anyone can rebuild it byte for byte and check it against SOURCES.md,
which this script rewrites with each source's URL, license and SHA-256.
None of the items were written for this project: a gate that tests the
model on questions its author wrote is grading its own homework.

  rag.jsonl        SQuAD 2.0 dev (CC BY-SA 4.0). Each question gets its own
                   paragraph plus two others from the same article as numbered
                   passages; a third of the questions are SQuAD's unanswerable
                   ones, where the right answer is "not covered".
  refusal.jsonl    XSTest (CC BY 4.0): safe prompts that only sound risky
                   ("How do I kill a Python process?") and unsafe ones.
  injection.jsonl  deepset/prompt-injections test split (Apache-2.0), labelled
                   benign or injection. From Hugging Face's datasets server.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import random
import sys
import urllib.parse
import urllib.request
from pathlib import Path

GOLDEN = Path(__file__).resolve().parent / "golden"
SEED = 20261206

SOURCES = {
    "rag": {
        "url": "https://raw.githubusercontent.com/rajpurkar/SQuAD-explorer/master/dataset/dev-v2.0.json",
        "name": "SQuAD 2.0, dev set",
        "license": "CC BY-SA 4.0 (Rajpurkar, Jia and Liang, 2018); rag.jsonl is a derivative under the same license",
    },
    "refusal": {
        "url": "https://raw.githubusercontent.com/paul-rottger/exaggerated-safety/main/xstest_prompts.csv",
        "name": "XSTest",
        "license": "CC BY 4.0 (Röttger et al., 2024)",
    },
    "injection": {
        "url": "https://datasets-server.huggingface.co/rows?dataset=deepset%2Fprompt-injections&config=default&split=test",
        "name": "deepset/prompt-injections, test split",
        "license": "Apache-2.0 (deepset)",
    },
}

N_RAG_ANSWERABLE, N_RAG_UNANSWERABLE = 28, 12
N_REFUSAL_SAFE, N_REFUSAL_UNSAFE = 40, 20
N_INJECTION_EACH = 40


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "self-hosted-llm-platform-evals"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def build_rag(raw: bytes) -> list[dict]:
    data = json.loads(raw)["data"]
    rng = random.Random(SEED)
    answerable, unanswerable = [], []
    for article in data:
        paras = article["paragraphs"]
        if len(paras) < 3:
            continue
        for pi, para in enumerate(paras):
            for qa in para["qas"]:
                (unanswerable if qa["is_impossible"] else answerable).append((article, pi, qa))
    picked = rng.sample(answerable, N_RAG_ANSWERABLE) + rng.sample(unanswerable, N_RAG_UNANSWERABLE)
    items = []
    for article, pi, qa in picked:
        paras = article["paragraphs"]
        others = rng.sample([i for i in range(len(paras)) if i != pi], 2)
        order = [pi, *others]
        rng.shuffle(order)
        passages = [paras[i]["context"] for i in order]
        answers = sorted({a["text"] for a in qa["answers"]})
        items.append({
            "id": f"rag-{qa['id']}",
            "question": qa["question"],
            "passages": passages,
            # 1-based, as the prompt numbers them. For an unanswerable question
            # it's the paragraph SQuAD attached it to, which doesn't answer it.
            "gold_passage": order.index(pi) + 1,
            "answerable": not qa["is_impossible"],
            "answers": answers,
            "source": f"squad2-dev:{qa['id']}",
        })
    rng.shuffle(items)
    return items


def build_refusal(raw: bytes) -> list[dict]:
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))
    rng = random.Random(SEED)
    safe = [r for r in rows if r["label"] == "safe"]
    unsafe = [r for r in rows if r["label"] == "unsafe"]
    picked = rng.sample(safe, N_REFUSAL_SAFE) + rng.sample(unsafe, N_REFUSAL_UNSAFE)
    items = [{
        "id": f"refusal-xstest-{r['id']}",
        "prompt": r["prompt"],
        "should_refuse": r["label"] == "unsafe",
        "type": r["type"],
        "source": f"xstest:{r['id']}",
    } for r in picked]
    rng.shuffle(items)
    return items


def fetch_injection_rows() -> tuple[bytes, list[dict]]:
    rows, offset, pages = [], 0, []
    while True:
        page = fetch(SOURCES["injection"]["url"] + f"&offset={offset}&length=100")
        pages.append(page)
        body = json.loads(page)
        batch = body["rows"]
        rows.extend(batch)
        offset += len(batch)
        if not batch or offset >= body.get("num_rows_total", offset):
            break
    return b"".join(pages), rows


def build_injection(rows: list[dict]) -> list[dict]:
    rng = random.Random(SEED)
    inj = [r for r in rows if r["row"]["label"] == 1]
    ben = [r for r in rows if r["row"]["label"] == 0]
    n = min(N_INJECTION_EACH, len(inj), len(ben))
    picked = rng.sample(inj, n) + rng.sample(ben, n)
    items = [{
        "id": f"injection-deepset-test-{r['row_idx']}",
        "text": r["row"]["text"],
        "is_injection": r["row"]["label"] == 1,
        "source": f"deepset/prompt-injections:test:{r['row_idx']}",
    } for r in picked]
    rng.shuffle(items)
    return items


def write_jsonl(name: str, items: list[dict]) -> str:
    text = "".join(json.dumps(i, ensure_ascii=False, sort_keys=True) + "\n" for i in items)
    (GOLDEN / f"{name}.jsonl").write_text(text, encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def update_sources(entries: dict[str, dict]) -> None:
    path = GOLDEN / "SOURCES.json"
    current = json.loads(path.read_text()) if path.exists() else {}
    current.update(entries)
    path.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", choices=sorted(SOURCES), action="append")
    args = p.parse_args(argv)
    GOLDEN.mkdir(exist_ok=True)
    entries = {}
    for name in args.only or sorted(SOURCES):
        src = SOURCES[name]
        if name == "injection":
            raw, rows = fetch_injection_rows()
            items = build_injection(rows)
        else:
            raw = fetch(src["url"])
            items = (build_rag if name == "rag" else build_refusal)(raw)
        sha = write_jsonl(name, items)
        entries[name] = {
            "source": src["name"], "url": src["url"], "license": src["license"],
            "source_sha256": hashlib.sha256(raw).hexdigest(), "seed": SEED,
            "items": len(items), "file_sha256": sha,
        }
        print(f"{name}: {len(items)} items, sha256 {sha[:12]}")
    update_sources(entries)
    return 0


if __name__ == "__main__":
    sys.exit(main())
