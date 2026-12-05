"""Direct timing harness (no Locust dependency) — measures avg/P95 per endpoint.
Same conditions before/after: sequential, N requests per endpoint, fresh login.
Usage: python3 measure_direct.py --base http://localhost:8002 --n 30 --out before.json
"""
import argparse, json, statistics, time, urllib.request

def login(base):
    req = urllib.request.Request(base + "/api/v1/auth/login",
        data=json.dumps({"email": "aarav@example.org", "password": "password123"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)["access_token"]

def timed_get(base, path, token):
    req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
    return (time.perf_counter() - t0) * 1000.0

def pct(data, p):
    if not data:
        return 0.0
    s = sorted(data)
    k = min(len(s) - 1, int(p / 100.0 * len(s)))
    return s[k]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8002")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--out", default="before.json")
    a = ap.parse_args()
    token = login(a.base)
    endpoints = {
        "GET /hospitals": "/api/v1/hospitals",
        "GET /doctors": "/api/v1/doctors",
        "GET /availability": "/api/v1/availability?doctor_id=1&days_ahead=7",
    }
    result = {}
    for name, path in endpoints.items():
        # warmup (exclude from stats)
        for _ in range(3):
            try:
                timed_get(a.base, path, token)
            except Exception:
                pass
        samples = []
        for _ in range(a.n):
            try:
                samples.append(timed_get(a.base, path, token))
            except Exception as e:
                print(f"WARN {name}: {e}")
        samples.sort()
        result[name] = {
            "n": len(samples),
            "avg_ms": round(statistics.mean(samples), 2) if samples else 0,
            "p50_ms": round(pct(samples, 50), 2),
            "p95_ms": round(pct(samples, 95), 2),
            "min_ms": round(min(samples), 2) if samples else 0,
            "max_ms": round(max(samples), 2) if samples else 0,
        }
        print(name, result[name])
    with open(a.out, "w") as f:
        json.dump(result, f, indent=2)
    print(f"saved -> {a.out}")

if __name__ == "__main__":
    main()
