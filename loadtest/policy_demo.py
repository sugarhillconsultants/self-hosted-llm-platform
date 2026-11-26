"""Phase 4 gate, policy half: routing by classification, refusals, the 429.

    python loadtest/policy_demo.py [--url http://localhost:18080]

Each step prints the status, who answered, which rule decided (x-route),
the cost and the quota headers. Run with one vLLM replica Ready (the TS step
waits for it otherwise). Credentials from local/.env.eks.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from load import CLIENT_SECRET_VARS, read_env  # noqa: E402

Q = "In one sentence, what does a security incident report contain?"
LONG = "Background log line, repeated for size. " * 800  # ~32k chars: over the 8192-token self-hosted context


def token(c, env, cid):
    secret = env["CLIENT_SECRET"] if cid == env["CLIENT_ID"] else env[CLIENT_SECRET_VARS[cid]]
    r = c.post("/token", json={"client_id": cid, "client_secret": secret})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def show(label, r, expect):
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    parts = [f"{r.status_code}"]
    for h in ("x-served-by", "x-route", "x-fallback-reason", "retry-after",
              "x-quota-remaining-minute", "x-quota-remaining-day"):
        if h in r.headers:
            parts.append(f"{h}={r.headers[h]}")
    if data.get("cost_usd") is not None:
        parts.append(f"cost_usd={data['cost_usd']:.8f}")
    if r.status_code != 200:
        parts.append(f"detail={str(data.get('detail'))[:110]!r}")
    mark = "ok  " if r.status_code == expect else "FAIL"
    print(f"{mark} {label:52} {' '.join(parts)}")
    return r.status_code == expect


def chat(content, **kw):
    return {"messages": [{"role": "user", "content": content}], "max_tokens": kw.pop("max_tokens", 64), **kw}


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:18080")
    p.add_argument("--env-file", default=str(Path(__file__).resolve().parents[1] / "local" / ".env.eks"))
    args = p.parse_args(argv)
    env = read_env(Path(args.env_file))
    results = []
    with httpx.Client(base_url=args.url, timeout=900) as c:
        rag = token(c, env, "rag-platform")
        print("== Routing by classification (client rag-platform)")
        results.append(show("U: may use either backend", c.post("/v1/chat", json=chat(Q, tags=["classification:U"]), headers=rag), 200))
        results.append(show("TS: pinned to self-hosted", c.post("/v1/chat", json=chat(Q, tags=["classification:TS"]), headers=rag), 200))
        results.append(show("TS asking for backend=anthropic: refused", c.post(
            "/v1/chat", json=chat(Q, tags=["classification:TS"], backend="anthropic"), headers=rag), 403))
        results.append(show("U, too big for the self-hosted context: API", c.post(
            "/v1/chat", json=chat(LONG + Q, tags=["classification:U"]), headers=rag), 200))
        results.append(show("TS, too big: refused (can't leave the cluster)", c.post(
            "/v1/chat", json=chat(LONG + Q, tags=["classification:TS"]), headers=rag), 413))

        print("\n== Quota (client quota-demo: 2,000 tokens/minute)")
        qd = token(c, env, "quota-demo")
        # 10 at once, each reserving ~284 (prompt estimate + max_tokens 256):
        # reservations are what concurrency runs into.
        with cf.ThreadPoolExecutor(10) as pool:
            burst = list(pool.map(lambda _: c.post("/v1/chat", json=chat(Q, max_tokens=256), headers=qd), range(10)))
        codes = sorted(r.status_code for r in burst)
        print(f"     burst of 10 concurrent: {', '.join(map(str, codes))}")
        limited = [r for r in burst if r.status_code == 429]
        results.append(bool(limited))
        if limited:
            show("one of the 429s", limited[0], 429)
            ra = int(limited[0].headers["retry-after"])
            print(f"     Retry-After {ra} s: the minute window resets then")
        else:
            print("FAIL no 429 in the burst")
        results.append(show("too big for the quota at all: 422, not 429", c.post(
            "/v1/chat", json=chat(LONG[:6000], max_tokens=2048), headers=qd), 422))

    print(f"\n{'PASS' if all(results) else 'FAIL'}: {sum(results)}/{len(results)} checks as expected")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
