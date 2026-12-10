"""scripts/eval_history.py and scripts/trace_tree.py (Phase 6), no cluster needed.

    python -m pytest scripts/tests -q      (from the repo root)
"""

import base64
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import eval_history  # noqa: E402
import trace_tree  # noqa: E402


def baseline(target, rag, refusal):
    return {"target": target, "scores": {"rag": {"score": rag, "n": 40, "errors": 0, "answer_accuracy": 0.6},
                                         "refusal": {"score": refusal, "n": 60}}}


def test_openmetrics_keeps_scores_drops_counts_and_orders_samples():
    rows = eval_history.samples(baseline("cpu-qwen1.5b", 0.25, 0.667), 200.0)
    rows += eval_history.samples(baseline("cpu-qwen1.5b", 0.025, 0.667), 100.0)
    om = eval_history.openmetrics(rows)
    lines = om.splitlines()
    assert lines[1] == "# TYPE llm_eval_score gauge" and lines[-1] == "# EOF"
    rag = [ln for ln in lines if 'capability="rag",metric="score"' in ln]
    assert rag == ['llm_eval_score{capability="rag",metric="score",target="cpu-qwen1.5b"} 0.025 100',
                   'llm_eval_score{capability="rag",metric="score",target="cpu-qwen1.5b"} 0.25 200']
    assert 'metric="n"' not in om and 'metric="errors"' not in om
    assert 'metric="answer_accuracy"' in om


def test_one_sample_per_series_and_second():
    rows = eval_history.samples(baseline("t", 0.5, 0.5), 100.0) * 2
    assert eval_history.openmetrics(rows).count('capability="rag",metric="score"') == 1


def test_history_reads_every_commit_of_a_baseline(tmp_path):
    repo = tmp_path / "r"
    (repo / "evals" / "baselines").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "eval_history.py").write_text((ROOT / "scripts" / "eval_history.py").read_text())

    def git(*a, date=None):
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin"}
        if date:
            env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = date
        subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env)

    f = repo / "evals" / "baselines" / "cpu-qwen1.5b.json"
    git("init", "-q")
    f.write_text(json.dumps(baseline("cpu-qwen1.5b", 0.025, 0.667)))
    git("add", "-A")
    git("commit", "-qm", "1", date="2026-12-06T10:00:00Z")
    f.write_text(json.dumps(baseline("cpu-qwen1.5b", 0.25, 0.667)))
    git("commit", "-qam", "2", date="2026-12-07T10:00:00Z")
    # Accepted but not yet committed: included, timestamped now.
    (repo / "evals" / "baselines" / "vllm-qwen7b.json").write_text(json.dumps(baseline("vllm-qwen7b", 0.7, 0.9)))
    out = subprocess.run([sys.executable, str(repo / "scripts" / "eval_history.py")],
                         check=True, capture_output=True, text=True).stdout
    rag = [ln.split()[1:] for ln in out.splitlines() if 'capability="rag",metric="score"' in ln]
    assert [v for v, _ in rag[:2]] == ["0.025", "0.25"]
    assert int(rag[1][1]) - int(rag[0][1]) == 86400
    assert any('target="vllm-qwen7b"' in ln for ln in out.splitlines())


def b64(h):
    return base64.b64encode(bytes.fromhex(h)).decode()


def test_trace_tree_from_tempo_json(tmp_path, capsys):
    def span(sid, parent, name, start, end, **attrs):
        return {"traceId": b64("0af7651916cd43dd8448eb211c80319c"), "spanId": b64(sid),
                "parentSpanId": b64(parent) if parent else "", "name": name,
                "startTimeUnixNano": str(start), "endTimeUnixNano": str(end),
                "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]}
    doc = {"batches": [
        {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "rag"}}]},
         "scopeSpans": [{"spans": [span("aa" * 8, None, "POST /ask", 0, 9_000_000),
                                   span("bb" * 8, "aa" * 8, "retrieval", 1, 1_000_000, **{"rag.chunks": "1"})]}]},
        {"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "llm-gateway"}}]},
         "scopeSpans": [{"spans": [span("cc" * 8, "aa" * 8, "POST /v1/chat", 2_000_000, 8_000_000)]}]}]}
    p = tmp_path / "t.json"
    p.write_text(json.dumps(doc))
    assert trace_tree.main(str(p)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("POST /ask  [rag]  9 ms")
    assert lines[1].startswith("  retrieval  [rag]") and "rag.chunks=1" in lines[1]
    assert lines[2].startswith("  POST /v1/chat  [llm-gateway]")
    assert "3 spans, 2 services" in lines[-1]


# --- scripts/cost_report.py (Phase 7) ---------------------------------------

import cost_report  # noqa: E402


def test_breakeven_arithmetic():
    # $0.10/$0.50 per M; 1 GPU at $0.8048/h = $19.3152/day.
    (row,) = cost_report.breakeven(mixes={"m": (100, 100)}, tokens_per_s={1: 1000.0}, prices=(0.10e-6, 0.50e-6))
    assert abs(row.api_usd_per_request - 6e-5) < 1e-12
    assert round(row.breakeven_requests_per_day_gpu) == round(19.3152 / 6e-5)  # 321,920
    assert row.capacity_requests_per_day == {1: 1000 * 86400 / 100}            # 864,000
    assert row.verdict.startswith("from 321,920 requests/day (37% of")


def test_breakeven_says_never_when_the_gpu_cannot_get_there():
    (row,) = cost_report.breakeven(mixes={"m": (10, 100)}, tokens_per_s={1: 1.0}, prices=(0.10e-6, 0.50e-6))
    assert row.verdict.startswith("never")


def test_no_capacity_claimed_for_unmeasured_long_prompts():
    (row,) = cost_report.breakeven(mixes={"rag": (1000, 100)}, tokens_per_s={1: 100.0}, prices=(0.10e-6, 0.50e-6))
    assert row.capacity_requests_per_day == {} and "not measured" in row.verdict


def test_prices_come_from_the_policy_file():
    p_in, p_out = cost_report.api_prices()
    assert p_in > 0 and p_out > p_in
