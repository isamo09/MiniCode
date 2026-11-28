#!/usr/bin/env python3
"""
MiniCode client - консольный интерфейс (аналог Claude Code).

Подключается к серверу по IP, гоняет цикл «модель -> инструмент -> результат -> модель»
и выполняет инструменты ЛОКАЛЬНО (файлы и команды на этой машине).
"""
import argparse
import difflib
import html
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import Counter
from pathlib import Path

try:
    import readline  # noqa: F401  (история ввода стрелками на Linux/macOS)
except ImportError:
    pass

import requests
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.padding import Padding
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

console = Console()
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".mypy_cache"}
MAX_OUT = 8000


class ToolError(Exception):
    pass


class ApiError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Работа с сервером
# --------------------------------------------------------------------------- #
class Api:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {key}"

    @staticmethod
    def _detail(r):
        try:
            return r.json().get("detail", r.text)
        except Exception:
            return r.text

    def info(self):
        r = self.s.get(f"{self.url}/v1/info", timeout=15)
        if r.status_code != 200:
            raise ApiError(f"{r.status_code}: {self._detail(r)}")
        return r.json()

    def chat(self, agent, messages, env):
        for attempt in range(6):
            try:
                r = self.s.post(f"{self.url}/v1/chat", timeout=900,
                                json={"agent": agent, "messages": messages, "env": env})
            except requests.RequestException as e:
                raise ApiError(f"connection error: {e}")
            if r.status_code == 429 and "Retry-After" in r.headers and attempt < 5:
                wait = int(r.headers["Retry-After"])
                console.print(f"[yellow]server busy ({escape(str(self._detail(r)))}), retry in {wait}s[/]")
                time.sleep(wait)
                continue
            if r.status_code != 200:
                raise ApiError(f"{r.status_code}: {self._detail(r)}")
            return r.json()
        raise ApiError("too many retries")


# --------------------------------------------------------------------------- #
# Локальные инструменты
# --------------------------------------------------------------------------- #
def truncate(s, n=MAX_OUT):
    if len(s) <= n:
        return s
    h = n * 2 // 3
    return s[:h] + f"\n... [{len(s) - n} chars truncated] ...\n" + s[-(n - h):]


def glob_rx(pat):
    """glob -> regex: ** (любая глубина), * ?, {a,b}; без учёта регистра."""
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
            continue
        if pat.startswith("**", i):
            out += ".*"
            i += 2
            continue
        c = pat[i]
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "{" and "}" in pat[i:]:
            j = pat.index("}", i)
            out += "(?:" + "|".join(re.escape(x) for x in pat[i + 1:j].split(",")) + ")"
            i = j
        else:
            out += re.escape(c)
        i += 1
    return re.compile("^" + out + "$", re.I)


def glob_ok(rx, pat, rel):
    """Паттерн без '/' сравнивается с именем, с '/' - с относительным путём."""
    return bool(rx.match(rel if "/" in pat else rel.rsplit("/", 1)[-1]))


def truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "y", "on")


def aslist(v):
    return v if isinstance(v, list) else [v]


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024


def html_to_text(h):
    h = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h[1-6]|section|article)>", "\n", h)
    h = html.unescape(re.sub(r"(?s)<[^>]+>", "", h))
    h = re.sub(r"[ \t\r\f\v]+", " ", h)
    return re.sub(r"\n\s*\n+", "\n\n", h).strip()


def kill_tree(p):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


class BgProc:
    """Фоновая команда: вывод копится в буфере, читается через command_output."""

    def __init__(self, cmd, cwd):
        self.p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                  bufsize=1, start_new_session=(os.name != "nt"))
        self.buf, self.pos, self.lock = [], 0, threading.Lock()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.p.stdout:
            with self.lock:
                self.buf.append(line)

    def read_new(self):
        with self.lock:
            s = "".join(self.buf[self.pos:])
            self.pos = len(self.buf)
            return s


class Executor:
    def __init__(self, root: Path, auto=False, unsafe=False):
        self.root, self.auto, self.unsafe = root, auto, unsafe
        self.always = set()
        self.bg, self.bg_seq, self.todos = {}, 0, []
        self.depth = 0  # для отступов в выводе субагентов
        self.spawn = None  # callback для spawn_agent

    # ---- вывод/подтверждения
    def out(self, r):
        console.print(Padding(r, (0, 0, 0, self.depth * 2)))

    def ask(self, kind, preview=None):
        if self.auto or kind in self.always:
            return True
        if preview is not None:
            self.out(preview)
        ans = console.input(f"[yellow]Allow {kind}? [y]es / [n]o / [a]lways: [/]").strip().lower()
        if ans in ("a", "always"):
            self.always.add(kind)
            return True
        return ans in ("y", "yes", "")

    def resolve(self, p):
        path = (self.root / (p or ".")).resolve()
        if not self.unsafe and not path.is_relative_to(self.root):
            raise ToolError(f"Path '{p}' is outside the working directory.")
        return path

    @staticmethod
    def _read(path):
        if not path.is_file():
            raise ToolError(f"File not found: {path.name}")
        raw = path.read_bytes().decode("utf-8", errors="replace")
        return raw.replace("\r\n", "\n"), "\r\n" in raw

    @staticmethod
    def _write(path, text, crlf=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode("utf-8"))

    # ---- диспетчер
    def run(self, name, a):
        try:
            if name != "multi_edit":
                a = {k: (v[-1] if isinstance(v, list) else v) for k, v in a.items()}
            fn = getattr(self, f"t_{name}", None)
            if not fn:
                raise ToolError(f"Unknown tool {name}")
            return fn(a)
        except ToolError as e:
            return f"ERROR: {e}"
        except Exception as e:
            return f"ERROR: {type(e).__name__}: {e}"

    # ---- инструменты
    def t_read_file(self, a):
        text, _ = self._read(self.resolve(a["path"]))
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()  # хвостовой перевод строки - не отдельная строка
        off = max(1, int(a.get("offset") or 1))
        lim = int(a.get("limit") or 2000)
        chunk = lines[off - 1: off - 1 + lim]
        res = "\n".join(f"{i:>5}\t{l}" for i, l in enumerate(chunk, off))
        if off - 1 + lim < len(lines):
            res += f"\n... [{len(lines)} lines total, use offset/limit to read more]"
        return truncate(res or "(empty file)", 20000)

    def t_write_file(self, a):
        path = self.resolve(a["path"])
        existed = path.exists()
        content = a["content"]
        prev = Text(f"\n{'Overwrite' if existed else 'Create'} {a['path']} ({len(content.splitlines())} lines)", "bold")
        if not self.ask("write_file", prev):
            return "User denied this action."
        _, crlf = self._read(path) if existed else ("", False)
        self._write(path, content, crlf)
        return f"{'Overwrote' if existed else 'Created'} {a['path']} ({len(content.splitlines())} lines)."

    def t_edit_file(self, a):
        path = self.resolve(a["path"])
        text, crlf = self._read(path)
        old, new = a["old_string"], a["new_string"]
        n = text.count(old)
        if not old:
            raise ToolError("old_string is empty.")
        if n == 0:
            raise ToolError("old_string not found. Re-read the file and copy the text exactly (whitespace matters).")
        replace_all = str(a.get("replace_all", "")).lower() == "true"
        if n > 1 and not replace_all:
            raise ToolError(f"old_string occurs {n} times. Add more surrounding context or set replace_all=true.")
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        diff = "".join(difflib.unified_diff(text.splitlines(True), updated.splitlines(True),
                                            f"a/{a['path']}", f"b/{a['path']}", n=2))
        if not self.ask("edit_file", Syntax(diff, "diff", theme="ansi_dark")):
            return "User denied this action."
        self._write(path, updated, crlf)
        return f"Edited {a['path']} ({n if replace_all else 1} replacement(s))."

    def show(self, p):
        try:
            return p.relative_to(self.root).as_posix()
        except ValueError:
            return str(p)

    def iter_entries(self, base, hidden=False):
        """Рекурсивный обход: (путь, это_папка). Скрытые и служебные папки пропускаются."""
        for dp, dns, fns in os.walk(base):
            if not hidden:
                dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".")]
            dns.sort()
            for d in dns:
                yield Path(dp) / d, True
            for f in sorted(fns):
                if hidden or not f.startswith("."):
                    yield Path(dp) / f, False

    def t_list_dir(self, a):
        path = self.resolve(a.get("path") or ".")
        if not path.is_dir():
            raise ToolError("Not a directory.")
        depth = max(1, min(int(a.get("depth") or 1), 5))
        lines = []

        def walk(d, level):
            try:
                items = sorted(d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for p in items:
                if len(lines) >= 300:
                    return
                isdir = p.is_dir()
                size = p.stat().st_size if p.exists() else 0
                lines.append("  " * (level - 1) + (p.name + "/" if isdir else f"{p.name}  ({human(size)})"))
                if isdir and level < depth and not p.is_symlink() and p.name not in SKIP_DIRS:
                    walk(p, level + 1)

        walk(path, 1)
        if len(lines) >= 300:
            lines.append("... [truncated at 300 entries]")
        return "\n".join(lines) or "(empty directory)"

    def t_glob(self, a):
        base = self.resolve(a.get("path") or ".")
        if not base.is_dir():
            raise ToolError("Not a directory.")
        pat, typ = a["pattern"], (a.get("type") or "any").lower()
        rx, res = glob_rx(pat), []
        for p, isdir in self.iter_entries(base, truthy(a.get("hidden"))):
            if (typ == "file" and isdir) or (typ in ("dir", "folder") and not isdir):
                continue
            rel = p.relative_to(base).as_posix()
            if glob_ok(rx, pat, rel):
                res.append(rel + ("/" if isdir else ""))
                if len(res) >= 200:
                    res.append("... [limit 200, narrow the pattern]")
                    break
        return "\n".join(res) or "No matches."

    def t_search(self, a):
        where = (a.get("where") or "content").strip().lower()
        if where not in ("content", "names", "all"):
            raise ToolError("where must be: content | names | all")
        pat = a["pattern"]
        try:
            rx = re.compile(re.escape(pat) if str(a.get("regex", "true")).lower() == "false" else pat,
                            re.I if truthy(a.get("ignore_case")) else 0)
        except re.error as e:
            raise ToolError(f"Bad regex: {e}")
        base = self.resolve(a.get("path") or ".")
        ctx = max(0, min(int(a.get("context") or 0), 5))
        limit = max(1, min(int(a.get("max_results") or 100), 500))
        inc, exc = a.get("include"), a.get("exclude")
        inc_rx, exc_rx = (glob_rx(inc) if inc else None), (glob_rx(exc) if exc else None)
        entries = [(base, False)] if base.is_file() else self.iter_entries(base, truthy(a.get("hidden")))
        res, n = [], 0
        for p, isdir in entries:
            rel_b = p.name if base.is_file() else p.relative_to(base).as_posix()
            if exc_rx and (glob_ok(exc_rx, exc, rel_b) if "/" in exc
                           else any(exc_rx.match(part) for part in rel_b.split("/"))):
                continue  # exclude без '/' работает на любой уровень пути (в т.ч. содержимое папки)
            if inc_rx and (isdir or not glob_ok(inc_rx, inc, rel_b)):
                continue
            shown = self.show(p)
            if where in ("names", "all") and rx.search(p.name):
                res.append(f"[name] {shown}{'/' if isdir else ''}")
                n += 1
            if where in ("content", "all") and not isdir:
                try:
                    if p.stat().st_size > 2_000_000:
                        continue
                    data = p.read_bytes()
                except OSError:
                    continue
                if b"\0" in data[:2048]:
                    continue
                lines = data.decode("utf-8", "replace").splitlines()
                hits = [i for i, l in enumerate(lines) if rx.search(l)]
                hitset, upto = set(hits), -1
                for i in hits:
                    lo, hi = max(i - ctx, upto + 1), min(i + ctx, len(lines) - 1)
                    if ctx and upto >= 0 and lo > upto + 1:
                        res.append("--")
                    for j in range(lo, hi + 1):
                        res.append(f"{shown}{':' if j in hitset else '-'}{j + 1}: {lines[j].rstrip()[:200]}")
                    upto = max(upto, hi)
                    n += 1
                    if n >= limit:
                        break
            if n >= limit:
                break
        if not res:
            return "No matches."
        head = f"{n} match(es)" + (" - limit reached, narrow the search (path/include/exclude)" if n >= limit else "")
        return truncate(head + "\n" + "\n".join(res), 12000)

    def t_multi_edit(self, a):
        path = self.resolve(a["path"])
        text, crlf = self._read(path)
        olds, news = aslist(a["old_string"]), aslist(a["new_string"])
        if len(olds) != len(news):
            raise ToolError("old_string and new_string must be repeated the same number of times.")
        updated = text
        for k, (o, n) in enumerate(zip(olds, news), 1):
            if not o:
                raise ToolError(f"edit #{k}: old_string is empty.")
            c = updated.count(o)
            if c == 0:
                raise ToolError(f"edit #{k}: old_string not found (nothing was changed).")
            if c > 1:
                raise ToolError(f"edit #{k}: old_string occurs {c} times, add context (nothing was changed).")
            updated = updated.replace(o, n, 1)
        diff = "".join(difflib.unified_diff(text.splitlines(True), updated.splitlines(True),
                                            f"a/{a['path']}", f"b/{a['path']}", n=2))
        if not self.ask("edit_file", Syntax(diff, "diff", theme="ansi_dark")):
            return "User denied this action."
        self._write(path, updated, crlf)
        return f"Edited {a['path']} ({len(olds)} replacements)."

    def t_delete_path(self, a):
        path = self.resolve(a["path"])
        if not path.exists() and not path.is_symlink():
            raise ToolError("Path not found.")
        if path == self.root or path in self.root.parents:
            raise ToolError("Refusing to delete the working directory or its parents.")
        isdir = path.is_dir() and not path.is_symlink()
        desc = (f"Delete DIRECTORY {self.show(path)} with {sum(len(f) for _, _, f in os.walk(path))} file(s)"
                if isdir else f"Delete file {self.show(path)}")
        if not self.ask("delete_path", Text("\n" + desc, "bold red")):
            return "User denied this action."
        shutil.rmtree(path) if isdir else path.unlink()
        return f"Deleted {self.show(path)}."

    def t_move_path(self, a):
        src, dst = self.resolve(a["source"]), self.resolve(a["destination"])
        if not src.exists():
            raise ToolError("Source not found.")
        if dst.exists():
            raise ToolError("Destination already exists.")
        if not self.ask("move_path", Text(f"\nMove {self.show(src)} -> {self.show(dst)}", "bold")):
            return "User denied this action."
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return f"Moved {self.show(src)} -> {self.show(dst)}."

    def t_make_dir(self, a):
        path = self.resolve(a["path"])
        path.mkdir(parents=True, exist_ok=True)
        return f"Directory ready: {self.show(path)}"

    def t_run_command(self, a):
        cmd, bg = a["command"], truthy(a.get("background"))
        timeout = max(1, min(int(a.get("timeout") or 60), 600))
        if not self.ask("run_command", Text(f"\n$ {cmd}" + ("   (background)" if bg else ""), "bold")):
            return "User denied this action."
        if bg:
            self.bg_seq += 1
            jid = str(self.bg_seq)
            self.bg[jid] = BgProc(cmd, self.root)
            return f"Started background command id={jid}. Use command_output to read it and kill_command to stop it."
        p = subprocess.Popen(cmd, shell=True, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                             start_new_session=(os.name != "nt"))
        try:
            out, _ = p.communicate(timeout=timeout)
            return truncate((out.strip() or "(no output)") + f"\n[exit code {p.returncode}]")
        except subprocess.TimeoutExpired:
            kill_tree(p)
            try:
                out, _ = p.communicate(timeout=5)
            except Exception:
                out = ""
            return truncate(f"{out}\n[TIMEOUT after {timeout}s - command killed. "
                            f"For long-running processes use background=true]")
        except KeyboardInterrupt:
            kill_tree(p)
            raise

    def _job(self, a):
        j = self.bg.get(str(a["id"]).strip())
        if not j:
            raise ToolError(f"No background command with id {a['id']}. Known ids: {', '.join(self.bg) or 'none'}")
        return j

    def t_command_output(self, a):
        j = self._job(a)
        new, rc = j.read_new(), j.p.poll()
        return truncate((new or "(no new output)") + f"\n[status: {'running' if rc is None else f'exited with code {rc}'}]")

    def t_kill_command(self, a):
        j = self._job(a)
        if j.p.poll() is None:
            kill_tree(j.p)
            return "Background command killed."
        return f"Already exited with code {j.p.returncode}."

    def cleanup(self):
        for j in self.bg.values():
            if j.p.poll() is None:
                kill_tree(j.p)

    def t_web_fetch(self, a):
        url = a["url"].strip()
        if not re.match(r"^https?://", url):
            raise ToolError("URL must start with http:// or https://")
        if not self.ask("web", Text(f"\nFetch {url}", "bold")):
            return "User denied this action."
        r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 MiniCode"})
        ctype = r.headers.get("content-type", "")
        if ctype and not any(x in ctype for x in ("text", "json", "xml", "javascript")):
            raise ToolError(f"Unsupported content type: {ctype}")
        body = html_to_text(r.text) if "html" in ctype else r.text
        mx = max(500, min(int(a.get("max_chars") or 6000), 20000))
        return f"[HTTP {r.status_code}]\n" + truncate(body, mx)

    def t_web_search(self, a):
        q = a["query"].strip()
        if not self.ask("web", Text(f"\nWeb search: {q}", "bold")):
            return "User denied this action."
        r = requests.post("https://html.duckduckgo.com/html/", data={"q": q}, timeout=20,
                          headers={"User-Agent": "Mozilla/5.0 MiniCode"})
        links = re.findall(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S)
        snips = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', r.text, re.S)
        out = []
        for k, (href, title) in enumerate(links[:max(1, min(int(a.get("max_results") or 5), 10))]):
            m = re.search(r"uddg=([^&]+)", href)
            url = urllib.parse.unquote(m.group(1)) if m else href
            snip = html_to_text(snips[k]) if k < len(snips) else ""
            out.append(f"{k + 1}. {html_to_text(title)}\n   {url}\n   {snip}")
        if not out:
            raise ToolError("No results (the search engine may have blocked the request). Try web_fetch on a known URL.")
        return "\n".join(out)

    def show_todos(self):
        icons = {"done": ("☑", "green"), "doing": ("◐", "yellow"), "todo": ("☐", "")}
        for st, t in self.todos:
            self.out(Text(f"  {icons[st][0]} {t}", icons[st][1]))

    def t_todo_write(self, a):
        todos = []
        for line in a["todos"].splitlines():
            m = re.match(r"^\s*(?:[-*]\s*)?(?:\[([ xX~>])\]\s*)?(?:\d+[.)]\s*)?(.*)$", line)
            mark, text = (m.group(1) or " "), m.group(2).strip()
            if text:
                todos.append(("done" if mark in "xX" else "doing" if mark in "~>" else "todo", text))
        self.todos = todos
        self.show_todos()
        c = {k: sum(1 for s, _ in todos if s == k) for k in ("done", "doing", "todo")}
        return f"Todo list updated: {c['done']} done, {c['doing']} in progress, {c['todo']} pending."

    def t_ask_user(self, a):
        self.out(Text("? " + a["question"], "bold magenta"))
        try:
            ans = console.input("[magenta]answer> [/]").strip()
        except EOFError:
            ans = ""
        return f"User answered: {ans}" if ans else "User gave no answer."

    def t_spawn_agent(self, a):
        return self.spawn(a["agent"], a["task"])


# --------------------------------------------------------------------------- #
# Агент: цикл и субагенты
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, api, info, root, auto, unsafe):
        self.api, self.info = api, info
        self.ex = Executor(root, auto, unsafe)
        self.ex.spawn = self.spawn
        self.messages = []
        self.last_usage = None
        self.stats = {"calls": 0, "prompt": 0, "completion": 0, "tools": Counter(), "start": time.time()}
        self.env = {"working_directory": str(root), "os": platform.platform(),
                    "shell": os.environ.get("COMSPEC") or os.environ.get("SHELL", "sh"),
                    "date": time.strftime("%Y-%m-%d")}

    @staticmethod
    def slim(messages, keep=6, limit=600):
        """Старые результаты инструментов урезаются, чтобы не забивать маленький контекст модели."""
        out = []
        for i, m in enumerate(messages):
            if m["role"] == "tool" and i < len(messages) - keep and len(m["content"]) > limit:
                m = {**m, "content": m["content"][:limit] + f"\n... [{len(m['content']) - limit} chars of old output omitted]"}
            out.append(m)
        return out

    def say(self, text, final):
        if not text:
            return
        if self.ex.depth:
            self.ex.out(Text(text, "dim"))
        elif final:
            console.print(Markdown(text))
        else:
            console.print(Text(text))

    def spawn(self, agent, task):
        if agent not in ("planner", "editor", "explorer") or agent not in self.info["agents"]:
            raise ToolError(f"Unknown agent '{agent}'. Use planner, editor or explorer.")
        self.ex.out(Text(f"┌ sub-agent [{agent}] (separate context)", "magenta"))
        self.ex.depth += 1
        try:
            return self.loop(agent, [{"role": "user", "content": task}],
                             self.info["settings"]["subagent_max_steps"])
        finally:
            self.ex.depth -= 1

    def loop(self, agent, messages, max_steps):
        seen = []
        for _ in range(max_steps):
            with console.status(f"[dim]{agent} thinking...[/]"):
                r = self.api.chat(agent, self.slim(messages), self.env)
            self.last_usage = u = r.get("usage") or {}
            self.stats["calls"] += 1
            self.stats["prompt"] += u.get("prompt_tokens", 0)
            self.stats["completion"] += u.get("completion_tokens", 0)
            messages.append({"role": "assistant", "content": r["text"]})
            calls = r["tool_calls"]
            self.say(r["content"], final=not calls and not r["error"])
            if r["error"]:
                messages.append({"role": "tool", "name": "system", "content": r["error"]})
                self.ex.out(Text(f"! {r['error']}", "red"))
                continue
            if not calls:
                return r["content"] or "(empty answer)"
            call = calls[0]
            name, args = call["name"], call["arguments"]
            sig = (name, json.dumps(args, sort_keys=True))
            self.stats["tools"][name] += 1
            summary = escape(str(next(iter(args.values()), ""))[:80].replace("\n", " ")) if args else ""
            self.ex.out(f"[bold cyan]●[/] [bold]{name}[/]([dim]{summary}[/])")
            if seen.count(sig) >= 2:
                result = "ERROR: you already made this exact call twice. Try a different approach or finish."
            else:
                result = self.ex.run(name, args)
            seen.append(sig)
            preview = "\n".join(l[:160] for l in result.splitlines()[:5])
            style = "red" if result.startswith("ERROR") else "dim"
            self.ex.out(Text("  ⎿ " + preview.replace("\n", "\n    "), style))
            messages.append({"role": "tool", "name": name, "content": result})
        return "(stopped: max steps reached)"

    # ---- REPL
    def banner(self):
        i = self.info
        u, lim = i["usage_today"], i["limits"]
        console.print(f"[bold]MiniCode[/] · client [cyan]{i['client']}[/] · model [cyan]{escape(i['model'])}[/]")
        console.print(f"[dim]dir: {self.ex.root}\n"
                      f"tokens today: {u['tokens']}/{lim['tokens_per_day']} · "
                      f"tools: {', '.join(i['agents']['main'])}\n"
                      f"/help for commands · /stats for limits and usage[/]\n")

    def clear(self):
        self.messages.clear()
        self.ex.todos.clear()
        console.print("[dim]context cleared[/]")

    def set_dir(self, arg):
        if not arg:
            console.print(f"working directory: {self.ex.root}\nusage: /cd <path>")
            return
        p = Path(os.path.expanduser(arg))
        p = (p if p.is_absolute() else self.ex.root / p).resolve()
        if not p.is_dir():
            console.print(f"[red]not a directory: {escape(str(p))}[/]")
            return
        self.ex.root = p
        self.env["working_directory"] = str(p)
        self.messages.clear()  # старый контекст относится к другой папке
        self.ex.todos.clear()
        console.print(f"[dim]working directory: {escape(str(p))} (context cleared)[/]")

    def show_stats(self, only_limits=False):
        self.info = self.api.info()
        i, lim, s = self.info, self.info["limits"], self.info["status"]
        cap, used = lim["tokens_per_day"], s["tokens_today"]
        pct = 100 * used / cap if cap else 100
        col = "red" if pct >= 90 else "yellow" if pct >= 70 else "green"
        bar = "█" * round(pct / 5) + "░" * (20 - round(pct / 5))
        rpm_col = "red" if s["requests_last_minute"] >= lim["requests_per_minute"] else "green"
        t = Table(title="Account & limits", show_header=False)
        t.add_row("Client", i["client"])
        t.add_row("Model", escape(i["model"]))
        t.add_row("Tokens today", f"[{col}]{bar}[/] {used:,} / {cap:,} ({pct:.0f}%)")
        t.add_row("Tokens left", f"{max(0, cap - used):,}")
        t.add_row("Requests today", str(s["requests_today"]))
        t.add_row("Requests / last minute", f"[{rpm_col}]{s['requests_last_minute']} / {lim['requests_per_minute']}[/]")
        t.add_row("Active requests", f"{s['active_requests']} / {lim['max_concurrent']}")
        t.add_row("Max new tokens / request", str(lim["max_new_tokens"]))
        t.add_row("Quota resets", f"{s['quota_resets_at']} (server time)")
        console.print(t)
        if only_limits:
            return
        st = i["settings"]
        t = Table(title="Settings", show_header=False)
        t.add_row("Max steps (agent / sub-agent)", f"{st['max_steps']} / {st['subagent_max_steps']}")
        t.add_row("Temperature", str(st["temperature"]))
        t.add_row("Sub-agents", "allowed" if st["allow_subagents"] else "disabled")
        t.add_row("Tools", ", ".join(i["agents"]["main"]))
        console.print(t)
        k = self.stats
        t = Table(title="This session", show_header=False)
        t.add_row("Working directory", escape(str(self.ex.root)))
        t.add_row("Time", f"{(time.time() - k['start']) / 60:.1f} min")
        t.add_row("Model calls", str(k["calls"]))
        t.add_row("Tokens in / out", f"{k['prompt']:,} / {k['completion']:,}")
        t.add_row("Tool calls", ", ".join(f"{n}×{c}" for n, c in k["tools"].most_common()) or "-")
        t.add_row("Context messages", str(len(self.messages)))
        t.add_row("Auto-approve", "ON" if self.ex.auto else "OFF")
        console.print(t)

    HELP = (
        "[bold]Conversation[/]\n"
        "  /clear, clear, /new   clear context, start a new conversation\n"
        "  /cd <path>            change the agent's working directory (clears context)\n"
        "  /pwd                  show the working directory\n"
        "  /exit, exit, quit     quit (Ctrl+D also works, Ctrl+C interrupts the agent)\n"
        "[bold]Information[/]\n"
        "  /stats, /usage        account, limits, settings and this session's statistics\n"
        "  /limits               only the limits and the quota state\n"
        "  /tools                tools available to the agent\n"
        "  /todos                the agent's current task list\n"
        "  /help, help, ?        this help\n"
        "[bold]Agent control[/]\n"
        "  /plan <task>          planner sub-agent in a separate context\n"
        "  /auto                 toggle auto-approve of writes/commands\n"
        "[dim]Anything else you type is a task for the agent.[/]")

    def command(self, line):
        cmd, _, arg = line.partition(" ")
        cmd, arg = cmd.lower(), arg.strip()
        if cmd in ("/exit", "/quit", "/q"):
            return False
        if cmd in ("/help", "/h", "/?"):
            console.print(self.HELP)
        elif cmd in ("/clear", "/new", "/reset"):
            self.clear()
        elif cmd == "/cd":
            self.set_dir(arg.strip("\"'"))
        elif cmd == "/pwd":
            console.print(str(self.ex.root))
        elif cmd == "/auto":
            self.ex.auto = not self.ex.auto
            console.print(f"auto-approve: {'ON' if self.ex.auto else 'OFF'}")
        elif cmd in ("/stats", "/usage", "/info"):
            self.show_stats()
        elif cmd == "/limits":
            self.show_stats(only_limits=True)
        elif cmd == "/tools":
            for t in self.info["agents"]["main"]:
                console.print(f"[cyan]{t}[/] - {escape(self.info['tools'][t].split('. ')[0].rstrip('.'))}")
        elif cmd == "/todos":
            if self.ex.todos:
                self.ex.show_todos()
            else:
                console.print("[dim]task list is empty[/]")
        elif cmd == "/plan":
            if not arg:
                console.print("usage: /plan <task>")
            else:
                plan = self.spawn("planner", arg)
                console.print(Markdown(plan))
                if console.input("[yellow]Execute this plan with the main agent? [y/N]: [/]").lower() == "y":
                    self.turn(f"Execute this plan:\n{plan}\n\nOriginal task: {arg}")
        else:
            console.print("unknown command, /help")
        return True

    def turn(self, text):
        self.messages.append({"role": "user", "content": text})
        try:
            self.loop("main", self.messages, self.info["settings"]["max_steps"])
            u = self.last_usage
            if u and "tokens_today" in u:
                console.print(f"[dim]tokens today: {u['tokens_today']}/{u['tokens_per_day']}  (/stats for details)[/]")
        except KeyboardInterrupt:
            console.print("\n[yellow]interrupted[/]")
            if self.messages[-1]["role"] == "assistant":
                self.messages.append({"role": "tool", "name": "system", "content": "Interrupted by user."})
        except ApiError as e:
            console.print(f"[red]server error: {escape(str(e))}[/]")
            if self.messages[-1]["role"] == "user":
                self.messages.pop()

    def repl(self):
        self.banner()
        while True:
            try:
                line = console.input(f"[bold green]{escape(self.ex.root.name or '/')}> [/]").strip()
            except (EOFError, KeyboardInterrupt):
                console.print()
                break
            low = line.lower()
            if not line:
                continue
            if low in ("exit", "quit", "q", ":q"):
                break
            if low in ("clear", "cls"):
                self.clear()
                continue
            if low in ("help", "?", "h"):
                console.print(self.HELP)
                continue
            if line.startswith("/"):
                try:
                    if not self.command(line):
                        break
                except (ApiError, ToolError) as e:
                    console.print(f"[red]{escape(str(e))}[/]")
                except KeyboardInterrupt:
                    console.print("\n[yellow]interrupted[/]")
            else:
                self.turn(line)
            console.print()


def main():
    ap = argparse.ArgumentParser(description="MiniCode client")
    ap.add_argument("--server", help="http://IP:PORT")
    ap.add_argument("--key", help="API key")
    ap.add_argument("--config", default=str(Path(__file__).with_name("client_config.json")))
    ap.add_argument("--dir", default=".", help="working directory the agent may touch")
    ap.add_argument("--auto", action="store_true", help="approve writes/commands automatically")
    ap.add_argument("--unsafe", action="store_true", help="allow file access outside --dir")
    a = ap.parse_args()

    cfg = {}
    if Path(a.config).exists():
        cfg = json.loads(Path(a.config).read_text("utf-8"))
    url = a.server or os.environ.get("MINICODE_SERVER") or cfg.get("server_url")
    key = a.key or os.environ.get("MINICODE_KEY") or cfg.get("api_key")
    if not url or not key:
        sys.exit("Need server URL and API key (client_config.json, --server/--key or env MINICODE_SERVER/MINICODE_KEY)")

    if not Path(a.dir).expanduser().is_dir():
        sys.exit(f"--dir: not a directory: {a.dir}")
    api = Api(url, key)
    try:
        info = api.info()
    except (ApiError, requests.RequestException) as e:
        sys.exit(f"Cannot connect to {url}: {e}")
    app = App(api, info, Path(a.dir).expanduser().resolve(), a.auto, a.unsafe)
    try:
        app.repl()
    finally:
        app.ex.cleanup()  # убить фоновые команды


if __name__ == "__main__":
    main()
