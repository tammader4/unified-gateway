import json, urllib.request

BASE = "http://127.0.0.1:3900"
req = urllib.request.Request(BASE + "/v1/chat/completions",
    data=json.dumps({"model": "auto/glm-5.3-flash", "messages": [{"role": "user", "content": "count 1 to 5"}], "max_tokens": 40, "stream": True}).encode(),
    method="POST")
req.add_header("Content-Type", "application/json")
with urllib.request.urlopen(req, timeout=60) as r:
    print("status", r.getcode(), "ctype", r.headers.get("Content-Type"))
    n = 0
    for line in r:
        line = line.decode().strip()
        if line.startswith("data:"):
            n += 1
            if n <= 3 or n % 10 == 0:
                print(" ", line[:120])
    print("total sse lines:", n)
