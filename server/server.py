#!/usr/bin/env python3
"""
MiniCode server.

Делает четыре вещи:
  1. хостит модель (transformers или любой OpenAI-совместимый бэкенд, напр. Ollama);
  2. проверяет API-ключ клиента и применяет его лимиты (clients.json);
  3. хранит описание инструментов и профили агентов (main / planner / editor / explorer),
     собирает системный промпт;
  4. разбирает ответ модели на текст + вызов инструмента.

Сами инструменты выполняет КЛИЕНТ (файлы и команды - на его машине).
"""
import argparse
import datetime
import hmac
import json
import re
import socket
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
CLIENTS_PATH = BASE / "clients.json"
USAGE_PATH = BASE / "usage.json"

# --------------------------------------------------------------------------- #
# Инструменты, которые видит модель. args: имя -> (описание, обязательный?)
# --------------------------------------------------------------------------- #
TOOLS = {
    "read_file": {
        "desc": "Read a text file. Returns lines prefixed with line numbers.",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "offset": ("First line to read (1-based). Default 1.", False),
            "limit": ("Max number of lines. Default 2000.", False),
        },
    },
    "write_file": {
        "desc": "Create a new file or fully overwrite an existing one. Parent folders are created.",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "content": ("Full content of the file, exactly as it must be written.", True),
        },
    },
    "edit_file": {
        "desc": "Replace text in an existing file. old_string must match the file exactly "
                "(including whitespace) and be unique unless replace_all is true. "
                "Read the file first.",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "old_string": ("Exact text to find.", True),
            "new_string": ("Replacement text.", True),
            "replace_all": ("'true' to replace every occurrence. Default false.", False),
        },
    },
    "multi_edit": {
        "desc": "Apply several replacements to ONE existing file, in order, atomically (all or nothing). "
                "Repeat the old_string/new_string pair once per change; pairs are matched by order.",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "old_string": ("Exact text to find. Repeat this argument for every change.", True),
            "new_string": ("Replacement text. Repeat in the same order as old_string.", True),
        },
    },
    "list_dir": {
        "desc": "List files and folders in a directory (folders end with '/'). Use depth for a tree.",
        "args": {
            "path": ("Directory path. Default '.'.", False),
            "depth": ("1 = only this folder (default). Up to 5 shows nested folders as a tree.", False),
        },
    },
    "glob": {
        "desc": "Find files and folders by NAME pattern, e.g. '**/*.py', 'test_*', '*config*', 'src/**/*.{js,ts}'. "
                "Use search to look INSIDE files.",
        "args": {
            "pattern": ("Glob pattern (* ? ** {a,b}). Without '/' it is matched against names at any depth.", True),
            "path": ("Directory to search in. Default '.'.", False),
            "type": ("file | dir | any. Default any.", False),
            "hidden": ("'true' to include hidden files and ignored folders (.git, node_modules...).", False),
        },
    },
    "search": {
        "desc": "Search text or regex. 'where' says WHAT is searched: content (inside files), "
                "names (file and folder names), all (both = everywhere).",
        "args": {
            "pattern": ("Text or regular expression.", True),
            "where": ("content | names | all. Default content.", False),
            "path": ("Directory or file to search in. Default '.'.", False),
            "include": ("Only files matching this glob, e.g. '*.py' or 'src/**/*.ts'.", False),
            "exclude": ("Skip files/folders matching this glob, e.g. 'tests' or '*.min.js'.", False),
            "regex": ("'false' to treat pattern as plain text. Default true.", False),
            "ignore_case": ("'true' for case-insensitive search. Default false.", False),
            "context": ("Lines of context around each content match (0-5). Default 0.", False),
            "max_results": ("Default 100, max 500.", False),
            "hidden": ("'true' to include hidden files and ignored folders.", False),
        },
    },
    "delete_path": {
        "desc": "Delete a file or a folder (recursively). The user is asked to confirm.",
        "args": {"path": ("Path to delete.", True)},
    },
    "move_path": {
        "desc": "Move or rename a file or folder. Fails if the destination already exists.",
        "args": {
            "source": ("Existing path.", True),
            "destination": ("New path.", True),
        },
    },
    "make_dir": {
        "desc": "Create a folder (with parents).",
        "args": {"path": ("Folder path.", True)},
    },
    "run_command": {
        "desc": "Run a shell command in the working directory; returns combined output and exit code. "
                "For long-running processes (servers, watchers) use background=true.",
        "args": {
            "command": ("The shell command.", True),
            "timeout": ("Timeout in seconds. Default 60, max 600.", False),
            "background": ("'true' to start it in the background and return an id immediately.", False),
        },
    },
    "command_output": {
        "desc": "Read NEW output and status of a background command started with run_command.",
        "args": {"id": ("Background command id.", True)},
    },
    "kill_command": {
        "desc": "Stop a background command.",
        "args": {"id": ("Background command id.", True)},
    },
    "web_fetch": {
        "desc": "Download a web page and return its text (HTML is converted to plain text).",
        "args": {
            "url": ("http(s) URL.", True),
            "max_chars": ("Max characters to return. Default 6000, max 20000.", False),
        },
    },
    "web_search": {
        "desc": "Search the web. Returns titles, URLs and snippets.",
        "args": {
            "query": ("Search query.", True),
            "max_results": ("Default 5, max 10.", False),
        },
    },
    "todo_write": {
        "desc": "Create or update your task list for multi-step work (the user sees it). "
                "Send the FULL list each time, one task per line: '[ ] todo', '[~] in progress', '[x] done'.",
        "args": {"todos": ("The full task list, one task per line.", True)},
    },
    "ask_user": {
        "desc": "Ask the user a question and wait for the answer. Use only when blocked by missing information.",
        "args": {"question": ("The question.", True)},
    },
    "spawn_agent": {
        "desc": "Delegate a small self-contained task to a helper agent with its own clean context. "
                "It only sees the task text you write, so include all needed details (file paths etc). "
                "Returns its final answer. Agents: planner (makes a step-by-step plan, read-only), "
                "editor (applies one specific code change), explorer (investigates code or the web, read-only).",
        "args": {
            "agent": ("planner | editor | explorer", True),
            "task": ("Complete description of the task.", True),
        },
    },
}

AGENTS = {
    "main": {
        "tools": list(TOOLS),
        "prompt": (
            "You are MiniCode, an autonomous coding agent running in the user's terminal. "
            "You can inspect and change files and run commands on the user's machine through tools.\n"
            "Guidelines:\n"
            "- Work step by step: look at the project first, then act.\n"
            "- To find things use glob (by file/folder name) and search (inside files; where=all searches names and contents).\n"
            "- Always read a file before editing it. Prefer edit_file / multi_edit for changes, write_file for new files.\n"
            "- After changes, verify them when possible (run the code or tests with run_command).\n"
            "- For tasks with 3+ steps keep a task list with todo_write and update it as you progress.\n"
            "- Use run_command with background=true for servers/watchers, then command_output / kill_command.\n"
            "- Delegate a plan to the planner agent and mechanical edits to the editor agent when it helps.\n"
            "- Use ask_user only when you are truly blocked by missing information.\n"
            "- Be concise. Reply in the same language the user writes in.\n"
            "- When the task is finished, give a short summary of what you did."
        ),
    },
    "planner": {
        "tools": ["read_file", "list_dir", "glob", "search"],
        "prompt": (
            "You are the Planner helper agent. You receive one task and must produce a concrete, short, "
            "numbered implementation plan (max 10 steps) that names exact files and functions. "
            "Inspect the project with the read-only tools if needed. Do NOT change anything. "
            "Your final message must contain only the plan. Reply in the language of the task."
        ),
    },
    "editor": {
        "tools": ["read_file", "edit_file", "multi_edit", "write_file", "list_dir", "glob", "search"],
        "prompt": (
            "You are the Editor helper agent. You receive one precise edit task. Read the relevant file, "
            "make exactly the requested change (nothing extra), and re-read to verify. "
            "Your final message: 1-3 sentences describing what changed. Reply in the language of the task."
        ),
    },
    "explorer": {
        "tools": ["read_file", "list_dir", "glob", "search", "web_fetch", "web_search"],
        "prompt": (
            "You are the Explorer helper agent. You receive one question about the code base (or the web). "
            "Investigate with the read-only tools and answer concisely with file paths and line numbers. "
            "Do NOT change anything. Reply in the language of the task."
        ),
    },
}

TOOL_PROTOCOL = """\
# Tool use
To use a tool, write EXACTLY this format (plain text, no JSON, no markdown fences):

<tool_call name="TOOL_NAME">
<arg name="ARG_NAME">value</arg>
</tool_call>

Rules:
- Make ONE tool call per message and put it at the very END of the message. Then stop and wait: the result \
arrives in the next message inside <tool_result>.
- Argument values are raw text: do NOT escape quotes or newlines. Write file contents exactly as they must appear.
- Some tools (multi_edit) take a repeated argument: repeat the <arg> tag with the same name.
- NEVER invent tool results and never claim you did something without a tool call.
- If a tool result is an error, fix the problem and try again differently.
- When you are done, answer without any tool call.

Example:
I'll look at the file first.
<tool_call name="read_file">
<arg name="path">main.py</arg>
</tool_call>
"""

DEFAULT_LIMITS = {"requests_per_minute": 30, "tokens_per_day": 1_000_000,
                  "max_new_tokens": 2048, "max_concurrent": 2}
DEFAULT_SETTINGS = {"allowed_tools": list(TOOLS), "allow_subagents": True,
                    "max_steps": 25, "subagent_max_steps": 12, "temperature": 0.3}


# --------------------------------------------------------------------------- #
# Модельные бэкенды
# --------------------------------------------------------------------------- #
class TransformersBackend:
    def __init__(self, cfg):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        self.name = cfg["model_id"]
        print(f"[model] loading {self.name} ...")
        self.tok = AutoTokenizer.from_pretrained(self.name)
        kwargs = dict(torch_dtype=getattr(torch, cfg.get("dtype", "bfloat16")),
                      device_map=cfg.get("device_map", "auto"))
        try:
            self.model = AutoModelForCausalLM.from_pretrained(self.name, **kwargs)
        except Exception as e:  # мультимодальные чекпойнты
            print(f"[model] AutoModelForCausalLM failed ({e}); trying ImageTextToText")
            from transformers import AutoModelForImageTextToText
            self.model = AutoModelForImageTextToText.from_pretrained(self.name, **kwargs)
        self.model.eval()
        print("[model] ready")

    def _render(self, messages):
        return self.tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)

    def count(self, messages):
        return len(self.tok(self._render(messages), add_special_tokens=False)["input_ids"])

    def generate(self, messages, max_new_tokens, temperature):
        inputs = self.tok(self._render(messages), add_special_tokens=False,
                          return_tensors="pt").to(self.model.device)
        gen = dict(max_new_tokens=max_new_tokens, stop_strings=["</tool_call>"], tokenizer=self.tok)
        if temperature > 0:
            gen.update(do_sample=True, temperature=temperature, top_p=0.95)
        else:
            gen.update(do_sample=False)
        with self.torch.inference_mode():
            out = self.model.generate(**inputs, **gen)
        new = out[0][inputs["input_ids"].shape[1]:]
        return (self.tok.decode(new, skip_special_tokens=True),
                int(inputs["input_ids"].shape[1]), int(len(new)))


class OpenAIBackend:
    """Ollama / llama.cpp server / vLLM - всё, что умеет /v1/chat/completions."""

    def __init__(self, cfg):
        import requests
        self.requests = requests
        self.url = cfg["openai_base_url"].rstrip("/")
        self.name = cfg["openai_model"]
        self.key = cfg.get("openai_api_key", "")
        print(f"[model] using OpenAI-compatible backend {self.url} model={self.name}")

    def count(self, messages):
        return sum(len(m["content"]) for m in messages) // 3

    def generate(self, messages, max_new_tokens, temperature):
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        r = self.requests.post(f"{self.url}/chat/completions", headers=headers, timeout=900, json={
            "model": self.name, "messages": messages, "max_tokens": max_new_tokens,
            "temperature": temperature, "stop": ["</tool_call>"]})
        r.raise_for_status()
        d = r.json()
        u = d.get("usage", {})
        text = d["choices"][0]["message"]["content"] or ""
        return text, u.get("prompt_tokens", 0), u.get("completion_tokens", len(text) // 3)


# --------------------------------------------------------------------------- #
# Клиенты, лимиты, учёт использования
# --------------------------------------------------------------------------- #
class Clients:
    def __init__(self, path):
        self.path, self.mtime, self.by_key = path, 0, {}
        self.reload()

    def reload(self):
        try:
            m = self.path.stat().st_mtime
            if m == self.mtime:
                return
            data = json.loads(self.path.read_text("utf-8"))
            self.by_key = {c["api_key"]: c for c in data["clients"] if c.get("enabled", True)}
            self.mtime = m
            print(f"[clients] loaded: {', '.join(c['name'] for c in self.by_key.values())}")
        except Exception as e:  # битый JSON не должен ронять сервер
            print(f"[clients] reload failed, keeping old list: {e}")

    def find(self, key):
        self.reload()
        for k, c in self.by_key.items():
            if hmac.compare_digest(k.encode(), key.encode()):
                return c
        return None


class Usage:
    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.hits: dict[str, deque] = {}
        self.active: dict[str, int] = {}
        try:
            self.data = json.loads(path.read_text("utf-8"))
        except Exception:
            self.data = {}

    def today(self, name):
        d = datetime.date.today().isoformat()
        rec = self.data.get(name)
        if not rec or rec.get("date") != d:
            rec = self.data[name] = {"date": d, "tokens": 0, "requests": 0}
        return rec

    def acquire(self, name, lim):
        with self.lock:
            rec = self.today(name)
            if rec["tokens"] >= lim["tokens_per_day"]:
                raise HTTPException(429, "Daily token quota exhausted")
            now = time.time()
            q = self.hits.setdefault(name, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= lim["requests_per_minute"]:
                wait = max(1, int(60 - (now - q[0])) + 1)
                raise HTTPException(429, "Rate limit (requests per minute)", headers={"Retry-After": str(wait)})
            if self.active.get(name, 0) >= lim["max_concurrent"]:
                raise HTTPException(429, "Too many concurrent requests", headers={"Retry-After": "3"})
            q.append(now)
            self.active[name] = self.active.get(name, 0) + 1

    def snapshot(self, name):
        """Текущее состояние лимитов клиента (для /v1/info и команды /stats)."""
        with self.lock:
            rec = dict(self.today(name))
            now = time.time()
            last_min = sum(1 for t in self.hits.get(name, ()) if now - t <= 60)
            reset = datetime.datetime.combine(datetime.date.today() + datetime.timedelta(days=1), datetime.time.min)
            return {"tokens_today": rec["tokens"], "requests_today": rec["requests"],
                    "requests_last_minute": last_min, "active_requests": self.active.get(name, 0),
                    "quota_resets_at": reset.isoformat(timespec="minutes")}

    def release(self, name, tokens=0):
        with self.lock:
            self.active[name] = max(0, self.active.get(name, 1) - 1)
            rec = self.today(name)
            rec["tokens"] += tokens
            rec["requests"] += 1
            try:
                self.path.write_text(json.dumps(self.data, indent=1), "utf-8")
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Промпты и разбор ответа
# --------------------------------------------------------------------------- #
def effective_tools(agent, settings):
    allowed = set(settings["allowed_tools"])
    tools = [t for t in AGENTS[agent]["tools"] if t in allowed]
    if "spawn_agent" in tools and (agent != "main" or not settings["allow_subagents"]):
        tools.remove("spawn_agent")
    return tools


def build_system_prompt(agent, tools, env):
    out = [AGENTS[agent]["prompt"], "", TOOL_PROTOCOL, "## Available tools"]
    for t in tools:
        spec = TOOLS[t]
        out.append(f"\n### {t}\n{spec['desc']}\nArguments:")
        for a, (d, req) in spec["args"].items():
            out.append(f"  - {a} ({'required' if req else 'optional'}): {d}")
    out.append("\n## Environment")
    for k, v in (env or {}).items():
        out.append(f"- {k}: {v}")
    return "\n".join(out)


CALL_RE = re.compile(r'<tool_call\s+name="([^"]+)"\s*>(.*?)</tool_call>', re.S)
ARG_RE = re.compile(r'<arg\s+name="([^"]+)"\s*>(.*?)</arg>', re.S)


def _clean(v):
    if v.startswith("\n"):
        v = v[1:]
    if v.endswith("\n"):
        v = v[:-1]
    return v


def parse_output(text, tools):
    """-> (raw_text, visible_text, tool_calls, error)"""
    t = text.rstrip()
    if "<tool_call" in t and "</tool_call>" not in t and t.endswith("</arg>"):
        t += "\n</tool_call>"  # бэкенд срезал стоп-строку
    m = CALL_RE.search(t)
    if not m:
        if "<tool_call" in t:
            return t, t.split("<tool_call")[0].strip(), [], (
                "Your tool call was malformed or cut off. Use exactly: "
                '<tool_call name="NAME"><arg name="ARG">value</arg></tool_call>')
        return t, t.strip(), [], None
    raw = t[:m.end()]
    visible = t[:m.start()].strip()
    name = m.group(1)
    args = {}
    for k, v in ARG_RE.findall(m.group(2)):
        v = _clean(v)
        if k in args:  # повторяющийся аргумент -> список (multi_edit)
            args[k] = (args[k] if isinstance(args[k], list) else [args[k]]) + [v]
        else:
            args[k] = v
    if name not in tools:
        return raw, visible, [], f"Unknown or disabled tool '{name}'. Available tools: {', '.join(tools)}."
    missing = [a for a, (_, req) in TOOLS[name]["args"].items() if req and a not in args]
    if missing:
        return raw, visible, [], f"Tool '{name}' is missing required argument(s): {', '.join(missing)}."
    return raw, visible, [{"name": name, "arguments": args}], None


def to_model_messages(system, messages):
    """tool-результаты -> user-сообщения, склейка подряд идущих одинаковых ролей."""
    out = [{"role": "system", "content": system}]
    for m in messages:
        role, content = m["role"], str(m["content"])
        if role == "tool":
            role = "user"
            content = f'<tool_result name="{m.get("name", "tool")}">\n{content}\n</tool_result>'
        elif role not in ("user", "assistant"):
            continue
        if len(out) > 1 and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + content
        else:
            out.append({"role": role, "content": content})
    if len(out) == 1 or out[1]["role"] != "user":
        out.insert(1, {"role": "user", "content": "(start)"})
    return out


def fit_context(backend, msgs, budget):
    """Выкидывает самые старые пары assistant/user (кроме первого user-сообщения с задачей)."""
    while len(msgs) > 4 and backend.count(msgs) > budget:
        del msgs[2:4]
    return msgs


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #
class ChatReq(BaseModel):
    agent: str = "main"
    messages: list[dict]
    env: dict = Field(default_factory=dict)
    max_new_tokens: Optional[int] = None


app = FastAPI(title="MiniCode server")
CFG: dict = {}
backend = None
clients: Clients
usage: Usage
model_lock = threading.Lock()


def authenticate(authorization):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing API key")
    c = clients.find(authorization[7:].strip())
    if not c:
        raise HTTPException(401, "Invalid API key")
    return (c, {**DEFAULT_LIMITS, **c.get("limits", {})}, {**DEFAULT_SETTINGS, **c.get("settings", {})})


@app.get("/health")
def health():
    """Без авторизации: проверить, что сервер жив и модель загружена."""
    return {"ok": True, "model": backend.name}


@app.get("/v1/info")
def info(authorization: str = Header(None)):
    c, lim, st = authenticate(authorization)
    status = usage.snapshot(c["name"])
    return {"client": c["name"], "model": backend.name, "limits": lim, "settings": st,
            "status": status,
            "usage_today": {"tokens": status["tokens_today"], "requests": status["requests_today"]},
            "agents": {a: effective_tools(a, st) for a in AGENTS},
            "tools": {t: TOOLS[t]["desc"] for t in TOOLS}}


@app.post("/v1/chat")
def chat(req: ChatReq, authorization: str = Header(None)):
    c, lim, st = authenticate(authorization)
    if req.agent not in AGENTS:
        raise HTTPException(400, f"Unknown agent '{req.agent}'")
    name = c["name"]
    usage.acquire(name, lim)
    tokens = 0
    try:
        tools = effective_tools(req.agent, st)
        msgs = to_model_messages(build_system_prompt(req.agent, tools, req.env), req.messages)
        max_new = min(req.max_new_tokens or CFG.get("default_max_new_tokens", 1024), lim["max_new_tokens"])
        msgs = fit_context(backend, msgs, CFG.get("max_context_tokens", 8192) - max_new)
        t0 = time.time()
        with model_lock:
            text, p_tok, c_tok = backend.generate(msgs, max_new, float(st["temperature"]))
        tokens = p_tok + c_tok
        raw, visible, calls, err = parse_output(text, tools)
        with usage.lock:
            today = usage.today(name)["tokens"] + tokens
        print(f"[{name}/{req.agent}] {p_tok}+{c_tok} tok, {time.time() - t0:.1f}s, "
              f"call={calls[0]['name'] if calls else '-'}{' ERR' if err else ''}")
        return {"text": raw, "content": visible, "tool_calls": calls, "error": err,
                "usage": {"prompt_tokens": p_tok, "completion_tokens": c_tok,
                          "tokens_today": today, "tokens_per_day": lim["tokens_per_day"]}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Generation failed: {e}")
    finally:
        usage.release(name, tokens)


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # пакет не отправляется, нужен только выбор интерфейса
            return sk.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def main():
    global CFG, backend, clients, usage
    ap = argparse.ArgumentParser()
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    a = ap.parse_args()
    CFG = json.loads(CONFIG_PATH.read_text("utf-8"))
    clients, usage = Clients(CLIENTS_PATH), Usage(USAGE_PATH)
    backend = OpenAIBackend(CFG) if CFG.get("backend") == "openai" else TransformersBackend(CFG)
    for c in clients.by_key:
        if "CHANGE-ME" in c:
            print("[warning] clients.json содержит ключ-пример (CHANGE-ME) - замените его!")
    host, port = a.host or CFG.get("host", "0.0.0.0"), a.port or CFG.get("port", 3395)
    print(f"[server] клиенты подключаются к http://{lan_ip()}:{port}")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
