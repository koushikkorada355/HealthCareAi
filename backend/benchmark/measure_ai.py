"""Measure complete LangGraph execution latency (e2e wall-clock).
Calls POST /api/v1/ai/chat with fixed prompts, records end-to-end ms + trace.
Usage: python3 measure_ai.py --base http://localhost:8002 --repeats 3 --out ai_after.json
"""
import argparse, json, time, urllib.request

PROMPTS = [
    ("greeting", "Hi, I need help finding a doctor."),
    ("discovery", "I need to see a doctor for shoulder pain sometime this week."),
    ("availability", "What slots are available for doctor 1 this week?"),
]

def login(base):
    req = urllib.request.Request(base + "/api/v1/auth/login",
        data=json.dumps({"email": "aarav@example.org", "password": "password123"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)["access_token"]

def chat(base, token, message, conv_id=None, timeout=125):
    body = {"message": message, "channel": "web"}
    if conv_id:
        body["conversation_id"] = conv_id
    req = urllib.request.Request(base + "/api/v1/ai/chat",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.load(r)
        ms = (time.perf_counter() - t0) * 1000.0
        return True, ms, out
    except Exception as e:
        ms = (time.perf_counter() - t0) * 1000.0
        try:
            body_text = e.read().decode()[:500] if hasattr(e, "read") else str(e)[:500]
        except Exception:
            body_text = str(e)[:500]
        code = getattr(e, "code", "?")
        return False, ms, {"http_code": code, "error": body_text}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8002")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--out", default="ai_after.json")
    a = ap.parse_args()
    token = login(a.base)
    results = {}
    for name, prompt in PROMPTS:
        samples, traces, ok_count, last = [], [], 0, None
        for i in range(a.repeats):
            ok, ms, out = chat(a.base, token, prompt)
            samples.append(round(ms, 1))
            if ok:
                ok_count += 1
                last = {"reply_len": len(out.get("reply", "")),
                        "trace": out.get("trace", []),
                        "powered_by": out.get("powered_by", ""),
                        "conversation_id": out.get("conversation_id")}
                traces.append(out.get("trace", []))
            else:
                last = out
            print(f"{name} run{i+1}: ok={ok} {round(ms,1)}ms {str(last)[:300]}", flush=True)
            time.sleep(1)
        samples.sort()
        def pct(p):
            return samples[min(len(samples)-1, int(p/100*len(samples)))] if samples else 0
        results[name] = {"n": len(samples), "ok": ok_count,
            "avg_ms": round(sum(samples)/len(samples), 1) if samples else 0,
            "p50_ms": pct(50), "min_ms": min(samples) if samples else 0,
            "max_ms": max(samples) if samples else 0,
            "last_trace": (traces[-1] if traces else []),
            "last": last}
    with open(a.out, "w") as f:
        json.dump(results, f, indent=2)
    print(f"saved -> {a.out}")

if __name__ == "__main__":
    main()
