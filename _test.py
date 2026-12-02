import json, urllib.request, urllib.error

BASE = "http://127.0.0.1:3900"

def post(path, body, timeout=60):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.getcode(), r.read().decode()[:500]
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:500]
    except Exception as e:
        return -1, repr(e)

# 1. Agent2API model via OpenAI chat
print("1 agent2api chat:", post("/v1/chat/completions",
      {"model": "gemini-3-flash-preview", "messages": [{"role": "user", "content": "say hi in 3 words"}], "max_tokens": 20}))

# 2. Magpie model via OpenAI chat
print("2 magpie chat:", post("/v1/chat/completions",
      {"model": "auto/glm-5.3-flash", "messages": [{"role": "user", "content": "say hi in 3 words"}], "max_tokens": 20}))

# 3. Anthropic protocol -> agent2api
print("3 anthropic:", post("/v1/messages",
      {"model": "gemini-3-flash-preview", "messages": [{"role": "user", "content": "say hi in 3 words"}], "max_tokens": 20}))

# 4. alias
print("4 alias fast:", post("/v1/chat/completions",
      {"model": "fast", "messages": [{"role": "user", "content": "say hi in 3 words"}], "max_tokens": 20}))

# 5. group
print("5 group coding:", post("/v1/chat/completions",
      {"model": "coding", "messages": [{"role": "user", "content": "say hi in 3 words"}], "max_tokens": 20}))

# 6. upstream/model explicit
print("6 explicit magpie:", post("/v1/chat/completions",
      {"model": "magpie/auto/glm-5.3-flash", "messages": [{"role": "user", "content": "say hi in 3 words"}], "max_tokens": 20}))
