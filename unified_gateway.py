#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
unified_gateway.py — Agent2API + Magpie 统一本地网关

把两个上游网关合成一个入口：
  - Agent2API（国内 AI 客户端登录态额度，端口 3065）
  - Magpie（订阅 / API Key 池，端口 3425）

能力（综合两者优点）：
  1. 统一模型目录：合并两边 /v1/models，一个入口看到所有模型
  2. 统一协议入口：/v1/chat/completions、/v1/responses、/v1/messages、
     /v1/messages/count_tokens，并做协议互转（OpenAI Chat <-> Anthropic Messages）
  3. 路由 + 故障转移：按模型选上游，429/5xx 自动冷却并切下一个上游
  4. 模型别名 / 路由组 / 显式优先级，支持 upstream/model 精确指定
  5. 用量记账：每次调用写 JSONL，含上游、模型、token、耗时、是否降级

仅用 Python 标准库，无需 pip 安装。

用法：
    python unified_gateway.py                 # 读同目录 config.json
    python unified_gateway.py -c my.json      # 指定配置
    python unified_gateway.py --check         # 只探测上游，不启动服务
"""

import argparse
import json
import os
import sys
import time
import threading
import urllib.request
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))

# ── 协议常量 ────────────────────────────────────────────────────────────────
PROTO_CHAT = "openai_chat"          # /v1/chat/completions
PROTO_RESPONSES = "openai_responses"  # /v1/responses
PROTO_ANTHROPIC = "anthropic_messages"  # /v1/messages

# 上游路径映射：协议 -> 上游 URL 后缀
UPSTREAM_PATH = {
    PROTO_CHAT: "/chat/completions",
    PROTO_RESPONSES: "/responses",
    PROTO_ANTHROPIC: "/messages",
}

# 会触发故障转移的 HTTP 状态码
FAILOVER_CODES = {429, 500, 502, 503, 504}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ── 配置 ────────────────────────────────────────────────────────────────────
def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ── 上游 ────────────────────────────────────────────────────────────────────
class Upstream:
    def __init__(self, cfg):
        self.name = cfg["name"]
        self.base_url = cfg["base_url"].rstrip("/")
        self.api_key = cfg.get("api_key", "")
        self.protocols = set(cfg.get("protocols", [PROTO_CHAT]))
        self.priority = cfg.get("priority", 99)
        self.enabled = cfg.get("enabled", True)
        self.timeout = cfg.get("timeout", 120)
        self.models = {}            # model_id -> 原始 model 对象
        self.cooldowns = {}         # model_id -> 冷却到期时间戳
        self.lock = threading.Lock()
        self.last_error = None
        self.last_check = 0

    def in_cooldown(self, model):
        with self.lock:
            exp = self.cooldowns.get(model)
            if exp and exp > time.time():
                return True
            if exp:
                del self.cooldowns[model]
            return False

    def set_cooldown(self, model, seconds):
        with self.lock:
            self.cooldowns[model] = time.time() + seconds

    def supports(self, proto):
        return proto in self.protocols

    def model_url(self, proto):
        return self.base_url + UPSTREAM_PATH[proto]

    def headers(self, extra=None):
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            h.update(extra)
        return h

    def fetch_models(self):
        """拉取 /v1/models，失败返回 False。"""
        url = self.base_url + "/models"
        req = urllib.request.Request(url, headers=self.headers())
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            models = {}
            for m in data.get("data", []):
                mid = m.get("id") or m.get("name")
                if mid:
                    models[mid] = m
            with self.lock:
                self.models = models
                self.last_error = None
                self.last_check = time.time()
            log(f"上游 {self.name}: 拉到 {len(models)} 个模型")
            return True
        except Exception as e:
            with self.lock:
                self.last_error = str(e)
            log(f"上游 {self.name}: 模型拉取失败 {e}")
            return False

    def has_model(self, model):
        with self.lock:
            return model in self.models


# ── 协议转换（OpenAI Chat <-> Anthropic Messages）──────────────────────────
def _split_system(messages):
    system = []
    rest = []
    for m in messages:
        if m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str):
                system.append(c)
            elif isinstance(c, list):
                system.append(" ".join(
                    p.get("text", "") for p in c if isinstance(p, dict)))
        else:
            rest.append(m)
    return "\n\n".join(system), rest


def _content_to_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(p.get("text", ""))
                elif p.get("type") == "image_url":
                    parts.append("[image]")
        return "".join(parts)
    return str(content)


def chat_to_anthropic(body):
    """OpenAI Chat -> Anthropic Messages 请求体。"""
    messages = body.get("messages", [])
    system, rest = _split_system(messages)
    out = {
        "model": body.get("model"),
        "messages": [],
        "max_tokens": body.get("max_tokens", 4096),
    }
    if system:
        out["system"] = system
    if body.get("temperature") is not None:
        out["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        out["top_p"] = body["top_p"]
    for m in rest:
        role = m.get("role")
        if role == "assistant":
            role = "assistant"
        else:
            role = "user"
        out["messages"].append({"role": role, "content": _content_to_text(m.get("content"))})
    if body.get("tools"):
        out["tools"] = [
            {
                "name": t.get("function", {}).get("name", t.get("name", "")),
                "description": t.get("function", {}).get("description", ""),
                "input_schema": t.get("function", {}).get("parameters", {"type": "object", "properties": {}}),
            }
            for t in body["tools"]
        ]
    if body.get("tool_choice"):
        tc = body["tool_choice"]
        if isinstance(tc, dict):
            out["tool_choice"] = {"type": tc.get("type", "auto")}
            if tc.get("type") == "function" and tc.get("function"):
                out["tool_choice"] = {"type": "tool", "name": tc["function"].get("name", "")}
        else:
            out["tool_choice"] = {"type": tc}
    if body.get("stream"):
        out["stream"] = True
    return out


def anthropic_to_chat(body):
    """Anthropic Messages -> OpenAI Chat 请求体。"""
    messages = []
    if body.get("system"):
        sys_text = body["system"]
        if isinstance(sys_text, list):
            sys_text = " ".join(p.get("text", "") for p in sys_text if isinstance(p, dict))
        messages.append({"role": "system", "content": sys_text})
    for m in body.get("messages", []):
        role = m.get("role")
        if role == "assistant":
            role = "assistant"
        else:
            role = "user"
        messages.append({"role": role, "content": _content_to_text(m.get("content"))})
    out = {
        "model": body.get("model"),
        "messages": messages,
    }
    if body.get("max_tokens"):
        out["max_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        out["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        out["top_p"] = body["top_p"]
    if body.get("tools"):
        out["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
                },
            }
            for t in body["tools"]
        ]
    if body.get("stream"):
        out["stream"] = True
    return out


def anthropic_response_to_chat(resp):
    """Anthropic Messages 响应 -> OpenAI Chat 响应（非流式）。"""
    content = resp.get("content", [])
    text = "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    tool_calls = []
    for p in content:
        if isinstance(p, dict) and p.get("type") == "tool_use":
            tool_calls.append({
                "id": p.get("id", ""),
                "type": "function",
                "function": {"name": p.get("name", ""), "arguments": json.dumps(p.get("input", {}))},
            })
    usage = resp.get("usage", {})
    return {
        "id": resp.get("id", ""),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": resp.get("model", ""),
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": text or None,
                **({"tool_calls": tool_calls} if tool_calls else {}),
            },
            "finish_reason": _anthropic_stop_to_openai(resp.get("stop_reason")),
        }],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
        },
    }


def _anthropic_stop_to_openai(reason):
    return {"end_turn": "stop", "max_tokens": "length", "tool_use": "tool_calls"}.get(reason, "stop")


def chat_response_to_anthropic(resp):
    """OpenAI Chat 响应 -> Anthropic Messages 响应（非流式）。"""
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message", {})
    content = []
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    for tc in msg.get("tool_calls", []) or []:
        content.append({
            "type": "tool_use",
            "id": tc.get("id", ""),
            "name": tc.get("function", {}).get("name", ""),
            "input": json.loads(tc.get("function", {}).get("arguments", "{}") or "{}"),
        })
    usage = resp.get("usage", {})
    return {
        "id": resp.get("id", ""),
        "type": "message",
        "role": "assistant",
        "model": resp.get("model", ""),
        "content": content,
        "stop_reason": _openai_stop_to_anthropic(choice.get("finish_reason")),
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


def _openai_stop_to_anthropic(reason):
    return {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use"}.get(reason, "end_turn")


# ── 网关 ────────────────────────────────────────────────────────────────────
class Gateway:
    def __init__(self, cfg, config_path=None):
        self.cfg = cfg
        self.config_path = config_path or os.path.join(HERE, "config.json")
        self.started_at = time.time()
        self.listen = cfg.get("listen", {"host": "127.0.0.1", "port": 3900})
        self.upstreams = {}
        for uc in cfg.get("upstreams", []):
            u = Upstream(uc)
            self.upstreams[u.name] = u
        rt = cfg.get("routing", {})
        self.default_order = rt.get("default_order") or list(self.upstreams.keys())
        self.model_order = rt.get("model_order", {})
        self.aliases = rt.get("aliases", {})
        self.groups = rt.get("groups", {})
        self.chain = [dict(e) for e in rt.get("chain", [])]
        self.chain_group_name = rt.get("chain_group", "chain")
        cd = cfg.get("cooldown", {})
        self.cd_429 = cd.get("429_seconds", 60)
        self.cd_5xx = cd.get("5xx_seconds", 30)
        self.usage_file = cfg.get("logging", {}).get("usage_file", "usage.jsonl")
        self.catalog_lock = threading.Lock()
        self.last_catalog = 0

    # ── 模型目录 ──
    def refresh_catalog(self):
        for u in self.upstreams.values():
            if u.enabled:
                u.fetch_models()

    def merged_models(self):
        """合并所有上游模型，返回 OpenAI 风格列表。"""
        out = []
        seen = {}
        for name in self.default_order:
            u = self.upstreams.get(name)
            if not u:
                continue
            with u.lock:
                models = dict(u.models)
            for mid, m in models.items():
                key = mid
                if key in seen:
                    # 同名模型：保留首个，标注多上游
                    seen[key]["_also"] = seen[key].get("_also", []) + [name]
                    continue
                entry = dict(m)
                entry["owned_by"] = name
                entry["_upstream"] = name
                seen[key] = entry
                out.append(entry)
        return out

    # ── 路由解析 ──
    def resolve(self, requested):
        """
        返回有序候选列表 [(upstream, actual_model), ...]。
        requested 可为 'model'、'upstream/model'、组名。
        """
        if not requested:
            return []
        # 链路组名：按链路顺序返回全部候选
        if requested == self.chain_group_name:
            return self._chain_candidates()
        # 组名
        if requested in self.groups:
            cands = []
            for spec in self.groups[requested]:
                uname, mid = self._split_spec(spec)
                u = self.upstreams.get(uname) or self._pick_for_model(mid)
                if u:
                    cands.append((u, mid))
            return cands
        # upstream/model
        if "/" in requested and not requested.startswith("auto/"):
            # Magpie 的 auto/ 前缀是模型名的一部分，不当作 upstream 分隔
            head, mid = requested.split("/", 1)
            if head in self.upstreams:
                u = self.upstreams[head]
                return [(u, mid)]
        # 别名
        actual = self.aliases.get(requested, requested)
        # 链路顺序：匹配该模型的链路条目，按链路先后作为优先级
        chain_matches = []
        for entry in self.chain:
            if entry.get("model") == actual:
                u = self.upstreams.get(entry.get("upstream"))
                if u:
                    chain_matches.append((u, actual))
        if chain_matches:
            return chain_matches
        # 显式模型优先级
        order = self.model_order.get(actual) or self.model_order.get(requested)
        if order:
            cands = []
            for uname in order:
                u = self.upstreams.get(uname)
                if u and (not u.has_model(actual) or not u.models):
                    # 目录里没有但配置显式指定，仍尝试
                    cands.append((u, actual))
                elif u and u.has_model(actual):
                    cands.append((u, actual))
            if cands:
                return cands
        # 默认顺序：筛出有该模型的上游；都没有则全部尝试
        cands = []
        any_match = False
        for uname in self.default_order:
            u = self.upstreams.get(uname)
            if not u or not u.enabled:
                continue
            if u.has_model(actual):
                any_match = True
                cands.append((u, actual))
        if not any_match:
            for uname in self.default_order:
                u = self.upstreams.get(uname)
                if u and u.enabled:
                    cands.append((u, actual))
        return cands

    def _split_spec(self, spec):
        # 组规格支持 "upstream:model" 与 "upstream/model" 两种分隔
        for sep in (":", "/"):
            if sep in spec:
                head, mid = spec.split(sep, 1)
                if head in self.upstreams:
                    return head, mid
        return None, spec

    def _pick_for_model(self, mid):
        for uname in self.default_order:
            u = self.upstreams.get(uname)
            if u and u.enabled and (u.has_model(mid) or not u.models):
                return u
        return None

    # ── 转发 ──
    def pick_protocol(self, inbound, upstream):
        if upstream.supports(inbound):
            return inbound, None
        if inbound == PROTO_ANTHROPIC and upstream.supports(PROTO_CHAT):
            return PROTO_CHAT, "anthropic_to_chat"
        if inbound == PROTO_CHAT and upstream.supports(PROTO_ANTHROPIC):
            return PROTO_ANTHROPIC, "chat_to_anthropic"
        if inbound == PROTO_RESPONSES and upstream.supports(PROTO_CHAT):
            return PROTO_CHAT, "responses_to_chat"
        return None, None

    def forward(self, inbound, body, stream_out):
        """
        转发请求，带故障转移。返回 (status, headers, body_bytes, meta)。
        meta: {upstream, model, degraded, attempts}
        """
        requested = body.get("model", "")
        candidates = self.resolve(requested)
        if not candidates:
            return 404, {"Content-Type": "application/json"}, \
                json.dumps({"error": {"message": f"无可用上游处理模型 {requested}", "type": "route_error"}}).encode(), \
                {"upstream": None, "model": requested, "degraded": False, "attempts": 0}

        attempts = []
        last = None
        for u, mid in candidates:
            if u.in_cooldown(mid):
                attempts.append({"upstream": u.name, "model": mid, "skip": "cooldown"})
                continue
            proto, conv = self.pick_protocol(inbound, u)
            if not proto:
                attempts.append({"upstream": u.name, "model": mid, "skip": "no_protocol"})
                continue
            send_body = dict(body)
            send_body["model"] = mid
            if conv == "anthropic_to_chat":
                send_body = anthropic_to_chat(send_body)
            elif conv == "chat_to_anthropic":
                send_body = chat_to_anthropic(send_body)
            elif conv == "responses_to_chat":
                send_body = self._responses_to_chat(send_body)

            url = u.model_url(proto)
            data = json.dumps(send_body).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers=u.headers(), method="POST")
            try:
                resp = urllib.request.urlopen(req, timeout=u.timeout)
                status = resp.getcode()
                resp_headers = dict(resp.headers)
                if stream_out and conv is None:
                    # 同协议流式：直接返回响应对象供上层逐块读取
                    return status, resp_headers, resp, {
                        "upstream": u.name, "model": mid, "degraded": len(attempts) > 0,
                        "attempts": attempts + [{"upstream": u.name, "model": mid, "ok": True}],
                        "_stream": True,
                    }
                raw = resp.read()
                if conv == "anthropic_to_chat":
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                        raw = json.dumps(anthropic_response_to_chat(parsed)).encode("utf-8")
                    except Exception:
                        pass
                elif conv == "chat_to_anthropic":
                    try:
                        parsed = json.loads(raw.decode("utf-8"))
                        raw = json.dumps(chat_response_to_anthropic(parsed)).encode("utf-8")
                    except Exception:
                        pass
                self._record(u.name, mid, raw, status, len(attempts) > 0)
                return status, resp_headers, raw, {
                    "upstream": u.name, "model": mid, "degraded": len(attempts) > 0,
                    "attempts": attempts + [{"upstream": u.name, "model": mid, "ok": True}],
                }
            except urllib.error.HTTPError as e:
                code = e.code
                raw = e.read()
                attempts.append({"upstream": u.name, "model": mid, "status": code})
                last = (code, raw, u.name, mid)
                if code in FAILOVER_CODES:
                    u.set_cooldown(mid, self.cd_429 if code == 429 else self.cd_5xx)
                    log(f"上游 {u.name} 模型 {mid} 返回 {code}，冷却 {self.cd_429 if code == 429 else self.cd_5xx}s，尝试下一个")
                    continue
                # 非故障转移错误：直接返回
                self._record(u.name, mid, raw, code, len(attempts) > 0)
                return code, dict(e.headers), raw, {
                    "upstream": u.name, "model": mid, "degraded": len(attempts) > 0,
                    "attempts": attempts,
                }
            except Exception as e:
                attempts.append({"upstream": u.name, "model": mid, "error": str(e)})
                last = (502, json.dumps({"error": {"message": str(e), "type": "upstream_error"}}).encode(), u.name, mid)
                log(f"上游 {u.name} 模型 {mid} 请求异常: {e}")
                continue

        # 全部失败
        if last:
            code, raw, uname, mid = last
            return code, {"Content-Type": "application/json"}, raw, {
                "upstream": uname, "model": mid, "degraded": True, "attempts": attempts,
            }
        return 502, {"Content-Type": "application/json"}, \
            json.dumps({"error": {"message": "所有上游均不可用", "type": "no_upstream"}}).encode(), \
            {"upstream": None, "model": requested, "degraded": True, "attempts": attempts}

    def _responses_to_chat(self, body):
        """OpenAI Responses -> Chat 的简化转换。"""
        messages = []
        input_ = body.get("input")
        if isinstance(input_, str):
            messages.append({"role": "user", "content": input_})
        elif isinstance(input_, list):
            for item in input_:
                if isinstance(item, dict):
                    role = item.get("role", "user")
                    content = item.get("content", "")
                    if isinstance(content, list):
                        content = _content_to_text(content)
                    messages.append({"role": role, "content": content})
        out = {"model": body.get("model"), "messages": messages}
        if body.get("max_output_tokens"):
            out["max_tokens"] = body["max_output_tokens"]
        if body.get("stream"):
            out["stream"] = True
        return out

    # ── 用量记账 ──
    def _record(self, upstream, model, raw, status, degraded):
        try:
            parsed = json.loads(raw.decode("utf-8"))
            usage = parsed.get("usage", {}) if isinstance(parsed, dict) else {}
        except Exception:
            usage = {}
        rec = {
            "ts": time.time(),
            "upstream": upstream,
            "model": model,
            "status": status,
            "degraded": degraded,
            "prompt_tokens": usage.get("prompt_tokens", usage.get("input_tokens", 0)),
            "completion_tokens": usage.get("completion_tokens", usage.get("output_tokens", 0)),
        }
        try:
            with open(self.usage_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            log(f"用量记账失败: {e}")

    # ── 管理 API 支撑 ──
    def _today_start(self):
        lt = time.localtime()
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    def _read_usage(self):
        rows = []
        if not os.path.exists(self.usage_file):
            return rows
        try:
            with open(self.usage_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            rows.append(json.loads(line))
                        except Exception:
                            pass
        except Exception:
            pass
        return rows

    def overview(self):
        rows = self._read_usage()
        today = self._today_start()
        todays = [r for r in rows if r.get("ts", 0) >= today]
        ok = sum(1 for r in todays if 200 <= r.get("status", 0) < 300)
        tokens = sum((r.get("prompt_tokens", 0) or 0) + (r.get("completion_tokens", 0) or 0) for r in todays)
        return {
            "upstreams": [{
                "name": u.name, "base_url": u.base_url, "enabled": u.enabled,
                "models": len(u.models), "last_error": u.last_error, "priority": u.priority,
            } for u in self.upstreams.values()],
            "total_models": len(self.merged_models()),
            "requests_today": len(todays),
            "tokens_today": tokens,
            "success_rate": (ok / len(todays)) if todays else 1.0,
        }

    @staticmethod
    def mask_key(k):
        if not k:
            return ""
        return k[:6] + "..." + k[-4:] if len(k) > 12 else "***"

    def upstream_public(self, u):
        return {
            "name": u.name, "base_url": u.base_url,
            "api_key_masked": self.mask_key(u.api_key),
            "enabled": u.enabled, "priority": u.priority,
            "protocols": sorted(u.protocols), "timeout": u.timeout,
            "models": len(u.models), "last_error": u.last_error,
        }

    def recent_requests(self, limit=100):
        return self._read_usage()[-limit:]

    def masked_config(self):
        cfg = json.loads(json.dumps(self.cfg))
        for u in cfg.get("upstreams", []):
            u["api_key"] = self.mask_key(u.get("api_key", ""))
        return cfg

    def _rebuild_upstreams(self):
        old = getattr(self, "upstreams", {}) or {}
        new = {}
        for uc in self.cfg.get("upstreams", []):
            u = Upstream(uc)
            if u.name in old:
                u.models = old[u.name].models
                u.last_error = old[u.name].last_error
            new[u.name] = u
        self.upstreams = new
        rt = self.cfg.get("routing", {})
        self.default_order = rt.get("default_order") or list(self.upstreams.keys())
        self.model_order = rt.get("model_order", {})
        self.aliases = rt.get("aliases", {})
        self.groups = rt.get("groups", {})
        self.chain = [dict(e) for e in rt.get("chain", [])]
        self.chain_group_name = rt.get("chain_group", "chain")

    def _write_config(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False, indent=2)

    def save_config(self, new_cfg):
        # 掩码 Key 还原：界面回传的 "sk-a2a...6841" 不能覆盖真实值
        by_name = {u["name"]: u for u in self.cfg.get("upstreams", [])}
        for u in new_cfg.get("upstreams", []):
            old = by_name.get(u.get("name"))
            if old and ("..." in str(u.get("api_key", "")) or u.get("api_key") == ""):
                u["api_key"] = old.get("api_key", "")
        self.cfg = new_cfg
        self._write_config()
        self._rebuild_upstreams()
        self.refresh_catalog()
        return True

    def add_upstream(self, spec):
        name = spec.get("name", "").strip()
        base = spec.get("base_url", "").strip()
        if not name or not base:
            return {"error": "名称和 base_url 必填"}
        if name in self.upstreams:
            return {"error": "上游已存在"}
        entry = {
            "name": name, "base_url": base,
            "api_key": spec.get("api_key", ""),
            "protocols": spec.get("protocols") or [PROTO_CHAT],
            "priority": spec.get("priority", len(self.upstreams) + 1),
            "enabled": True, "timeout": spec.get("timeout", 120),
        }
        self.cfg.setdefault("upstreams", []).append(entry)
        if name not in self.default_order:
            self.default_order.append(name)
            self.cfg.setdefault("routing", {})["default_order"] = self.default_order
        self._write_config()
        self._rebuild_upstreams()
        u = self.upstreams.get(name)
        if u:
            u.fetch_models()
        return {"ok": True}

    def update_upstream(self, name, patch):
        for u in self.cfg.get("upstreams", []):
            if u.get("name") == name:
                for k in ("enabled", "priority", "base_url", "timeout"):
                    if k in patch:
                        u[k] = patch[k]
                if "api_key" in patch and "..." not in str(patch["api_key"]):
                    u["api_key"] = patch["api_key"]
                self._write_config()
                self._rebuild_upstreams()
                return {"ok": True}
        return {"error": "上游不存在"}

    def remove_upstream(self, name):
        before = len(self.cfg.get("upstreams", []))
        self.cfg["upstreams"] = [u for u in self.cfg.get("upstreams", []) if u.get("name") != name]
        if len(self.cfg["upstreams"]) == before:
            return {"error": "上游不存在"}
        self.default_order = [n for n in self.default_order if n != name]
        self.cfg.setdefault("routing", {})["default_order"] = self.default_order
        self._write_config()
        self._rebuild_upstreams()
        return {"ok": True}

    def test_upstream(self, name):
        u = self.upstreams.get(name)
        if not u:
            return {"ok": False, "error": "上游不存在"}
        ok = u.fetch_models()
        return {"ok": ok, "models": len(u.models), "error": u.last_error}

    def _chain_candidates(self):
        out = []
        for entry in self.chain:
            u = self.upstreams.get(entry.get("upstream"))
            mid = entry.get("model")
            if u and mid:
                out.append((u, mid))
        return out

    # Agent2API 的 owned_by -> 可读名称（Magpie 的 owned_by 本身就可读）
    PROVIDER_NAMES = {
        "workbuddy": "WorkBuddy 国内",
        "workbuddy-intl": "WorkBuddy 国际",
        "raccoon": "小浣熊",
        "qoder": "Qoder",
        "autoclaw": "AutoClaw",
        "trae": "Trae",
        "accio-cn": "Accio 国内",
        "accio": "Accio 国际",
        "cline-free": "Cline Free",
        "cline-pass": "Cline Pass",
        "loomy": "Loomy 讯飞",
        "codearts": "CodeArts",
        "zcode": "ZCode",
        "catpaw": "CatPaw",
    }

    def _provider_label(self, upstream, provider_id):
        label = self.PROVIDER_NAMES.get(provider_id)
        if label:
            return label
        if provider_id and provider_id.startswith("custom-"):
            return "自定义 " + provider_id.replace("custom-", "")[:6]
        return provider_id or upstream

    def chain_public(self):
        groups = {}
        for u in self.upstreams.values():
            with u.lock:
                models = dict(u.models)
            for mid, info in models.items():
                pid = info.get("owned_by") or u.name
                groups.setdefault((u.name, pid), []).append(mid)
        providers = []
        for (uname, pid), mids in groups.items():
            providers.append({
                "name": self._provider_label(uname, pid),
                "provider_id": pid,
                "upstream": uname,
                "models": sorted(mids),
            })
        providers.sort(key=lambda p: (p["upstream"], p["name"]))
        chain = []
        for e in self.chain:
            item = dict(e)
            u = self.upstreams.get(item.get("upstream"))
            if u and not item.get("provider"):
                info = u.models.get(item.get("model"))
                if info:
                    item["provider"] = info.get("owned_by") or ""
            chain.append(item)
        return {
            "providers": providers,
            "chain": chain,
            "chain_group": self.chain_group_name,
        }

    def save_chain(self, entries):
        cleaned = []
        for e in entries or []:
            model = (e.get("model") or "").strip()
            upstream = (e.get("upstream") or "").strip()
            if not model:
                continue
            if upstream and upstream not in self.upstreams:
                continue
            if not upstream:
                for u in self.upstreams.values():
                    if u.has_model(model):
                        upstream = u.name
                        break
                if not upstream and self.default_order:
                    upstream = self.default_order[0]
            cleaned.append({"model": model, "upstream": upstream, "provider": (e.get("provider") or "").strip()})
        self.chain = cleaned
        self.cfg.setdefault("routing", {})["chain"] = cleaned
        self._write_config()
        return {"ok": True, "chain": cleaned}


# ── HTTP 服务 ────────────────────────────────────────────────────────────────
class GatewayServer(ThreadingHTTPServer):
    """ThreadingHTTPServer + 静音客户端主动断连（10053/10054/断管），不刷堆栈"""

    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)):
            return  # 客户端主动断开，属正常现象
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    gateway = None
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"{self.address_string()} {fmt % args}")

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _send(self, status, headers, body, is_stream=False):
        try:
            self.send_response(status)
            for k, v in headers.items():
                if k.lower() in ("transfer-encoding", "content-length", "connection"):
                    continue
                self.send_header(k, v)
            if is_stream:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not is_stream and body:
                self.wfile.write(body)
        except (ConnectionError, OSError) as e:
            log(f"客户端断开，已忽略: {e}")

    def _send_json(self, status, obj):
        self._send(status, {"Content-Type": "application/json"},
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if path in ("/", "/index.html", "/console"):
            self._send_html(200, self._console_page())
        elif path in ("/health", "/healthz"):
            self._send_json(200, self._health())
        elif path == "/v1":
            self._send_json(200, {
                "object": "api_info",
                "message": "统一网关 API 入口，请使用下列具体路径",
                "models": len(self.gateway.merged_models()),
                "endpoints": [
                    "GET  /v1/models",
                    "POST /v1/chat/completions",
                    "POST /v1/responses",
                    "POST /v1/messages",
                    "GET  /health",
                ],
            })
        elif path == "/v1/models":
            self.gateway.refresh_catalog_if_stale()
            models = self.gateway.merged_models()
            self._send_json(200, {"object": "list", "data": models})
        elif path == "/api/overview":
            self._send_json(200, self.gateway.overview())
        elif path == "/api/upstreams":
            self._send_json(200, {"upstreams": [self.gateway.upstream_public(u) for u in self.gateway.upstreams.values()]})
        elif path == "/api/models":
            self._send_json(200, {
                "data": self.gateway.merged_models(),
                "aliases": self.gateway.aliases,
                "groups": self.gateway.groups,
            })
        elif path == "/api/requests":
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except Exception:
                limit = 100
            self._send_json(200, {"requests": self.gateway.recent_requests(limit)})
        elif path == "/api/config":
            self._send_json(200, {"config": self.gateway.masked_config(), "path": self.gateway.config_path})
        elif path == "/api/chain":
            self._send_json(200, self.gateway.chain_public())
        else:
            self._send_json(404, {"error": {"message": "not found", "type": "not_found"}})

    def _send_html(self, status, html):
        self._send(status, {"Content-Type": "text/html; charset=utf-8"}, html.encode("utf-8"))

    def _console_page(self):
        p = os.path.join(HERE, "console.html")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
        return "<h1>console.html 缺失</h1>"

    def _health(self):
        upstreams = []
        for name, u in self.gateway.upstreams.items():
            upstreams.append({
                "name": name,
                "enabled": u.enabled,
                "models": len(u.models),
                "last_error": u.last_error,
            })
        return {"status": "ok", "upstreams": upstreams}

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/"):
            self._handle_api_post(path)
            return
        if path == "/v1/chat/completions":
            inbound = PROTO_CHAT
        elif path == "/v1/responses":
            inbound = PROTO_RESPONSES
        elif path == "/v1/messages":
            inbound = PROTO_ANTHROPIC
        elif path == "/v1/messages/count_tokens":
            # 简化：转发到支持该协议的上游
            inbound = PROTO_ANTHROPIC
        else:
            self._send_json(404, {"error": {"message": "not found", "type": "not_found"}})
            return

        body = self._read_body()
        if not body:
            self._send_json(400, {"error": {"message": "empty body", "type": "invalid_request"}})
            return
        stream_out = bool(body.get("stream"))

        status, headers, payload, meta = self.gateway.forward(inbound, body, stream_out)

        if meta.get("_stream"):
            # 同协议流式：逐块转发 SSE
            self._send(status, headers, b"", is_stream=True)
            try:
                while True:
                    chunk = payload.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception as e:
                log(f"流式转发中断: {e}")
            self.gateway._record(meta["upstream"], meta["model"], b"", status, meta["degraded"])
            return

        self._send(status, headers, payload)

    # ── 管理 API ──
    def _handle_api_post(self, path):
        body = self._read_body()
        if path == "/api/refresh":
            self.gateway.refresh_catalog()
            self._send_json(200, {"ok": True})
        elif path == "/api/upstreams":
            self._send_json(200, self.gateway.add_upstream(body))
        elif path == "/api/config":
            ok = self.gateway.save_config(body)
            self._send_json(200, {"ok": ok})
        elif path == "/api/chain":
            self._send_json(200, self.gateway.save_chain(body.get("chain", [])))
        elif path.startswith("/api/upstreams/") and path.endswith("/test"):
            name = urllib.parse.unquote(path[len("/api/upstreams/"):-len("/test")])
            self._send_json(200, self.gateway.test_upstream(name))
        else:
            self._send_json(404, {"error": "not found"})

    def do_PATCH(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/upstreams/"):
            name = urllib.parse.unquote(path[len("/api/upstreams/"):])
            body = self._read_body()
            self._send_json(200, self.gateway.update_upstream(name, body))
        else:
            self._send_json(404, {"error": "not found"})

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/upstreams/"):
            name = urllib.parse.unquote(path[len("/api/upstreams/"):])
            self._send_json(200, self.gateway.remove_upstream(name))
        else:
            self._send_json(404, {"error": "not found"})


def refresh_catalog_if_stale(self):
    if time.time() - self.last_catalog > 300:
        self.refresh_catalog()
        self.last_catalog = time.time()


Gateway.refresh_catalog_if_stale = refresh_catalog_if_stale


# ── 入口 ────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Agent2API + Magpie 统一本地网关")
    ap.add_argument("-c", "--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--check", action="store_true", help="只探测上游，不启动服务")
    args = ap.parse_args()

    cfg = load_config(args.config)
    gw = Gateway(cfg, args.config)

    log(f"配置加载完成，上游: {list(gw.upstreams.keys())}")
    gw.refresh_catalog()

    if args.check:
        for name, u in gw.upstreams.items():
            log(f"[check] {name}: models={len(u.models)} error={u.last_error}")
        return

    Handler.gateway = gw
    host = gw.listen.get("host", "127.0.0.1")
    port = gw.listen.get("port", 3900)
    srv = GatewayServer((host, port), Handler)
    log(f"统一网关启动: http://{host}:{port}  (模型目录 {len(gw.merged_models())} 个)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("已停止")
        srv.shutdown()


if __name__ == "__main__":
    try:
        main()
        log("main() 正常返回，进程即将退出")
    except BaseException as e:
        import traceback
        log(f"FATAL 未捕获异常: {e!r}")
        traceback.print_exc()
        raise
