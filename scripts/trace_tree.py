#!/usr/bin/env python3
"""Print a trace fetched from Tempo (GET /api/traces/<id>) as a span tree.

    python scripts/trace_tree.py trace.json

    POST /ask  [enterprise-rag-platform]  212 ms
      retrieval  [enterprise-rag-platform]  3 ms  rag.chunks=1 rag.classification=U
      ...

Accepts Tempo's OTLP JSON in either shape (`batches` or `resourceSpans`),
with ids in hex or base64. Stdlib only.
"""

from __future__ import annotations

import base64
import binascii
import json
import sys

SHOW = ("gateway.", "rag.", "gen_ai.usage.output_tokens", "http.response.status_code")


def hexid(v: str) -> str:
    if not v:
        return ""
    try:
        int(v, 16)
        if len(v) in (16, 32):
            return v.lower()
    except ValueError:
        pass
    try:
        return base64.b64decode(v).hex()
    except (binascii.Error, ValueError):
        return v


def value(v: dict):
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in v:
            return v[k]
    return v


def spans(doc: dict):
    for rs in doc.get("batches") or doc.get("resourceSpans") or doc.get("trace", {}).get("resourceSpans", []):
        attrs = {a["key"]: value(a["value"]) for a in rs.get("resource", {}).get("attributes", [])}
        svc = attrs.get("service.name", "?")
        for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
            for s in ss.get("spans", []):
                yield svc, s


def main(path: str) -> int:
    doc = json.load(open(path))
    rows = {}
    for svc, s in spans(doc):
        sid = hexid(s.get("spanId", ""))
        dur = (int(s.get("endTimeUnixNano", 0)) - int(s.get("startTimeUnixNano", 0))) / 1e6
        attrs = {a["key"]: value(a["value"]) for a in s.get("attributes", [])}
        shown = " ".join(f"{k}={v}" for k, v in sorted(attrs.items()) if k.startswith(SHOW))
        status = s.get("status", {}).get("code")
        err = " ERROR" if status in (2, "STATUS_CODE_ERROR") else ""
        rows[sid] = (hexid(s.get("parentSpanId", "")), int(s.get("startTimeUnixNano", 0)),
                     f"{s.get('name')}  [{svc}]  {dur:.0f} ms{err}  {shown}".rstrip())
    if not rows:
        print("no spans in", path)
        return 1
    kids: dict[str, list[str]] = {}
    for sid, (parent, start, _) in rows.items():
        kids.setdefault(parent if parent in rows else "", []).append(sid)

    def show(parent: str, depth: int) -> None:
        for sid in sorted(kids.get(parent, []), key=lambda i: rows[i][1]):
            print("  " * depth + rows[sid][2])
            show(sid, depth + 1)

    show("", 0)
    print(f"\n{len(rows)} spans, {len({svc for svc, _ in spans(doc)})} services")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
