# unified-gateway

把 **Agent2API** 与 **Magpie** 两个本地网关合成一个统一入口，让所有模型都能稳定调用。

## 它解决什么问题

- Agent2API 手里是**国内 AI 客户端登录态额度**（WorkBuddy、Qoder、小浣熊、AutoClaw、Cline 等），模型多但分散在各客户端生态里。
- Magpie 手里是**订阅 / API Key 池**（Claude Max、ChatGPT Pro、GLM Coding Plan、Kimi Code、各家 API key），擅长订阅池化与多模型路由。
- 两边模型目录不互通、协议各说各话、额度用完就报错。本网关把两者合成一个 `base_url`，客户端只配一次。

## 能力

| 能力 | 说明 |
| --- | --- |
| 统一模型目录 | 合并两边 `/v1/models`，一个入口看到全部模型（带 `owned_by` 标注来源） |
| 统一协议入口 | `/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/v1/messages/count_tokens` |
| 协议互转 | 上游不支持当前协议时自动转译（OpenAI Chat ↔ Anthropic Messages） |
| 路由 + 故障转移 | 按模型选上游，429/5xx 自动冷却并切下一个上游 |
| 模型别名 | 客户端用短名，网关映射到真实模型 |
| 路由组 | 一个组名对应多个候选，逐个尝试 |
| 精确指定 | 请求体写 `upstream/model` 直接锁定上游 |
| 流式透传 | SSE 逐块转发，不缓冲 |
| 用量记账 | 每次调用写 `usage.jsonl`，含上游、模型、token、是否降级 |

## 快速开始

1. 确保两个上游在跑：
   - Agent2API：`http://127.0.0.1:3065/v1`（需要网关 Key）
   - Magpie：`http://127.0.0.1:3425/v1`（免鉴权）

> 启动后打开 **http://127.0.0.1:3900/** 即是控制台（概览 / 上游 / 模型 / 请求 / 设置）。

2. 复制示例配置并填入上游地址与 Key（真实 `config.json` 不要提交到仓库）：

```powershell
Copy-Item config.example.json config.json
# 编辑 config.json，把 agent2api.api_key 换成你自己的网关 Key
```

3. 启动：

```powershell
python unified_gateway.py
```

4. 探测上游（不启动服务）：

```powershell
python unified_gateway.py --check
```

5. 客户端把 `base_url` 指向本网关：

```powershell
# OpenAI 兼容
$env:OPENAI_BASE_URL = "http://127.0.0.1:3900/v1"
$env:OPENAI_API_KEY  = "anything"

# Anthropic 兼容
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:3900"
$env:ANTHROPIC_API_KEY  = "anything"
```

## 配置说明

```jsonc
{
  "listen": { "host": "127.0.0.1", "port": 3900 },
  "upstreams": [
    {
      "name": "agent2api",
      "base_url": "http://127.0.0.1:3065/v1",
      "api_key": "sk-a2a-...",
      "protocols": ["openai_chat", "openai_responses", "anthropic_messages"],
      "priority": 1
    }
  ],
  "routing": {
    "default_order": ["agent2api", "magpie"],
    "model_order": {
      "deepseek-v4.1-flash": ["agent2api", "magpie"]
    },
    "aliases": {
      "fast": "deepseek-v4.1-flash"
    },
    "groups": {
      "coding": ["agent2api:deepseek-v4.1-flash", "magpie:auto/glm-5.3"]
    }
  },
  "cooldown": { "429_seconds": 60, "5xx_seconds": 30 }
}
```

- `default_order`：未显式指定时，按此顺序尝试上游。
- `model_order`：针对某个模型的上游优先级。
- `aliases`：模型短名 → 真实模型名。
- `groups`：组名 → 候选列表，元素格式 `upstream:model` 或 `upstream/model`。

## 控制台

浏览器打开 `http://127.0.0.1:3900/`，包含：

| 标签 | 功能 |
| --- | --- |
| 概览 | 上游状态、合并模型数、今日请求/Token、成功率 |
| 上游 | 列表、启用/停用、测试连通、删除、添加上游 |
| 模型 | 340 个合并模型、按来源筛选、搜索 |
| 模型链路 | 左边选内置提供商，中间勾选该提供商的模型，右边自由排序组成链路 |
| 请求 | 最近 200 条调用记录（来自 `usage.jsonl`） |
| 设置 | 直接编辑 `config.json`（Key 掩码显示，保存时保留原值） |

## 模型链路

参考 Agent2API 转发链路的模型管理：

- **左侧**：内置提供商（agent2api / magpie）
- **中间**：所选提供商包含的全部模型，勾选即加入链路
- **右侧**：已选链路，可鼠标拖拽或 `↑ ↓` 自由排序、`×` 移除
- **保存**：写入配置 `routing.chain`，同时作为路由组 `chain` 生效

用法：

- 客户端请求 `model=chain` → 按链路顺序逐个尝试（故障转移）
- 客户端请求链路内某个具体模型 → 该模型在链路中的上游顺序即为优先级

```powershell
curl.exe http://127.0.0.1:3900/v1/chat/completions -H "Content-Type: application/json" -d '{"model":"chain","messages":[{"role":"user","content":"hi"}]}'
```

管理接口：`GET /api/chain`、`POST /api/chain`（body: `{"chain":[{"model":"...","upstream":"..."}]}`）。

管理接口：`GET /api/overview`、`GET/POST /api/upstreams`、`PATCH/DELETE /api/upstreams/{name}`、`POST /api/upstreams/{name}/test`、`GET /api/models`、`GET /api/requests`、`GET/POST /api/config`、`POST /api/refresh`。

## 端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 各上游状态与模型数 |
| GET | `/v1/models` | 合并后的模型目录 |
| POST | `/v1/chat/completions` | OpenAI Chat（支持流式） |
| POST | `/v1/responses` | OpenAI Responses |
| POST | `/v1/messages` | Anthropic Messages |
| POST | `/v1/messages/count_tokens` | token 计数 |

## 依赖

仅 Python 3 标准库，无需 `pip install`。

## 常驻与自愈（防「老断」）

- `start_gateway.vbs` → `run_gateway.bat`：隐藏窗口守护循环，Python 退出后 30s 自动重启（`gateway.log` 会记录 `python exited code=`）。
- `watchdog.vbs`：常驻看门狗（开机自启，位于 Startup 文件夹 `UnifiedGatewayWatchdog.vbs`），每 60s 探测 `/health`；连续两次失败（间隔 20s，避开守护循环正在重启的窗口）才重新拉起网关，动作记录在 `watchdog.log`。
- 客户端主动断连（WinError 10053/10054）已在服务端静音，不再刷堆栈。
- 排查口诀：`gateway.log` 里出现 `python exited code=` = Python 自己崩了（看前后堆栈）；出现新的「统一网关启动」块且无 exited 行 = 进程树被外部杀掉（看 `watchdog.log` 是不是看门狗救活的）。

## 测试

```powershell
python _test.py           # 基础路由 / 别名 / 组 / 协议
python _test_stream.py    # 流式透传
```
