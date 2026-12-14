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
import gzip
import hmac
import json
import os
import queue
import re
import socket
import threading
import time
import zlib
from collections import deque
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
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
        "desc": "Read a text file. Returns lines prefixed with line numbers. Also extracts the text of PDF, DOCX, "
                "XLSX, PPTX, ODT/ODS/ODP, EPUB and RTF documents. mode=hex shows a hex dump of a binary file.",
        "args": {
            "path": ("File path relative to the working directory.", True),
            "offset": ("First line to read (1-based). Default 1. In hex mode: byte offset.", False),
            "limit": ("Max number of lines. Default 2000. In hex mode: number of bytes (default 256).", False),
            "mode": ("text (default) | hex.", False),
        },
    },
    "view_image": {
        "desc": "Look at an image (png, jpg, webp, gif, bmp): a file in the working directory or an http(s) URL. "
                "The picture is shown to you in the next message. Use it for screenshots, photos, diagrams, "
                "UI mockups and any task where you must actually SEE something.",
        "args": {
            "path": ("Image file path relative to the working directory, or an http(s) URL.", True),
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
        "desc": "Open a web page, PDF, JSON or RSS feed (a search result, a link from another page, a URL the user gave) "
                "and return its text as Markdown (headings, lists, tables, code, links; menus and ads are removed). "
                "Shows the final URL, the title and which part of the text you got. Long pages are read in parts.",
        "args": {
            "url": ("http(s) URL.", True),
            "max_chars": ("Max characters to return. Default 6000, max 40000.", False),
            "offset": ("Start position in the page text, to read further when the reply says 'more'. Default 0.", False),
            "find": ("Return only the passages that contain this text (case-insensitive) instead of the page start: "
                     "the fast way to look something up on a long page.", False),
            "links": ("true = also list the page's links (text + URL) so you can open the next page.", False),
            "raw": ("true = return the unprocessed source (HTML/XML) instead of cleaned text.", False),
            "fresh": ("true = ignore the cache and load the page again.", False),
        },
    },
    "web_search": {
        "desc": "Search the web (DuckDuckGo and others). Returns numbered results: title, URL, snippet. "
                "Snippets are only hints: open the best results with web_fetch, or set read=2 to get their text at once. "
                "source=news for fresh news, source=wikipedia for encyclopedia articles.",
        "args": {
            "query": ("Search query. Operators work: \"exact phrase\", site:example.com, -word, filetype:pdf.", True),
            "max_results": ("Default 5, max 10.", False),
            "source": ("web (default) | news | wikipedia.", False),
            "time": ("Only results from the last d (day) | w (week) | m (month) | y (year).", False),
            "region": ("Region/language of results: ru, us, de, uk, fr, wt-wt (worldwide). For wikipedia: language code (ru, en...).", False),
            "read": ("0-3: also open this many top results and return the beginning of each page. Default 0.", False),
        },
    },
    "download_file": {
        "desc": "Download a file from a URL to disk (like wget): any type and size, with progress, resume and a size limit. "
                "Returns the saved path, size and SHA-256. Afterwards use read_file, view_image, view_video, "
                "listen_audio or archive on it.",
        "args": {
            "url": ("http(s) URL of the file.", True),
            "path": ("Where to save: file path or an existing folder. Default: the file name from the URL in the working directory.", False),
            "overwrite": ("true = replace an existing file. Default false.", False),
            "max_mb": ("Size limit in MB. Default 200, max 4000.", False),
            "resume": ("true = continue an interrupted download (.part file).", False),
        },
    },
    "http_request": {
        "desc": "Send an HTTP request and see the status, headers and body (like curl): REST APIs, forms, checking a URL, "
                "reading response headers. For reading ordinary pages use web_fetch.",
        "args": {
            "url": ("http(s) URL.", True),
            "method": ("GET (default) | POST | PUT | PATCH | DELETE | HEAD.", False),
            "headers": ("One header per line: 'Name: value'.", False),
            "body": ("Request body (JSON text, form data...). Content-Type is guessed if not given.", False),
            "max_chars": ("Max characters of the response body. Default 6000, max 40000.", False),
        },
    },
    "file_info": {
        "desc": "Facts about a file or a folder without reading it all: type, size, dates, permissions, encoding, "
                "line count, hash; for images the dimensions, for audio/video the duration and codecs, for PDF the page "
                "count, for archives the contents; for a folder the number of files, total size, extensions and the "
                "largest files. Use it before opening unknown files.",
        "args": {
            "path": ("File or folder path. Default '.'.", False),
            "hash": ("md5 | sha1 | sha256 | sha512: also compute the checksum of a file.", False),
            "hidden": ("true = count hidden files and service folders (.git, node_modules...) in a folder.", False),
        },
    },
    "copy_path": {
        "desc": "Copy a file or a whole folder. Fails if the destination exists unless overwrite is true.",
        "args": {
            "source": ("Existing path.", True),
            "destination": ("New path.", True),
            "overwrite": ("true = replace the destination.", False),
        },
    },
    "archive": {
        "desc": "Work with archives (.zip, .tar, .tar.gz, .tgz, .tar.bz2, .tar.xz): list the contents, create one from "
                "files/folders, or extract it safely.",
        "args": {
            "action": ("list | create | extract.", True),
            "path": ("The archive file (to read, or to create).", True),
            "source": ("create: file or folder to add. Repeat this argument for several.", False),
            "destination": ("extract: target folder. Default: a folder named like the archive.", False),
            "only": ("extract: only entries whose path starts with this prefix.", False),
        },
    },
    "listen_audio": {
        "desc": "Listen to an audio file or the sound of a video (mp3, wav, m4a, ogg, flac, mp4, mkv...). Returns the speech "
                "as text with time marks, or lets you hear the sound if your model can. Use start/end for a part of a "
                "long recording.",
        "args": {
            "path": ("Audio or video file path relative to the working directory.", True),
            "start": ("Start time: seconds, mm:ss or hh:mm:ss. Default 0.", False),
            "end": ("End time (same format). Default: the end.", False),
            "language": ("Spoken language code (ru, en, de...). Default: detect automatically.", False),
        },
    },
    "view_video": {
        "desc": "Look at a video: file info, evenly spaced frames (shown to you if your model can see images) and the "
                "transcript of the speech. Use start/end to zoom into a part, then more frames.",
        "args": {
            "path": ("Video file path relative to the working directory.", True),
            "frames": ("Number of frames, 1-24. Default 8.", False),
            "start": ("Start time: seconds, mm:ss or hh:mm:ss. Default 0.", False),
            "end": ("End time (same format). Default: the end.", False),
            "speech": ("false = skip the speech transcript. Default true.", False),
            "language": ("Spoken language code for the transcript. Default: detect.", False),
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
            "- Images: view_image shows you an image file or URL (screenshot, photo, diagram); the picture arrives "
            "in the next message. Describe only what you really see.\n"
            "- Files: file_info shows type, size, dates, encoding, line count and hash of a file, or what a folder contains; "
            "use it before opening unknown files. read_file extracts the text of PDF/DOCX/XLSX/PPTX documents by itself.\n"
            "- Media: listen_audio turns speech in audio/video into text; view_video shows frames of a video and its "
            "speech. For a long file look at a part first (start/end), then zoom in. Say honestly what you could not hear or see.\n"
            "- Always read a file before editing it. Prefer edit_file / multi_edit for changes, write_file for new files.\n"
            "- After changes, verify them when possible (run the code or tests with run_command).\n"
            "- For tasks with 3+ steps keep a task list with todo_write and update it as you progress.\n"
            "- Use run_command with background=true for servers/watchers, then command_output / kill_command.\n"
            "- Delegate a plan to the planner agent and mechanical edits to the editor agent when it helps.\n"
            "- Use ask_user only when you are truly blocked by missing information.\n"
            "- Long-term memory: the notes shown below under 'Long-term memory' are already known to you. "
            "Save durable facts with memory_save (what the user asks you to remember, preferences, project decisions); "
            "use memory_read to look up more; fix wrong notes instead of duplicating them.\n"
            "- Web: for anything current or unknown to you (news, versions, docs, prices, error messages) call "
            "web_search with a short specific query (English often works better; operators: site:, phrase in quotes, -word; "
            "time=w for recent results; source=news or source=wikipedia when it fits), then open the 1-3 most relevant "
            "results with web_fetch and read the page itself, not just the snippet (read=2 in web_search does both at once). "
            "Use find=... in web_fetch to jump to the part of a long page you need, links=true to follow a link, offset "
            "to continue a long page. Check important facts on a second source, and name the URLs you relied on. If nothing "
            "useful is found, say so; never invent URLs or facts: fetch only URLs from search results, from the user, or "
            "from page links.\n"
            "- Download: download_file saves any file from a URL to disk (like wget); http_request sends an API request "
            "(like curl). Check the size and type first with http_request method=HEAD when unsure.\n"
            "- If web_search fails, web_fetch a known source directly (documentation site, Wikipedia, "
            "https://wttr.in/<city>?format=3 for weather with an English city name).\n"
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
        "tools": ["read_file", "view_image", "view_video", "listen_audio", "file_info", "list_dir", "glob", "search",
                  "web_fetch", "web_search"],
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
#
# Каждый бэкенд умеет stream(messages, max_new_tokens, temperature, ctl): генератор событий
#   {"t": "tok", "n": токенов_пока, "el": секунд_с_первого_токена}   - ход генерации
#   {"t": "done", "text", "p_tok", "c_tok", "truncated", "gen_s", "prompt_s"}  - итог
# ctl (StreamCtl) позволяет оборвать генерацию снаружи: закрывается соединение с движком,
# и Ollama прекращает считать (раньше сервер дорабатывал отменённый ответ до конца).
# --------------------------------------------------------------------------- #
class StreamCtl:
    def __init__(self):
        self.stop = threading.Event()
        self.resp = None

    def abort(self):
        self.stop.set()
        r = self.resp
        if r is not None:
            try:
                r.close()
            except Exception:
                pass


def truthy_cfg(v):
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


class TransformersBackend:
    vision = False  # изображения через transformers здесь не поддерживаются
    audio = False
    capabilities = []
    image_tokens = 0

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

    def count_one(self, m):
        return len(self.tok(str(m["content"]), add_special_tokens=False)["input_ids"]) + 8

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

    def stream(self, messages, max_new_tokens, temperature, ctl):
        # без живого счётчика: transformers генерирует одним куском
        t0 = time.time()
        text, p, c, truncated = self.generate(messages, max_new_tokens, temperature)
        yield {"t": "done", "text": text, "p_tok": p, "c_tok": c, "truncated": truncated,
               "gen_s": time.time() - t0, "prompt_s": 0.0}


class CountMixin:
    """Оценка токенов по символам; коэффициент подстраивается под реальные prompt_tokens бэкенда.
    Раньше считалось chars/3 - для русского текста и кода это занижало размер, и контекст переполнялся.
    Картинки считаются отдельно: image_tokens на штуку (консервативная оценка, config: image_tokens)."""
    cpt = 2.5  # символов на токен (консервативно)
    ctx = 8192
    image_tokens = 1100
    audio_tps = 25.0  # токенов на секунду звука (Gemma 3n: 25)
    vision = False
    audio = False

    @staticmethod
    def _chars(messages):
        return sum(len(m["content"]) + 8 for m in messages)

    @staticmethod
    def _imgs(messages):
        return sum(len(m.get("images") or ()) for m in messages)

    def _aud_tokens(self, m):
        # WAV 16 кГц моно 16 бит = 32000 байт/с; в base64 на 4/3 больше
        return int(sum(len(a) * 0.75 / 32000 for a in (m.get("audios") or ())) * self.audio_tps)

    def _extra(self, messages):
        return self._imgs(messages) * self.image_tokens + sum(self._aud_tokens(m) for m in messages)

    def count(self, messages):
        return int(self._chars(messages) / self.cpt) + self._extra(messages) + 1

    def count_one(self, m):
        return int((len(m["content"]) + 8) / self.cpt) + len(m.get("images") or ()) * self.image_tokens + self._aud_tokens(m)

    def calibrate(self, messages, prompt_tokens):
        # если промпт упёрся в потолок контекста, бэкенд мог его обрезать - такому числу верить нельзя;
        # если он сильно меньше оценки - скорее всего часть промпта взята из кэша (посчитаны только новые токены)
        text_tokens = prompt_tokens - self._extra(messages)
        if text_tokens < 200 or prompt_tokens >= self.ctx * 0.93:
            return
        if prompt_tokens < 0.55 * self.count(messages):
            return
        obs = self._chars(messages) / text_tokens
        self.cpt = max(1.2, min(3.2, 0.7 * self.cpt + 0.3 * obs))


def open_stream(requests, url, headers, body, ctl, tries=3):
    """POST со стримингом. Временные сбои бэкенда (перезапуск Ollama, 5xx) не должны ронять ход агента."""
    last = None
    for attempt in range(tries):
        if ctl.stop.is_set():
            raise RuntimeError("aborted")
        try:
            # read-таймаут большой: при контексте в сотни тысяч токенов первый токен приходит не сразу
            r = requests.post(url, headers=headers, json=body, stream=True, timeout=(10, 1800))
            ctl.resp = r
            if r.status_code >= 500:
                msg = r.text[:200]
                r.close()
                raise RuntimeError(f"backend HTTP {r.status_code}: {msg}")
            return r
        except (requests.ConnectionError, requests.Timeout, RuntimeError) as e:
            last = e
            if ctl.stop.is_set():
                raise RuntimeError("aborted")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"model backend unavailable: {last}")


class OllamaBackend(CountMixin):
    """Родной API Ollama (/api/chat). В отличие от OpenAI-совместимого эндпоинта позволяет задать
    num_ctx (иначе Ollama молча берёт 4096 и обрезает промпт), отключить «размышления» модели
    и передавать картинки (поле images)."""

    def __init__(self, cfg):
        import requests
        self.requests = requests
        self.url = cfg.get("ollama_url", "http://localhost:11434").rstrip("/")
        self.name = cfg.get("ollama_model") or cfg.get("openai_model")
        self.ctx = int(cfg.get("max_context_tokens", 8192))
        self.think = bool(cfg.get("think", False))
        self.keep_alive = cfg.get("ollama_keep_alive")
        self.options = dict(cfg.get("ollama_options") or {})  # например {"num_batch": 512}
        self.image_tokens = int(cfg.get("image_tokens", 1100))
        self.audio_tps = float(cfg.get("audio_tokens_per_s", 25))
        print(f"[model] using Ollama {self.url} model={self.name} num_ctx={self.ctx} think={self.think}")
        show = self._show()
        self.capabilities = list(show.get("capabilities") or [])
        if self.capabilities:
            print(f"[model] возможности модели по данным Ollama: {', '.join(self.capabilities)}")
        # Родной API Ollama принимает картинки, но не звук: аудио и видео идут через распознавание речи на клиенте
        self.audio = False
        if "audio" in self.capabilities or truthy_cfg(cfg.get("audio", False)):
            print("[model] у модели есть слух, но API Ollama не принимает звук: речь распознаётся на клиенте "
                  "(faster-whisper). Для настоящего аудио-входа используйте backend=openai (llama.cpp / vLLM) и audio=true.")
        want = cfg.get("vision", "auto")
        if str(want).lower() == "auto":
            self.vision = "vision" in (show.get("capabilities") or [])
            how = "определено по возможностям модели в Ollama" if show else "Ollama не ответила на /api/show - выключено"
        else:
            self.vision = truthy_cfg(want)
            how = "задано в config.json"
        print(f"[model] vision (работа с фото): {'ВКЛ' if self.vision else 'выкл'} ({how})")
        lens = [v for k, v in (show.get("model_info") or {}).items()
                if k.endswith(".context_length") and isinstance(v, int)]
        if lens:
            note = "" if self.ctx <= max(lens) else "  <-- больше, чем заявлено у модели: проверьте"
            print(f"[model] контекст модели по карточке: {max(lens)}, num_ctx в запросах: {self.ctx}{note}")

    def _show(self):
        try:
            r = self.requests.post(f"{self.url}/api/show", json={"model": self.name}, timeout=10)
            return r.json() if r.status_code == 200 else {}
        except Exception:
            return {}

    def stream(self, messages, max_new, temperature, ctl):
        body = {"model": self.name, "messages": messages, "stream": True, "think": self.think,
                "options": {**self.options, "num_ctx": self.ctx, "num_predict": max_new,
                            "temperature": temperature, "stop": ["</tool_call>"]}}
        if self.keep_alive:
            body["keep_alive"] = self.keep_alive
        url = f"{self.url}/api/chat"
        r = open_stream(self.requests, url, {}, body, ctl)
        if r.status_code == 400 and "think" in r.text.lower():  # модель не умеет think - повторяем без поля
            r.close()
            body.pop("think")
            self.think = None
            r = open_stream(self.requests, url, {}, body, ctl)
        if r.status_code != 200:
            msg = r.text[:300]
            r.close()
            raise RuntimeError(f"Ollama HTTP {r.status_code}: {msg}")
        parts, n, t_first, last, final = [], 0, None, 0.0, {}
        try:
            for line in r.iter_lines():
                if ctl.stop.is_set():
                    break
                if not line:
                    continue
                d = json.loads(line)
                if d.get("error"):
                    raise RuntimeError(str(d["error"]))
                msg = d.get("message") or {}
                piece = msg.get("content") or ""
                if piece:
                    parts.append(piece)
                if piece or msg.get("thinking"):  # «размышления» тоже токены: счётчик должен идти
                    n += 1
                    if t_first is None:
                        t_first = time.time()
                if d.get("done"):
                    final = d
                    break
                now = time.time()
                if t_first is not None and now - last >= 0.2:
                    last = now
                    yield {"t": "tok", "n": n, "el": now - t_first}
        except Exception:
            if ctl.stop.is_set():
                return  # соединение закрыто нами намеренно
            raise
        finally:
            try:
                r.close()
            except Exception:
                pass
        if ctl.stop.is_set() and not final:
            return
        text = "".join(parts)
        p_tok = final.get("prompt_eval_count", 0)
        c_tok = final.get("eval_count", n or len(text) // 3)
        if p_tok >= self.ctx - 16:
            print(f"[warn] prompt used {p_tok} of num_ctx={self.ctx}: the history is being cut, raise max_context_tokens")
        gen_s = (final.get("eval_duration") or 0) / 1e9 or ((time.time() - t_first) if t_first else 0.0)
        yield {"t": "done", "text": text, "p_tok": p_tok, "c_tok": c_tok,
               "truncated": final.get("done_reason") == "length",
               "gen_s": gen_s, "prompt_s": (final.get("prompt_eval_duration") or 0) / 1e9}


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
        self.image_tokens = int(cfg.get("image_tokens", 1100))
        self.vision = truthy_cfg(cfg.get("vision", False))  # здесь автоопределения нет: включите вручную
        self.audio = truthy_cfg(cfg.get("audio", False))    # модель принимает звук (input_audio): включите вручную
        self.audio_tps = float(cfg.get("audio_tokens_per_s", 25))
        self.capabilities = [c for c, on in (("vision", self.vision), ("audio", self.audio)) if on]
        print(f"[model] using OpenAI-compatible backend {self.url} model={self.name} vision={self.vision} audio={self.audio}")

    @staticmethod
    def _wire(messages):
        out = []
        for m in messages:
            imgs, auds = m.get("images"), m.get("audios")
            if imgs or auds:
                parts = [{"type": "text", "text": m["content"]}] + [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b}"}} for b in (imgs or ())] + [
                    {"type": "input_audio", "input_audio": {"data": b, "format": "wav"}} for b in (auds or ())]
                out.append({"role": m["role"], "content": parts})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def stream(self, messages, max_new, temperature, ctl):
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        body = {"model": self.name, "messages": self._wire(messages), "max_tokens": max_new,
                "temperature": temperature, "stop": ["</tool_call>"], "stream": True,
                "stream_options": {"include_usage": True}, **self.extra}
        url = f"{self.url}/chat/completions"
        r = open_stream(self.requests, url, headers, body, ctl)
        if r.status_code == 400 and "stream_options" in r.text:  # сервер не знает stream_options
            r.close()
            body.pop("stream_options")
            r = open_stream(self.requests, url, headers, body, ctl)
        if r.status_code != 200:
            msg = r.text[:300]
            r.close()
            raise RuntimeError(f"backend HTTP {r.status_code}: {msg}")
        parts, n, t_first, last, usage, finish = [], 0, None, 0.0, {}, None
        try:
            for raw in r.iter_lines():
                if ctl.stop.is_set():
                    break
                line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                d = json.loads(payload)
                usage = d.get("usage") or usage
                ch = (d.get("choices") or [None])[0]
                if ch:
                    piece = (ch.get("delta") or {}).get("content") or ""
                    if piece:
                        parts.append(piece)
                        n += 1
                        if t_first is None:
                            t_first = time.time()
                    finish = ch.get("finish_reason") or finish
                now = time.time()
                if t_first is not None and now - last >= 0.2:
                    last = now
                    yield {"t": "tok", "n": n, "el": now - t_first}
        except Exception:
            if ctl.stop.is_set():
                return
            raise
        finally:
            try:
                r.close()
            except Exception:
                pass
        if ctl.stop.is_set():
            return
        text = "".join(parts)
        p_tok = usage.get("prompt_tokens", 0)
        c_tok = usage.get("completion_tokens", n or len(text) // 3)
        yield {"t": "done", "text": text, "p_tok": p_tok, "c_tok": c_tok, "truncated": finish == "length",
               "gen_s": (time.time() - t_first) if t_first else 0.0, "prompt_s": 0.0}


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
def st_auto_new(settings):
    return settings.get("auto_new_tools", True) is not False


def effective_tools(agent, settings):
    allowed = set(settings["allowed_tools"])
    if "write_file" in allowed:
        allowed.add("append_file")  # старые clients.json не знают про append_file
    mem = {"memory_read", "memory_save", "memory_delete"}
    allowed = (allowed | mem) if settings.get("memory", True) else (allowed - mem)
    # view_image: только если модель умеет видеть картинки; кто может читать файлы, тому можно и смотреть картинки
    if getattr(backend, "vision", False) and "read_file" in allowed:
        allowed.add("view_image")
    else:
        allowed.discard("view_image")
    # новые инструменты получают и старые clients.json: они вытекают из уже выданных прав.
    # Отключить конкретные: "deny_tools": [...] в settings клиента.
    if st_auto_new(settings):
        if "read_file" in allowed:
            allowed |= {"file_info", "listen_audio", "view_video"}
        if "write_file" in allowed:
            allowed |= {"copy_path", "archive"}
        if "web_fetch" in allowed:
            allowed.add("http_request")
            if "write_file" in allowed:
                allowed.add("download_file")
    allowed -= set(settings.get("deny_tools") or ())
    tools = [t for t in AGENTS[agent]["tools"] if t in allowed]
    if "spawn_agent" in tools and (agent != "main" or not settings["allow_subagents"]):
        tools.remove("spawn_agent")
    return tools


def first_sentences(text, n=3, cap=330):
    return " ".join(re.split(r"(?<=[.!?])\s+", text.strip())[:n])[:cap]


def build_system_prompt(agent, tools, env, memory=""):
    compact = CFG.get("compact_tools", "auto")  # короче описания = больше места под историю в маленьком контексте
    if compact == "auto":
        compact = int(CFG.get("max_context_tokens", 8192)) < 16384  # в большом окне полные описания точнее
    head = AGENTS[agent]["prompt"]
    if "view_image" not in tools:
        head = "\n".join(l for l in head.split("\n") if not l.startswith("- Images:"))
    if "file_info" not in tools:
        head = "\n".join(l for l in head.split("\n") if not l.startswith("- Files:"))
    if "listen_audio" not in tools and "view_video" not in tools:
        head = "\n".join(l for l in head.split("\n") if not l.startswith("- Media:"))
    if "download_file" not in tools and "http_request" not in tools:
        head = "\n".join(l for l in head.split("\n") if not l.startswith("- Download:"))
    if "web_search" not in tools and "web_fetch" not in tools:
        head = "\n".join(l for l in head.split("\n") if not l.startswith(("- Web:", "- If web_search fails")))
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


def to_model_messages(system, messages, vision=False, max_images=4, audio=False, max_audios=2):
    """tool-результаты -> user-сообщения, склейка подряд идущих одинаковых ролей.
    Картинки (поле images) и звук (поле audios) остаются только у последних max_images / max_audios сообщений,
    а без vision / audio снимаются все: каждое вложение стоит сотни-тысячи токенов контекста."""
    out = [{"role": "system", "content": system}]
    skip = {}
    for field, ok, keep in (("images", vision, max_images), ("audios", audio, max_audios)):
        total = sum(len(m.get(field) or ()) for m in messages)
        skip[field] = max(0, total - keep) if ok else total
    why = {"images": ("image(s)", "the model cannot see images"), "audios": ("audio clip(s)", "the model cannot hear audio directly")}
    for m in messages:
        role, content = m["role"], str(m["content"])
        att = {}
        for field, ok in (("images", vision), ("audios", audio)):
            items = list(m.get(field) or ())
            if items:
                drop = min(skip[field], len(items))
                skip[field] -= drop
                items = items[drop:]
                if drop:
                    label, reason = why[field]
                    content += f"\n[{drop} {label} not shown: " + (reason + "]" if not ok else "removed from context to save space]")
                if items:
                    att[field] = items
        if role == "tool":
            role = "user"
            content = f'<tool_result name="{m.get("name", "tool")}">\n{content}\n</tool_result>'
        elif role not in ("user", "assistant"):
            continue
        if len(out) > 1 and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + content
            for f, items in att.items():
                out[-1].setdefault(f, []).extend(items)
        else:
            msg = {"role": role, "content": content, **att}
            out.append(msg)
    if len(out) == 1 or out[1]["role"] != "user":
        out.insert(1, {"role": "user", "content": "(start)"})
    return out


def fit_context(backend, msgs, budget):
    """Страховка на сервере: выкидывает самые старые пары assistant/user (кроме системного промпта и первого
    user-сообщения с задачей). Оценки считаются один раз по сообщению, а не заново для всего списка
    (при окне в сотни тысяч токенов прежний пересчёт на каждом шаге был заметно медленным).
    Основное сжатие истории делает клиент (он режет контекст заранее и надолго, чтобы не ломать кэш префикса)."""
    est = [backend.count_one(m) for m in msgs]
    total = sum(est)
    while len(msgs) > 4 and total > budget:
        total -= est[2] + est[3]
        del msgs[2:4], est[2:4]
    # одно гигантское сообщение (например вывод команды): режем самое длинное из середины
    for _ in range(8):
        if total <= budget:
            break
        i = max(range(1, len(msgs)), key=lambda k: len(msgs[k]["content"]), default=None)
        if i is None or len(msgs[i]["content"]) < 1200:
            break
        c = msgs[i]["content"]
        keep = len(c) // 2
        msgs[i] = {**msgs[i], "content": c[:keep * 2 // 3] + "\n... [cut to fit context] ...\n" + c[-(keep // 3):]}
        total += backend.count_one(msgs[i]) - est[i]
        est[i] = backend.count_one(msgs[i])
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


class GzipRequestMiddleware:
    """Принимает запросы со сжатым телом (Content-Encoding: gzip). История в сотни тысяч токенов - это сотни КБ JSON
    в каждом запросе агента; сжатие уменьшает их в 4-8 раз. Клиент без сжатия работает как раньше."""
    LIMIT = 512 * 1024 * 1024

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or dict(scope["headers"]).get(b"content-encoding", b"").lower() != b"gzip":
            return await self.app(scope, receive, send)
        body = b""
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                return
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        try:
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = d.decompress(body, self.LIMIT)
            if d.unconsumed_tail:
                raise ValueError("too large")
        except Exception:
            err = b'{"detail":"Bad gzip request body"}'
            await send({"type": "http.response.start", "status": 400,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(err)).encode())]})
            await send({"type": "http.response.body", "body": err})
            return
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"content-encoding", b"content-length")]
        headers.append((b"content-length", str(len(data)).encode()))
        sent = False

        async def new_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()  # дальше - обычные события (в том числе отключение клиента)

        await self.app(dict(scope, headers=headers), new_receive, send)


app = FastAPI(title="MiniCode server")
app.add_middleware(GzipRequestMiddleware)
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
            "vision": bool(getattr(backend, "vision", False)), "max_images": int(CFG.get("max_images", 4)),
            "audio": bool(getattr(backend, "audio", False)), "max_audios": int(CFG.get("max_audios", 2)),
            "max_audio_seconds": int(CFG.get("max_audio_seconds", 120)),
            "model_capabilities": list(getattr(backend, "capabilities", []) or []),
            "image_tokens": int(getattr(backend, "image_tokens", 1100) or 1100),
            "whisper_model": CFG.get("whisper_model", "small"),
            "gzip_requests": True, "streaming": True,
            "status": status,
            "usage_today": {"tokens": status["tokens_today"], "requests": status["requests_today"]},
            "agents": {a: effective_tools(a, st) for a in AGENTS},
            "tools": {t: TOOLS[t]["desc"] for t in TOOLS}}


def _ndjson(ev):
    return json.dumps(ev, ensure_ascii=False) + "\n"


def chat_events(req, c, lim, st):
    """Генератор событий одного запроса к модели (usage.acquire уже сделан снаружи, release - здесь).
    События: accepted, start, gen_start, tok, ping (раз в секунду, чтобы клиент видел, что сервер жив,
    а мы замечали, что клиент ушёл), done, error. Если клиент отключился (Esc, /now), генератор закрывают,
    и генерация модели обрывается."""
    name = c["name"]
    tokens, est_prompt, n_seen = 0, 0, 0
    ctl = StreamCtl()
    try:
        yield {"t": "accepted"}
        tools = effective_tools(req.agent, st)
        mem_text = memory.render(name) if req.agent == "main" and st.get("memory", True) else ""
        vision = bool(getattr(backend, "vision", False))
        audio = bool(getattr(backend, "audio", False))
        msgs = to_model_messages(build_system_prompt(req.agent, tools, req.env, mem_text), req.messages,
                                 vision, int(CFG.get("max_images", 4)), audio, int(CFG.get("max_audios", 2)))
        ctx = int(CFG.get("max_context_tokens", 8192))
        max_new = min(req.max_new_tokens or CFG.get("default_max_new_tokens", 1024), lim["max_new_tokens"])
        budget = ctx - max_new - int(ctx * 0.03)  # 3% запаса на погрешность оценки токенов
        msgs = fit_context(backend, msgs, budget)
        est_prompt = backend.count(msgs)
        events: "queue.Queue" = queue.Queue()
        temp = float(st["temperature"])

        def worker():
            try:
                with model_lock:  # модель одна: запросы идут по очереди
                    if ctl.stop.is_set():
                        return
                    events.put({"t": "gen_start"})
                    for ev in backend.stream(msgs, max_new, temp, ctl):
                        events.put(ev)
            except Exception as e:
                if not ctl.stop.is_set():
                    events.put({"t": "error", "detail": f"{type(e).__name__}: {e}"})
            finally:
                events.put(None)

        threading.Thread(target=worker, daemon=True).start()
        yield {"t": "start", "model": backend.name, "prompt_est": est_prompt, "context_limit": ctx}
        t0, final = time.time(), None
        while True:
            try:
                ev = events.get(timeout=1.0)
            except queue.Empty:
                yield {"t": "ping"}
                continue
            if ev is None:
                break
            if ev["t"] == "tok":
                n_seen = ev["n"]
                yield ev
            elif ev["t"] == "gen_start":
                yield ev
            elif ev["t"] == "error":
                raise RuntimeError(ev["detail"])
            elif ev["t"] == "done":
                final = ev
        if final is None:
            raise RuntimeError("the model returned nothing")
        p_tok, c_tok, gen_s = final["p_tok"], final["c_tok"], float(final.get("gen_s") or 0.0)
        tokens = p_tok + c_tok
        raw, visible, calls, err = parse_output(final["text"], tools, final["truncated"])
        with usage.lock:
            today = usage.today(name)["tokens"] + tokens
        tps = c_tok / gen_s if gen_s > 0.05 else 0.0
        # Ollama при совпадении префикса с кэшем может считать в prompt_eval_count только НОВЫЕ токены:
        # тогда заполненность контекста берём из оценки, а не из этого заниженного числа
        ctx_used = p_tok if p_tok >= 0.55 * est_prompt else est_prompt
        print(f"[{name}/{req.agent}] {p_tok}+{c_tok} tok, {time.time() - t0:.1f}s, {tps:.1f} tok/s, ctx~{ctx_used}/{ctx}, "
              f"call={calls[0]['name'] if calls else '-'}{' ERR' if err else ''}{' TRUNC' if final['truncated'] else ''}")
        yield {"t": "done", "text": raw, "content": visible, "tool_calls": calls, "error": err,
               "truncated": final["truncated"],
               "usage": {"prompt_tokens": p_tok, "completion_tokens": c_tok,
                         "tokens_today": today, "tokens_per_day": lim["tokens_per_day"],
                         "context_limit": ctx, "ctx_used": ctx_used, "cpt": round(getattr(backend, "cpt", 2.5), 3),
                         "gen_tokens": c_tok, "gen_seconds": round(gen_s, 2), "tokens_per_second": round(tps, 1),
                         "prompt_seconds": round(float(final.get("prompt_s") or 0.0), 2), "model": backend.name}}
    except GeneratorExit:
        tokens = est_prompt + n_seen  # клиент ушёл: учитываем то, что успели посчитать
        raise
    except Exception as e:
        yield {"t": "error", "status": 500, "detail": f"Generation failed: {e}"}
    finally:
        ctl.abort()  # если модель ещё считает (клиент отключился) - прекратить; иначе ничего не делает
        usage.release(name, tokens)


@app.post("/v1/chat/stream")
def chat_stream(req: ChatReq, authorization: str = Header(None)):
    """Тот же запрос, что /v1/chat, но ответ идёт построчным JSON (NDJSON): прогресс генерации и итог."""
    c, lim, st = authenticate(authorization)
    if req.agent not in AGENTS:
        raise HTTPException(400, f"Unknown agent '{req.agent}'")
    usage.acquire(c["name"], lim)
    gen = chat_events(req, c, lim, st)
    first = next(gen)  # «заводим» генератор: с этого момента его finally гарантированно освободит лимит

    def body():
        try:
            yield _ndjson(first)
            for ev in gen:
                yield _ndjson(ev)
        finally:
            gen.close()

    return StreamingResponse(body(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/v1/chat")
def chat(req: ChatReq, authorization: str = Header(None)):
    """Совместимость со старыми клиентами: без стриминга, один JSON в конце."""
    c, lim, st = authenticate(authorization)
    if req.agent not in AGENTS:
        raise HTTPException(400, f"Unknown agent '{req.agent}'")
    usage.acquire(c["name"], lim)
    gen = chat_events(req, c, lim, st)
    result = None
    try:
        for ev in gen:
            if ev["t"] == "error":
                raise HTTPException(ev.get("status", 500), ev["detail"])
            if ev["t"] == "done":
                result = ev
    finally:
        gen.close()
    if result is None:
        raise HTTPException(500, "Generation failed")
    return {k: v for k, v in result.items() if k != "t"}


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
