"""Read API against the tables of a deployed load-test stack (read-only).

The app runs locally (Flask test client, in-memory sessions); the read model
reads the stack's real DynamoDB tables with the caller's credentials. Only
Query/GetItem/BatchGetItem are allowed: any write or Scan fails the run.
Latencies include the network round trip from this machine to DynamoDB, not
CloudFront or the ALB.

    AWS_PROFILE=<profile> python -m tests.load.real_read_api --stack qg-load \\
        --regions us-east-1,eu-west-1,eu-central-1,us-west-2 --operators 10 --rounds 3

The stack name must contain "load" (this never runs against another stack).
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import boto3

from tests.load.local_load import pct

READ_OPS = {"Query", "GetItem", "BatchGetItem", "DescribeTable"}


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--stack", required=True)
    p.add_argument("--regions", required=True)
    p.add_argument("--operators", type=int, default=10)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--out", default="")
    args = p.parse_args(argv)
    if "load" not in args.stack:
        raise SystemExit("refusing: the stack name must contain 'load'")
    from botocore.client import BaseClient

    from app.config import Config
    from app.read_model import ReadModel
    from tests import fixtures_scale as fx

    regions = tuple(r.strip() for r in args.regions.split(",") if r.strip())
    Config.TABLE_PREFIX = args.stack + "-"
    Config.REGION_ALLOWLIST = set(regions)
    model = ReadModel(boto3.resource("dynamodb", region_name="us-east-1"), args.stack + "-",
                      secret="load-test-cursor-secret", region_allowlist=regions)  # nosec B106 - test fixture, not a credential
    app = fx.make_app(model)
    ops: Counter = Counter()
    lock = threading.Lock()
    original = BaseClient._make_api_call

    def guard(client, op, params):
        if client.meta.service_model.service_name == "dynamodb" and op not in READ_OPS:
            raise RuntimeError(f"refused non-read DynamoDB call {op}")
        with lock:
            ops[op] += 1
        return original(client, op, params)

    base = "/api/v1/quotawarden-internal"
    first = fx.signed_in_client(app)
    with patch.object(BaseClient, "_make_api_call", guard):
        accs = first.get(base + "/accounts?limit=1").get_json()
        a0 = (accs.get("items") or [{}])[0].get("account_id", "")
        paths = ["/me", "/summary", "/events?limit=4", "/accounts?limit=50", "/accounts?q=Load+0012&limit=200",
                 "/quotas?limit=100", f"/quotas?region={regions[-1]}&limit=100", f"/quotas?account_id={a0}&limit=100",
                 "/quotas?level=critical&limit=100", "/records?limit=100", "/coverage?limit=50", "/events?limit=100",
                 f"/quotas?account_id={a0}&level=critical,warning&limit=10"]
        lat: dict[str, list[float]] = {}
        codes: Counter = Counter()

        def operator(n):
            client = fx.signed_in_client(app, email=f"op{n}@example.com")
            for _ in range(args.rounds):
                for path in paths + ["EXPORT"]:
                    t = time.perf_counter()
                    if path == "EXPORT":
                        resp = client.get(base + "/export?type=quotas", buffered=False)
                        lines = 0
                        try:
                            for chunk in resp.response:
                                lines += (chunk if isinstance(chunk, str) else chunk.decode()).count("\n")
                                if lines > 2000:
                                    break
                        finally:
                            resp.close()
                    else:
                        resp = client.get(base + path)
                    ms = (time.perf_counter() - t) * 1000
                    key = path.split("&")[0].split("=")[0]
                    with lock:
                        lat.setdefault(key, []).append(ms)
                        codes[resp.status_code] += 1

        model.invalidate()
        t0 = time.perf_counter()
        with ThreadPoolExecutor(args.operators) as pool:
            list(pool.map(operator, range(args.operators)))
        wall = time.perf_counter() - t0
        summary = first.get(base + "/summary").get_json()
    every = [x for v in lat.values() for x in v]
    out = {
        "stack": args.stack, "operators": args.operators, "rounds": args.rounds, "calls": len(every),
        "wall_seconds": round(wall, 1), "p95_ms": round(pct(every, 95)), "max_ms": round(max(every)),
        "statuses": dict(codes), "dynamodb_ops": dict(ops), "accounts_total": accs.get("total"),
        "portfolio": (summary or {}).get("portfolio"),
        "per_endpoint": {k: {"n": len(v), "p95_ms": round(pct(v, 95)), "max_ms": round(max(v))}
                         for k, v in sorted(lat.items())},
    }
    text = json.dumps(out, indent=2, default=str)
    if args.out:
        open(args.out, "w").write(text)
    print(text)
    return 0 if set(codes) == {200} else 1


if __name__ == "__main__":
    sys.exit(main())
