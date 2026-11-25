"""Dashboard load over HTTPS against a deployed load-test stack.

Signs in once through the Cognito hosted UI with a test user, then N
operators (threads sharing the session cookie) load every dashboard page
the way the browser does: the page HTML and static files, then the API calls
of that page (the same calls quotawarden.js makes). GET requests only.

    python -m tests.load.http_dashboard --url https://<distribution>.cloudfront.net \\
        --user-file ~/qg-load/loadtest-user.json --operators 10 --rounds 3

The user file (mode 0600) is JSON {"username": ..., "password": ...}. The
URL host must be a CloudFront distribution of a stack whose name contains
"load" (checked through the Cognito redirect: the domain prefix must contain
"load").
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import stat
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import requests

from tests.load.local_load import pct

API = "/api/v1/quotawarden-internal"
STATIC = ["/static/quotawarden.css", "/static/qw_components.js", "/static/quotawarden.js",
          "/static/favicon.svg"]


def sign_in(base: str, username: str, password: str) -> requests.Session:
    s = requests.Session()
    r = s.get(base + "/", timeout=30)
    if "amazoncognito.com" not in urlsplit(r.url).netloc:
        raise SystemExit(f"expected a Cognito sign-in page, got {r.url}")
    if "load" not in urlsplit(r.url).netloc.split(".")[0]:
        raise SystemExit("refusing: the Cognito domain prefix does not contain 'load'")
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', r.text)
    if not m:
        raise SystemExit("no _csrf field on the Cognito sign-in page")
    r = s.post(r.url, data={"_csrf": html.unescape(m.group(1)), "username": username,
                            "password": password, "signInSubmitButton": "Sign in"}, timeout=30)
    if urlsplit(r.url).netloc != urlsplit(base).netloc or r.status_code != 200:
        raise SystemExit(f"sign-in failed: {r.status_code} {urlsplit(r.url).netloc}")
    me = s.get(base + API + "/me", timeout=30)
    if me.status_code != 200:
        raise SystemExit(f"/me after sign-in: {me.status_code}")
    return s


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", required=True)
    p.add_argument("--user-file", required=True)
    p.add_argument("--operators", type=int, default=10)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--out", default="")
    args = p.parse_args(argv)
    base = args.url.rstrip("/")
    mode = os.stat(args.user_file).st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit(f"{args.user_file} must be mode 0600")
    with open(args.user_file, encoding="utf-8") as f:
        user = json.load(f)
    session = sign_in(base, user["username"], user["password"])
    cookies = session.cookies.get_dict()
    first = session.get(base + API + "/accounts?limit=1", timeout=30).json()
    a0 = (first.get("items") or [{}])[0].get("account_id", "")
    region = "us-west-2"
    pages = {
        "overview": ["/me", "/summary", "/events?limit=4"],
        "overview (account filter)": ["/me", "/summary", f"/events?limit=4&account_id={a0}",
                                      f"/quotas?account_id={a0}&level=critical%2Cwarning&limit=10"],
        "accounts": ["/me", "/summary", "/accounts?limit=50"],
        "account search": ["/accounts?q=Load+0012&limit=200"],
        "quotas": ["/me", "/summary", "/quotas?limit=100"],
        "quotas region": [f"/quotas?region={region}&limit=100"],
        "quotas account": [f"/quotas?account_id={a0}&limit=100"],
        "quotas level": ["/quotas?level=critical&limit=100"],
        "records": ["/me", "/summary", "/records?limit=100"],
        "coverage": ["/me", "/summary", "/coverage?limit=50"],
        "events": ["/me", "/summary", "/events?limit=100"],
    }
    full_load = {"overview", "accounts", "quotas", "records", "coverage", "events"}
    lat: dict[str, list[float]] = {}
    ttfb_export: list[float] = []
    codes: Counter = Counter()
    per_page: dict[str, int] = {}
    lock = threading.Lock()

    def get(s, path, key):
        t = time.perf_counter()
        r = s.get(base + path, timeout=60)
        ms = (time.perf_counter() - t) * 1000
        with lock:
            lat.setdefault(key, []).append(ms)
            codes[r.status_code] += 1
        return r

    def operator(n):
        s = requests.Session()
        s.cookies.update(cookies)
        for _ in range(args.rounds):
            for name, calls in pages.items():
                count = 0
                if name in full_load:
                    get(s, "/", "page /")
                    count += 1
                    for path in STATIC:
                        get(s, path, "static")
                        count += 1
                for path in calls:
                    get(s, API + path, path.split("?")[0] + ("?" + path.split("?")[1].split("=")[0]
                                                             if "?" in path else ""))
                    count += 1
                with lock:
                    per_page[name] = max(per_page.get(name, 0), count)
            t = time.perf_counter()
            with s.get(base + API + "/export?type=quotas", stream=True, timeout=60) as r:
                next(r.iter_content(1024), b"")
                with lock:
                    ttfb_export.append((time.perf_counter() - t) * 1000)
                    codes[r.status_code] += 1

    t0 = time.perf_counter()
    with ThreadPoolExecutor(args.operators) as pool:
        list(pool.map(operator, range(args.operators)))
    wall = time.perf_counter() - t0
    api = [x for k, v in lat.items() if k.startswith("/") for x in v]
    out = {
        "url_host": urlsplit(base).netloc, "operators": args.operators, "rounds": args.rounds,
        "wall_seconds": round(wall, 1), "api_calls": len(api), "api_p95_ms": round(pct(api, 95)),
        "api_max_ms": round(max(api)), "statuses": dict(codes),
        "requests_per_page_load": per_page, "export_first_byte_p95_ms": round(pct(ttfb_export, 95)),
        "requests_total": sum(codes.values()),
        "per_endpoint": {k: {"n": len(v), "p95_ms": round(pct(v, 95)), "max_ms": round(max(v))}
                         for k, v in sorted(lat.items())},
    }
    text = json.dumps(out, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)
    return 0 if set(codes) == {200} else 1


if __name__ == "__main__":
    sys.exit(main())
