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
import os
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
MEM_DIR = BASE / "memory"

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
        "desc": "Create a new file or fully overwrite an existing one. Parent folders are created. "
                "Keep ONE call under ~80 lines: for a longer file write the beginning here and add the rest "
                "with append_file (a reply that is too long gets cut off and the call is lost).",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "content": ("Content of the file (or of its first part), exactly as it must be written.", True),
        },
    },
    "append_file": {
        "desc": "Add text to the END of a file (the file is created if it does not exist). "
                "Use it to write long files in several parts: write_file for the first part, "
                "then append_file for each next part (about 80 lines per call).",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "content": ("Text to add at the end of the file, exactly as it must be written.", True),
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
    "memory_read": {
        "desc": "Read long-term memory notes. scope=account: notes that follow the user's account in every project; "
                "scope=project: notes of the current folder only. Optional query filters notes by text.",
        "args": {
            "scope": ("account (default) | project.", False),
            "query": ("Only notes containing this text.", False),
        },
    },
    "memory_save": {
        "desc": "Save ONE short durable note (a fact, preference, decision, how to run the project). "
                "Pass id to rewrite an existing note instead of adding a duplicate. Never store secrets.",
        "args": {
            "text": ("The note, max ~300 characters.", True),
            "id": ("Id of the note to replace. Omit to add a new one.", False),
            "scope": ("account (default) | project.", False),
        },
    },
    "memory_delete": {
        "desc": "Delete a memory note that is wrong or outdated.",
        "args": {
            "id": ("Note id.", True),
            "scope": ("account (default) | project.", False),
        },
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
            "- Long-term memory: the notes shown below under 'Long-term memory' are already known to you. "
            "Save durable facts with memory_save (what the user asks you to remember, preferences, project decisions); "
            "use memory_read to look up more; fix wrong notes instead of duplicating them.\n"
            "- web_search is unreliable. For weather use web_fetch on https://wttr.in/<city>?format=3 "
            "(English city name); otherwise web_fetch a known URL.\n"
            "- Never put more than ~80 lines into one tool call: write long files in parts "
            "(write_file for the first part, then append_file for the rest).\n"
            "- If a tool result is an error, read it, fix the call and continue. Never give up after an error "
            "and never send an empty reply: keep working until the task is finished.\n"
            "- Do not announce an action without doing it: if you say you will do something, "
            "make the tool call in the same message.\n"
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
        "tools": ["read_file", "edit_file", "multi_edit", "write_file", "append_file", "list_dir", "glob", "search"],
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
                    "max_steps": 25, "subagent_max_steps": 12, "temperature": 0.3, "memory": True}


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
        text = self.tok.decode(new, skip_special_tokens=True)
        truncated = len(new) >= max_new_tokens and not text.rstrip().endswith("</tool_call>")
        return text, int(inputs["input_ids"].shape[1]), int(len(new)), truncated


class CountMixin:
    """Оценка токенов по символам; коэффициент подстраивается под реальные prompt_tokens бэкенда.
    Раньше считалось chars/3 - для русского текста и кода это занижало размер, и контекст переполнялся."""
    cpt = 2.5  # символов на токен (консервативно)
    ctx = 8192

    @staticmethod
    def _chars(messages):
        return sum(len(m["content"]) + 8 for m in messages)

    def count(self, messages):
        return int(self._chars(messages) / self.cpt) + 1

    def calibrate(self, messages, prompt_tokens):
        # если промпт упёрся в потолок контекста, бэкенд мог его обрезать - такому числу верить нельзя
        if prompt_tokens > 200 and prompt_tokens < self.ctx * 0.93:
            obs = self._chars(messages) / prompt_tokens
            self.cpt = max(1.2, min(3.2, 0.7 * self.cpt + 0.3 * obs))


def post_with_retry(requests, url, headers, body, tries=3):
    """Временные сбои бэкенда (перезапуск Ollama, 5xx) не должны ронять ход агента."""
    last = None
    for attempt in range(tries):
        try:
            r = requests.post(url, headers=headers, timeout=(10, 900), json=body)
            if r.status_code >= 500:
                raise RuntimeError(f"backend HTTP {r.status_code}: {r.text[:200]}")
            return r
        except (requests.ConnectionError, requests.Timeout, RuntimeError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"model backend unavailable: {last}")


class OllamaBackend(CountMixin):
    """Родной API Ollama (/api/chat). В отличие от OpenAI-совместимого эндпоинта позволяет задать
    num_ctx (иначе Ollama молча берёт 4096 и обрезает промпт) и отключить «размышления» модели."""

    def __init__(self, cfg):
        import requests
        self.requests = requests
        self.url = cfg.get("ollama_url", "http://localhost:11434").rstrip("/")
        self.name = cfg.get("ollama_model") or cfg.get("openai_model")
        self.ctx = int(cfg.get("max_context_tokens", 8192))
        self.think = bool(cfg.get("think", False))
        self.keep_alive = cfg.get("ollama_keep_alive")
        print(f"[model] using Ollama {self.url} model={self.name} num_ctx={self.ctx} think={self.think}")

    def generate(self, messages, max_new_tokens, temperature):
        body = {"model": self.name, "messages": messages, "stream": False, "think": self.think,
                "options": {"num_ctx": self.ctx, "num_predict": max_new_tokens,
                            "temperature": temperature, "stop": ["</tool_call>"]}}
        if self.keep_alive:
            body["keep_alive"] = self.keep_alive
        r = post_with_retry(self.requests, f"{self.url}/api/chat", {}, body)
        if r.status_code == 400 and "think" in r.text.lower():  # модель не умеет think - повторяем без поля
            body.pop("think")
            self.think = None
            r = post_with_retry(self.requests, f"{self.url}/api/chat", {}, body)
        r.raise_for_status()
        d = r.json()
        text = (d.get("message") or {}).get("content") or ""
        p_tok, c_tok = d.get("prompt_eval_count", 0), d.get("eval_count", len(text) // 3)
        if p_tok >= self.ctx - 16:
            print(f"[warn] prompt used {p_tok} of num_ctx={self.ctx}: the history is being cut, raise max_context_tokens")
        self.calibrate(messages, p_tok)
        return text, p_tok, c_tok, d.get("done_reason") == "length"


class OpenAIBackend(CountMixin):
    """llama.cpp server / vLLM / Ollama через /v1/chat/completions (контекст Ollama тут задать нельзя!)."""

    def __init__(self, cfg):
        import requests
        self.requests = requests
        self.url = cfg["openai_base_url"].rstrip("/")
        self.name = cfg["openai_model"]
        self.key = cfg.get("openai_api_key", "")
        self.ctx = int(cfg.get("max_context_tokens", 8192))
        self.extra = cfg.get("openai_extra") or {}  # например {"reasoning_effort": "none"}
        print(f"[model] using OpenAI-compatible backend {self.url} model={self.name}")

    def generate(self, messages, max_new_tokens, temperature):
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        body = {"model": self.name, "messages": messages, "max_tokens": max_new_tokens,
                "temperature": temperature, "stop": ["</tool_call>"], **self.extra}
        r = post_with_retry(self.requests, f"{self.url}/chat/completions", headers, body)
        r.raise_for_status()
        d = r.json()
        u = d.get("usage") or {}
        choice = d["choices"][0]
        text = (choice.get("message") or {}).get("content") or ""
        p_tok = u.get("prompt_tokens", 0)
        self.calibrate(messages, p_tok)
        return text, p_tok, u.get("completion_tokens", len(text) // 3), choice.get("finish_reason") == "length"


# --------------------------------------------------------------------------- #
# Долгая память аккаунта: заметки, которые видит модель и правит пользователь
# --------------------------------------------------------------------------- #
class Memory:
    MAX_NOTE, MAX_NOTES = 600, 300

    def __init__(self, folder):
        self.dir, self.lock = folder, threading.Lock()

    def _path(self, name):
        return self.dir / (re.sub(r"[^\w.-]", "_", name) + ".json")

    def _load(self, name):
        try:
            d = json.loads(self._path(name).read_text("utf-8"))
        except Exception:
            d = {}
        d.setdefault("next", 1)
        d.setdefault("entries", [])
        return d

    def _save(self, name, d):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self._path(name))

    def list(self, name):
        with self.lock:
            return self._load(name)["entries"]

    def add(self, name, text, by):
        text = text.strip()[:self.MAX_NOTE]
        if not text:
            raise HTTPException(400, "Empty note")
        with self.lock:
            d = self._load(name)
            if len(d["entries"]) >= self.MAX_NOTES:
                raise HTTPException(400, f"Memory is full ({self.MAX_NOTES} notes): delete or merge old ones")
            now = datetime.datetime.now().isoformat(timespec="seconds")
            e = {"id": d["next"], "text": text, "by": by, "created": now, "updated": now}
            d["next"] += 1
            d["entries"].append(e)
            self._save(name, d)
            return e

    def update(self, name, i, text, by):
        text = text.strip()[:self.MAX_NOTE]
        if not text:
            raise HTTPException(400, "Empty note")
        with self.lock:
            d = self._load(name)
            for e in d["entries"]:
                if e["id"] == i:
                    e.update(text=text, by=by, updated=datetime.datetime.now().isoformat(timespec="seconds"))
                    self._save(name, d)
                    return e
        raise HTTPException(404, f"No note with id {i}")

    def delete(self, name, i):
        with self.lock:
            d = self._load(name)
            keep = [e for e in d["entries"] if e["id"] != i]
            if len(keep) == len(d["entries"]):
                raise HTTPException(404, f"No note with id {i}")
            d["entries"] = keep
            self._save(name, d)
        return {"deleted": i}

    def render(self, name, cap=1800):
        """Текст для системного промпта: свежие заметки первыми, в пределах cap символов."""
        entries = list(reversed(self.list(name)))
        lines, used = [], 0
        for k, e in enumerate(entries):
            line = f"[{e['id']}] {e['text']}"
            if used + len(line) > cap:
                lines.append(f"... and {len(entries) - k} more notes (use memory_read)")
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)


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
    if "write_file" in allowed:
        allowed.add("append_file")  # старые clients.json не знают про append_file
    mem = {"memory_read", "memory_save", "memory_delete"}
    allowed = (allowed | mem) if settings.get("memory", True) else (allowed - mem)
    tools = [t for t in AGENTS[agent]["tools"] if t in allowed]
    if "spawn_agent" in tools and (agent != "main" or not settings["allow_subagents"]):
        tools.remove("spawn_agent")
    return tools


def first_sentences(text, n=3, cap=330):
    return " ".join(re.split(r"(?<=[.!?])\s+", text.strip())[:n])[:cap]


def build_system_prompt(agent, tools, env, memory=""):
    compact = CFG.get("compact_tools", True)  # короче описания = больше места под историю в маленьком контексте
    head = AGENTS[agent]["prompt"]
    if "memory_save" not in tools:  # память отключена - не тратим токены на упоминания о ней
        head = "\n".join(l for l in head.split("\n") if not l.startswith("- Long-term memory"))
    out = [head, "", TOOL_PROTOCOL, "## Available tools (* = required argument)"]
    for t in tools:
        spec = TOOLS[t]
        out.append(f"\n### {t}\n{first_sentences(spec['desc']) if compact else spec['desc']}")
        for a, (d, req) in spec["args"].items():
            out.append(f"  - {a}{'*' if req else ''}: {d[:90] if compact else d}")
    if memory and agent == "main":
        out.append("\n## Long-term memory (notes of this account; manage with memory_read / memory_save / memory_delete)")
        out.append(memory)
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


EMPTY_MSG = ("Your reply was empty. Continue the task: make the next tool call, "
             "or, if everything is done, write a short final answer.")
ANNOUNCE_MSG = ("You said what you are going to do but made no tool call. "
                "Make the tool call now (in this message), or give the final answer.")


def truncated_msg(tools):
    how = ("write_file with only the first ~60-80 lines, then append_file for each next part"
           if "append_file" in tools else "smaller write_file / edit_file calls")
    return ("Your reply was CUT OFF by the output token limit in the middle of a tool call, so nothing was done. "
            f"Do NOT repeat the same big call. Split the work: {how}.")


def parse_output(text, tools, truncated=False):
    """-> (raw_text, visible_text, tool_calls, error)"""
    t = text.rstrip()
    if not t:
        return t, "", [], (truncated_msg(tools) if truncated else EMPTY_MSG)
    if "<tool_call" in t and "</tool_call>" not in t and not truncated:
        # бэкенд срезал стоп-строку (или модель не закрыла теги) - достраиваем хвост
        if len(re.findall(r"<arg\s", t)) > t.count("</arg>"):
            t += "</arg>"
        t += "\n</tool_call>"
    m = CALL_RE.search(t)
    if not m:
        if "<tool_call" in t:
            visible = t.split("<tool_call")[0].strip()
            return t, visible, [], (truncated_msg(tools) if truncated else
                                    "Your tool call was malformed. Use exactly: "
                                    '<tool_call name="NAME"><arg name="ARG">value</arg></tool_call>')
        if not truncated and t.endswith((":", "…", "...")):
            return t, t, [], ANNOUNCE_MSG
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
    # одно гигантское сообщение (например вывод команды): режем самое длинное из середины
    for _ in range(8):
        if backend.count(msgs) <= budget:
            break
        i = max(range(1, len(msgs)), key=lambda k: len(msgs[k]["content"]), default=None)
        if i is None or len(msgs[i]["content"]) < 1200:
            break
        c = msgs[i]["content"]
        keep = len(c) // 2
        msgs[i] = {**msgs[i], "content": c[:keep * 2 // 3] + "\n... [cut to fit context] ...\n" + c[-(keep // 3):]}
    return msgs


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #
class ChatReq(BaseModel):
    agent: str = "main"
    messages: list[dict]
    env: dict = Field(default_factory=dict)
    max_new_tokens: Optional[int] = None


class MemReq(BaseModel):
    text: str
    by: str = "user"


app = FastAPI(title="MiniCode server")
CFG: dict = {}
backend = None
clients: Clients
usage: Usage
memory = Memory(MEM_DIR)
model_lock = threading.Lock()


def authenticate(authorization):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Missing API key")
    c = clients.find(authorization[7:].strip())
    if not c:
        raise HTTPException(401, "Invalid API key")
    return (c, {**DEFAULT_LIMITS, **c.get("limits", {})}, {**DEFAULT_SETTINGS, **c.get("settings", {})})


def memory_account(authorization):
    c, _, st = authenticate(authorization)
    if not st.get("memory", True):
        raise HTTPException(403, "Memory is disabled for this client")
    return c["name"]


@app.get("/v1/memory")
def mem_list(authorization: str = Header(None)):
    return {"entries": memory.list(memory_account(authorization))}


@app.post("/v1/memory")
def mem_add(req: MemReq, authorization: str = Header(None)):
    return {"entry": memory.add(memory_account(authorization), req.text, req.by)}


@app.put("/v1/memory/{note_id}")
def mem_update(note_id: int, req: MemReq, authorization: str = Header(None)):
    return {"entry": memory.update(memory_account(authorization), note_id, req.text, req.by)}


@app.delete("/v1/memory/{note_id}")
def mem_delete(note_id: int, authorization: str = Header(None)):
    return memory.delete(memory_account(authorization), note_id)


@app.get("/health")
def health():
    """Без авторизации: проверить, что сервер жив и модель загружена."""
    return {"ok": True, "model": backend.name}


@app.get("/v1/info")
def info(authorization: str = Header(None)):
    c, lim, st = authenticate(authorization)
    status = usage.snapshot(c["name"])
    return {"client": c["name"], "model": backend.name, "limits": lim, "settings": st,
            "memory": bool(st.get("memory", True)), "context_limit": CFG.get("max_context_tokens", 8192),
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
        mem_text = memory.render(name) if req.agent == "main" and st.get("memory", True) else ""
        msgs = to_model_messages(build_system_prompt(req.agent, tools, req.env, mem_text), req.messages)
        max_new = min(req.max_new_tokens or CFG.get("default_max_new_tokens", 1024), lim["max_new_tokens"])
        msgs = fit_context(backend, msgs, CFG.get("max_context_tokens", 8192) - max_new)
        t0 = time.time()
        with model_lock:
            text, p_tok, c_tok, truncated = backend.generate(msgs, max_new, float(st["temperature"]))
        tokens = p_tok + c_tok
        raw, visible, calls, err = parse_output(text, tools, truncated)
        with usage.lock:
            today = usage.today(name)["tokens"] + tokens
        print(f"[{name}/{req.agent}] {p_tok}+{c_tok} tok, {time.time() - t0:.1f}s, "
              f"call={calls[0]['name'] if calls else '-'}{' ERR' if err else ''}{' TRUNC' if truncated else ''}")
        return {"text": raw, "content": visible, "tool_calls": calls, "error": err, "truncated": truncated,
                "usage": {"prompt_tokens": p_tok, "completion_tokens": c_tok,
                          "tokens_today": today, "tokens_per_day": lim["tokens_per_day"],
                          "context_limit": CFG.get("max_context_tokens", 8192)}}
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
    kind = CFG.get("backend")
    backend = (OllamaBackend(CFG) if kind == "ollama" else OpenAIBackend(CFG) if kind == "openai"
               else TransformersBackend(CFG))
    for c in clients.by_key:
        if "CHANGE-ME" in c:
            print("[warning] clients.json содержит ключ-пример (CHANGE-ME) - замените его!")
    host, port = a.host or CFG.get("host", "0.0.0.0"), a.port or CFG.get("port", 3395)
    print(f"[server] клиенты подключаются к http://{lan_ip()}:{port}")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
