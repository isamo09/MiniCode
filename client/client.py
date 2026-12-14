#!/usr/bin/env python3
"""
MiniCode client - консольный интерфейс (аналог Claude Code).

Подключается к серверу по IP, гоняет цикл «модель -> инструмент -> результат -> модель»
и выполняет инструменты ЛОКАЛЬНО (файлы и команды на этой машине).

Интерфейс (нужен prompt_toolkit, без него работает простой режим):
  * агент работает в фоновом потоке, поле ввода доступно всегда;
  * сообщения, набранные во время работы, встают в очередь (↑ - вернуть в строку для правки);
  * подсказки при вводе «/», мышь (кнопки в нижней панели, клик по пункту меню и по очереди);
  * каждый ответ открывается строкой с датой и временем начала.
"""
import argparse
import base64
import contextlib
import gzip
import difflib
import fnmatch
import html
import io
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
from datetime import datetime
from pathlib import Path

import requests
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.padding import Padding
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import get_app
    from prompt_toolkit.completion import Completer, Completion, PathCompleter
    from prompt_toolkit.document import Document
    from prompt_toolkit.filters import Condition, has_completions
    from prompt_toolkit.history import FileHistory, InMemoryHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.lexers import Lexer
    from prompt_toolkit.patch_stdout import patch_stdout
    from prompt_toolkit.shortcuts import CompleteStyle
    from prompt_toolkit.styles import Style
    HAVE_PT = True
except ImportError:  # без prompt_toolkit остаётся простой режим
    HAVE_PT = False
    Completer = object
    Lexer = object

try:
    import fileutil
    import media
    import paste
    import webkit
except ImportError as e:  # модули лежат рядом с client.py
    sys.exit(f"Не найден модуль клиента ({e}). Файлы webkit.py, media.py, fileutil.py, paste.py должны лежать рядом с client.py.")

console = Console(force_terminal=True if sys.stdout.isatty() else None)
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".mypy_cache"}
MAX_OUT = 8000
# Лимиты на вывод инструментов (символы). Подстраиваются под окно модели (set_limits): при 250k токенов
# можно отдавать модели файлы и вывод команд целиком, а не обрезки по 8000 символов.
LIM = {"out": MAX_OUT, "read": 20000, "search": 12000, "fetch": 20000}
IMAGE_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
             ".webp": "image/webp", ".bmp": "image/bmp"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024


def set_limits(ctx):
    ctx = int(ctx or 0)
    LIM["out"] = max(MAX_OUT, min(40000, int(ctx * 0.10)))
    LIM["read"] = max(20000, min(80000, int(ctx * 0.20)))
    LIM["search"] = max(12000, LIM["out"])
    LIM["fetch"] = max(20000, min(40000, int(ctx * 0.10)))
PROJECT_DIR = ".MiniCode"  # скрытая папка проекта: настройки, контекст, разрешения, память
MAX_BAD = 5  # столько неверных ответов модели подряд - и ход завершается (контекст сохраняется)


class ToolError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, msg, transient=False, retry_after=None):
        super().__init__(msg)
        self.transient, self.retry_after = transient, retry_after


class Cancelled(Exception):
    """Пользователь прервал работу (Esc / Ctrl+C / /stop / /now)."""


def clip(s, n):
    s = str(s)
    return s if len(s) <= n else s[:max(1, n - 1)] + "…"


def fmt_dt(dt):
    return dt.strftime("%d.%m.%Y %H:%M:%S")


def ktok(n):
    """12345 -> 12.3k, 250000 -> 250k (для заполненности контекста)."""
    n = int(n or 0)
    if n < 1000:
        return str(n)
    return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"


def fmt_dur(sec):
    sec = int(sec)
    return f"{sec // 60} мин {sec % 60} с" if sec >= 60 else f"{sec} с"


# --------------------------------------------------------------------------- #
# Команды (для /help и подсказок): имя, подсказка по аргументам, описание
# --------------------------------------------------------------------------- #
COMMANDS = [
    ("/help", "", "список команд и горячих клавиш"),
    ("/stats", "", "аккаунт, лимиты, статистика сессии"),
    ("/limits", "", "только лимиты и квота"),
    ("/tools", "", "инструменты, доступные агенту"),
    ("/todos", "", "список задач агента"),
    ("/plan", "<задача>", "план от субагента-планировщика"),
    ("/auto", "", "автоподтверждение записи/команд вкл/выкл"),
    ("/queue", "", "показать очередь сообщений"),
    ("/now", "[N | текст]", "отправить сейчас: прервать текущий шаг и выполнить"),
    ("/pause", "", "пауза после текущего шага"),
    ("/resume", "", "продолжить после паузы"),
    ("/stop", "", "прервать текущую работу (Esc)"),
    ("/edit", "<N>", "вернуть сообщение из очереди в строку ввода"),
    ("/drop", "<N>", "удалить сообщение из очереди"),
    ("/clearq", "", "очистить очередь"),
    ("/image", "<файл> [вопрос]", "показать модели картинку (если модель видит фото)"),
    ("/paste", "[вопрос]", "отправить картинку, файлы или текст из буфера обмена"),
    ("/audio", "<файл> [вопрос]", "аудио: модель послушает (или речь будет распознана)"),
    ("/video", "<файл> [вопрос]", "видео: кадры и звук"),
    ("/doctor", "", "проверить возможности: ffmpeg, речь, поиск, PDF..."),
    ("/memory", "[project] [add|edit|del]", "долгая память: просмотр и правка заметок"),
    ("/project", "[init]", "состояние проекта (папка .MiniCode)"),
    ("/permissions", "[del N | clear]", "запомненные разрешения проекта"),
    ("/cd", "<путь>", "сменить рабочую папку (контекст очищается)"),
    ("/pwd", "", "показать рабочую папку"),
    ("/clear", "", "очистить контекст, начать новый разговор"),
    ("/mouse", "", "мышь вкл/выкл (выкл - обычное выделение текста)"),
    ("/exit", "", "выйти"),
]
CMD_NAMES = [c[0] for c in COMMANDS]
ARG_CMDS = {"/cd", "/plan", "/edit", "/drop", "/image", "/audio", "/video"}  # без аргумента бессмысленны: Enter добавит пробел
ALIASES = {"/quit": "/exit", "/h": "/help", "/?": "/help", "/usage": "/stats",
           "/info": "/stats", "/new": "/clear", "/reset": "/clear", "/continue": "/resume",
           "/c": "/resume", "/send": "/now", "/rm": "/drop", "/cancel": "/stop", "/mem": "/memory",
           "/perm": "/permissions"}
# выполняются в рабочем потоке по очереди (меняют контекст агента или запускают агента)
DEFERRED = {"/cd", "/clear", "/plan"}


def resolve_cmd(tok):
    t = tok.lower()
    t = ALIASES.get(t, t)
    if t in CMD_NAMES:
        return t
    m = [n for n in CMD_NAMES if n.startswith(t)]
    return m[0] if len(m) == 1 else None


def image_to_b64(data, name="image"):
    """Байты картинки -> (base64, 'ШxВ', размер). Если есть Pillow, большие картинки уменьшаются (модель всё равно
    ужимает их сама, а по сети и в контексте лишние мегабайты не нужны), а gif/bmp переводятся в PNG/JPEG."""
    if len(data) > MAX_IMAGE_BYTES:
        raise ToolError(f"Image is too large ({len(data) // 1024 // 1024} MB, max {MAX_IMAGE_BYTES // 1024 // 1024} MB).")
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image is None:
        if not (data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff"):
            raise ToolError("Only PNG and JPEG images are supported without Pillow (pip install pillow).")
        return base64.b64encode(data).decode(), "?", len(data)
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as e:
        raise ToolError(f"Cannot read '{name}' as an image: {e}")
    size = im.size
    if im.format in ("PNG", "JPEG") and max(size) <= 1568:
        return base64.b64encode(data).decode(), f"{size[0]}x{size[1]}", len(data)
    im.thumbnail((1568, 1568))
    buf = io.BytesIO()
    if im.mode in ("RGBA", "LA", "P"):
        im.convert("RGBA").save(buf, "PNG")
    else:
        im.convert("RGB").save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode(), f"{im.size[0]}x{im.size[1]}", buf.tell()


# --------------------------------------------------------------------------- #
# Работа с сервером
# --------------------------------------------------------------------------- #
class Api:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {key}"
        self.gzip = False  # сервер умеет принимать сжатые запросы (узнаём из /v1/info)

    @staticmethod
    def _detail(r):
        try:
            return r.json().get("detail", r.text)
        except Exception:
            return r.text

    def _fail(self, r):
        ra = r.headers.get("Retry-After")
        retry = int(ra) if ra and ra.isdigit() else None
        # 429 с Retry-After - просто занято; без него - исчерпана дневная квота (повторять бессмысленно)
        transient = r.status_code in (408, 425, 500, 502, 503, 504) or (r.status_code == 429 and retry is not None)
        return ApiError(f"{r.status_code}: {self._detail(r)}", transient, retry)

    def info(self):
        try:
            r = self.s.get(f"{self.url}/v1/info", timeout=15)
        except requests.RequestException as e:
            raise ApiError(f"connection error: {e}", True)
        if r.status_code != 200:
            raise self._fail(r)
        d = r.json()
        self.gzip = bool(d.get("gzip_requests"))
        return d

    def _body(self, payload):
        """JSON-тело запроса; история диалога большая, поэтому тело сжимается, если сервер это умеет."""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdr = {"Content-Type": "application/json"}
        if self.gzip and len(data) > 16384:
            data = gzip.compress(data, 3)
            hdr["Content-Encoding"] = "gzip"
        return data, hdr

    def _req(self, method, path, **kw):
        try:
            r = self.s.request(method, f"{self.url}{path}", timeout=20, **kw)
        except requests.RequestException as e:
            raise ApiError(f"connection error: {e}", True)
        if r.status_code != 200:
            raise self._fail(r)
        return r.json()

    def mem_list(self):
        return self._req("GET", "/v1/memory")["entries"]

    def mem_add(self, text, by="user"):
        return self._req("POST", "/v1/memory", json={"text": text, "by": by})["entry"]

    def mem_update(self, i, text, by="user"):
        return self._req("PUT", f"/v1/memory/{i}", json={"text": text, "by": by})["entry"]

    def mem_delete(self, i):
        return self._req("DELETE", f"/v1/memory/{i}")

    def chat(self, agent, messages, env, cancel=None, on_event=None):
        """Один запрос. Идёт в отдельном потоке, чтобы его можно было прервать (Esc, /now).
        Ответ приходит потоком событий (/v1/chat/stream): on_event(ev) вызывается по мере генерации
        (start, gen_start, tok, ping), последнее событие done несёт результат. При отмене соединение
        закрывается, и сервер прекращает генерацию. Со старым сервером без стриминга - обычный /v1/chat."""
        box = {}
        payload = {"agent": agent, "messages": messages, "env": env}
        body, hdr = self._body(payload)

        def work():
            try:
                r = self.s.post(f"{self.url}/v1/chat/stream", timeout=(10, 1800), stream=True, data=body, headers=hdr)
                box["r"] = r
                if r.status_code == 404:  # старый сервер
                    r.close()
                    r = box["r"] = self.s.post(f"{self.url}/v1/chat", timeout=(10, 900), data=body, headers=hdr)
                    if r.status_code == 200:
                        box["done"] = r.json()
                    else:
                        box["bad"] = r
                    return
                if r.status_code != 200:
                    box["bad"] = r
                    return
                for line in r.iter_lines():
                    if box.get("cancelled"):
                        break  # поток чтения сам выходит и закрывает соединение: сервер остановит модель
                    if not line:
                        continue
                    ev = json.loads(line)
                    t = ev.get("t")
                    if t == "done":
                        box["done"] = {k: v for k, v in ev.items() if k != "t"}
                        break
                    if t == "error":
                        box["err"] = ev
                        break
                    if on_event is not None:
                        on_event(ev)
            except Exception as e:
                if not box.get("cancelled"):
                    box["e"] = e
            finally:
                r = box.get("r")
                if r is not None and not box.get("bad"):
                    try:
                        r.close()
                    except Exception:
                        pass

        th = threading.Thread(target=work, daemon=True)
        th.start()
        while th.is_alive():
            th.join(0.15)
            if cancel is not None and cancel.is_set():
                box["cancelled"] = True
                r = box.get("r")
                if r is not None:  # закрываем в фоне: close() может ждать, пока поток чтения отпустит соединение
                    threading.Thread(target=lambda: r.close(), daemon=True).start()  # сервер увидит обрыв и остановит модель
                raise Cancelled()
        if "e" in box:
            raise ApiError(f"connection error: {box['e']}", True)
        if "bad" in box:
            raise self._fail(box["bad"])
        if "err" in box:
            raise ApiError(str(box["err"].get("detail", "server error")), True)
        if "done" not in box:
            raise ApiError("connection lost while the model was generating", True)
        return box["done"]


# --------------------------------------------------------------------------- #
# Локальные утилиты
# --------------------------------------------------------------------------- #
def truncate(s, n=None):
    n = n or LIM["out"]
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



# --------------------------------------------------------------------------- #
# Проект (.MiniCode), разрешения, память проекта
# --------------------------------------------------------------------------- #
DECLINED = Path.home() / ".minicode" / "declined.json"


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def hide_path(p):
    """На Windows имя с точкой скрытым не делает - ставим атрибут Hidden."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(p), 0x02)
        except Exception:
            pass


def _declined():
    try:
        return set(json.loads(DECLINED.read_text("utf-8")))
    except Exception:
        return set()


def is_declined(root):
    return str(root) in _declined()


def set_declined(root, on):
    d = _declined()
    (d.add if on else d.discard)(str(root))
    try:
        DECLINED.parent.mkdir(parents=True, exist_ok=True)
        DECLINED.write_text(json.dumps(sorted(d), ensure_ascii=False, indent=1), "utf-8")
    except OSError:
        pass


class ServerMemory:
    """Память аккаунта: хранится на сервере, видна во всех проектах."""
    scope = "account"

    def __init__(self, api):
        self.api = api

    def list(self):
        return self.api.mem_list()

    def add(self, text, by="user"):
        return self.api.mem_add(text, by)

    def update(self, i, text, by="user"):
        return self.api.mem_update(i, text, by)

    def delete(self, i):
        return self.api.mem_delete(i)


class LocalMemory:
    """Память проекта: .MiniCode/memory.json."""
    scope = "project"
    MAX_NOTE, MAX_NOTES = 600, 300

    def __init__(self, proj):
        self.p = proj

    def _load(self):
        d = self.p.read("memory.json", {})
        d.setdefault("next", 1)
        d.setdefault("entries", [])
        return d

    def list(self):
        return self._load()["entries"]

    def add(self, text, by="user"):
        text = text.strip()[:self.MAX_NOTE]
        if not text:
            raise ToolError("empty note")
        d = self._load()
        if len(d["entries"]) >= self.MAX_NOTES:
            raise ToolError("project memory is full: delete or merge old notes")
        e = {"id": d["next"], "text": text, "by": by, "created": now_iso(), "updated": now_iso()}
        d["next"] += 1
        d["entries"].append(e)
        self.p.write("memory.json", d)
        return e

    def update(self, i, text, by="user"):
        text = text.strip()[:self.MAX_NOTE]
        if not text:
            raise ToolError("empty note")
        d = self._load()
        for e in d["entries"]:
            if e["id"] == i:
                e.update(text=text, by=by, updated=now_iso())
                self.p.write("memory.json", d)
                return e
        raise ToolError(f"no note with id {i}")

    def delete(self, i):
        d = self._load()
        keep = [e for e in d["entries"] if e["id"] != i]
        if len(keep) == len(d["entries"]):
            raise ToolError(f"no note with id {i}")
        d["entries"] = keep
        self.p.write("memory.json", d)
        return {"deleted": i}


class Project:
    """Папка, которую пользователь разрешил считать проектом. Всё служебное лежит в <папка>/.MiniCode:
    project.json (настройки), permissions.json (запомненные разрешения), context.json (разговор),
    memory.json (память проекта), instructions.md (необязательные заметки для агента)."""

    def __init__(self, root):
        self.root, self.dir = root, root / PROJECT_DIR
        self.lock = threading.Lock()
        self.memory = LocalMemory(self)

    @property
    def exists(self):
        return self.dir.is_dir()

    def read(self, name, default):
        try:
            return json.loads((self.dir / name).read_text("utf-8"))
        except Exception:
            return default

    def write(self, name, data):
        with self.lock:
            self.dir.mkdir(exist_ok=True)
            tmp = self.dir / (name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
            os.replace(tmp, self.dir / name)

    def create(self, client):
        self.dir.mkdir(exist_ok=True)
        hide_path(self.dir)
        self.write("project.json", {"version": 1, "name": self.root.name, "created": now_iso(),
                                    "created_by": client, "last_opened": now_iso(), "settings": {}})
        if not (self.dir / "permissions.json").exists():
            self.write("permissions.json", {"kinds": [], "rules": []})

    def touch(self):
        d = self.read("project.json", {"version": 1, "name": self.root.name})
        d["last_opened"] = now_iso()
        self.write("project.json", d)

    # ---- разрешения: kinds - «всегда для всех такого вида», rules - конкретный файл/команда/сайт (можно с *)
    def perms(self):
        p = self.read("permissions.json", {})
        p.setdefault("kinds", [])
        p.setdefault("rules", [])
        return p

    def allowed(self, kind, key):
        p = self.perms()
        if kind in p["kinds"]:
            return True
        return bool(key) and any(r.get("kind") == kind and (r.get("match") == key or
                                 fnmatch.fnmatchcase(key, r.get("match", ""))) for r in p["rules"])

    def add_kind(self, kind):
        p = self.perms()
        if kind not in p["kinds"]:
            p["kinds"].append(kind)
            self.write("permissions.json", p)

    def add_rule(self, kind, key):
        p = self.perms()
        if not any(r.get("kind") == kind and r.get("match") == key for r in p["rules"]):
            p["rules"].append({"kind": kind, "match": key, "added": now_iso()})
            self.write("permissions.json", p)

    # ---- контекст разговора
    def save_context(self, messages, todos):
        cut = []
        for m in messages[-120:]:  # картинки в файл контекста не кладём (мегабайты base64)
            c = str(m["content"])[:4000] + (" [attachment not restored]" if m.get("images") or m.get("audios") else "")
            cut.append({k: v for k, v in {**m, "content": c}.items() if k not in ("images", "audios")})
        while cut and cut[0]["role"] != "user":
            cut.pop(0)
        self.write("context.json", {"saved": now_iso(), "messages": cut, "todos": [list(t) for t in todos]})

    def load_context(self):
        d = self.read("context.json", {})
        return d.get("messages", []), [tuple(t) for t in d.get("todos", [])]

    def clear_context(self):
        try:
            (self.dir / "context.json").unlink()
        except OSError:
            pass

    def instructions(self):
        try:
            return (self.dir / "instructions.md").read_text("utf-8").strip()[:2000]
        except OSError:
            return ""


# --------------------------------------------------------------------------- #
# Ui: состояние интерфейса, очередь, пауза, вопросы пользователю.
# Потокобезопасно: рабочий поток агента и поток ввода работают с ним одновременно.
# --------------------------------------------------------------------------- #
class Ui:
    SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    LABELS = {"y": "Да", "n": "Нет", "a": "Всегда", "k": "Всегда (все)"}

    def __init__(self):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.queue = []  # [{"text": str, "echo": bool}]
        self.busy = False  # рабочий поток выполняет ход
        self.status, self.since = "", 0.0
        self.paused = self.parked = False  # paused - попросили, parked - реально стоим
        self.pending = None  # вопрос агента пользователю
        self.cancel = threading.Event()  # свой Event на каждый ход
        self.quit = False
        self.session = None
        self.interactive = False  # True только в режиме prompt_toolkit
        self.mouse = True
        self.prefill = ""
        self.hint, self.hint_until = "", 0.0
        self.dirname = ""
        self.last_ctrl_c = 0.0
        self.gen = None  # прогресс текущего запроса к модели: модель, токены, ток/с, время (см. gen_text)
        self.sim = None  # (console.status, gen) в простом режиме
        self.cancel_reason = ""  # "stop" (Esc/Стоп) или "now" (/now): от этого зависит, можно ли вернуть сообщение
        self.stopped = None  # прерванное стопом сообщение: ↑ вернёт его в строку ввода
        self.edit_item, self.edit_slot, self.edit_text = None, 0, ""  # сообщение, взятое из очереди на правку
        self.on_recall = None  # callback App: откатить контекст прерванного хода
        self.t_ins = self.t_paste_nl = 0.0  # время последнего ввода символа / переноса строки от вставки
        self.arrow_history = False  # ↑/↓ листают историю (см. client_config.json: arrow_history)
        self.show_input = False  # пока модель работает, поле ввода спрятано; клавиша t показывает/прячет его
        self.att = paste.Attachments()  # вложения строки ввода: [Image #1], [Pasted text #2 +40 lines]
        self.vision_ok = False
        self.get_root = Path.cwd
        self.burst, self.burst_timer, self.in_paste = None, None, False  # вставка без bracketed paste (Windows)

    # ---- служебное
    def invalidate(self):
        s = self.session
        if s is not None:
            try:
                s.app.invalidate()
            except Exception:
                pass

    def note(self, text, secs=4.0):
        self.hint, self.hint_until = text, time.time() + secs
        self.invalidate()

    def set_status(self, text):
        self.status, self.since = text, time.time()
        self.invalidate()

    @contextlib.contextmanager
    def working(self, text, gen=None):
        if self.interactive:
            self.set_status(text)
            self.gen = gen
            try:
                yield
            finally:
                self.gen = None
        else:
            with console.status(f"[dim]{text}[/]") as st:
                self.sim = (st, gen)
                try:
                    yield
                finally:
                    self.sim = None

    @staticmethod
    def gen_text(g):
        """Строка статуса запроса: «main · gemma4-max генерирует · 1234 ток · 36.1 ток/с · 34 с»."""
        head = f"{g['agent']} · "
        if g["phase"] == "wait":
            return head + "ждёт модель"
        if g["phase"] == "prompt":
            est = f" (~{ktok(g['prompt_est'])} ток)" if g.get("prompt_est") else ""
            return head + f"{g['model']} читает промпт{est} · {int(time.time() - g['t0'])} с"
        el = time.time() - g["t_first"]
        tps = f"{g['tps']:.1f}" if g["tps"] else "…"
        return head + f"{g['model']} генерирует · {g['n']} ток · {tps} ток/с · {int(el)} с"

    def gen_changed(self):
        """Вызывается из потока запроса при каждом событии сервера."""
        if self.interactive:
            self.invalidate()
        elif self.sim and self.sim[1]:
            try:
                self.sim[0].update(f"[dim]{escape(self.gen_text(self.sim[1]))}[/]")
            except Exception:
                pass

    @property
    def hidden(self):
        """Поле ввода спрятано: идёт ход, нет вопроса к пользователю и поле не вызвано клавишей t."""
        return self.busy and self.pending is None and not self.show_input

    def set_input(self, show):
        self.show_input = bool(show)
        self.invalidate()

    def take_injections(self):
        """Сообщения из очереди, которые уйдут модели при ближайшем обращении к ней - прямо в текущем ходе,
        не дожидаясь его конца. Команды (/clear и т.п.) не трогаем: они ждут своей очереди, и сообщения за ними тоже."""
        out = []
        with self.cond:
            while self.queue and not self.queue[0]["text"].startswith("/"):
                out.append(self.queue.pop(0))
        if out:
            self.invalidate()
        return out

    def drop_queue(self, i):
        it = self.pop_queue(i)
        if it is not None:
            self.note("удалено из очереди: " + clip(it["text"].replace("\n", " "), 60))
        return it

    def discard_edit(self, buf):
        """Ctrl+X: выбросить сообщение, которое сейчас правится (оно уже вынуто из очереди)."""
        if self.edit_item is None or buf.text != self.edit_text:
            return False
        self.edit_item, self.edit_text = None, ""
        buf.text = ""
        self.note("сообщение удалено из очереди")
        return True

    def check(self):
        if self.cancel.is_set() or self.quit:
            raise Cancelled()

    def sleep(self, sec):
        end = time.time() + sec
        while time.time() < end:
            self.check()
            time.sleep(0.2)

    # ---- ход рабочего потока
    def next_item(self):
        """Блокируется, пока в очереди нет сообщения и нет паузы."""
        with self.cond:
            while not self.quit:
                if self.queue and not self.paused:
                    item = self.queue.pop(0)
                    self.busy, self.cancel, self.status, self.since = True, threading.Event(), "", time.time()
                    self.cancel_reason, self.stopped = "", None  # новый ход: вернуть прерванное уже нельзя
                    self.show_input = False  # на время хода поле ввода прячется (клавиша t - показать)
                    return item
                self.cond.wait(0.3)
        return None

    def finish(self):
        with self.cond:
            self.busy, self.status = False, ""
            self.cond.notify_all()
        self.invalidate()

    # ---- пауза / стоп / очередь
    def pause(self):
        with self.cond:
            self.paused = True
        self.note("пауза: остановлюсь после текущего шага")

    def resume(self):
        with self.cond:
            self.paused = False
            self.cond.notify_all()
        self.note("продолжаю")

    def wait_resume(self):
        with self.cond:
            if not self.paused:
                return
            self.parked = True
        self.invalidate()
        try:
            with self.cond:
                while self.paused and not self.cancel.is_set() and not self.quit:
                    self.cond.wait(0.25)
        finally:
            with self.cond:
                self.parked = False
            self.invalidate()
        self.check()

    def stop(self):
        with self.cond:
            ev = self.cancel if self.busy else None
            self.paused = False
            self.cond.notify_all()
        if ev is not None:
            self.cancel_reason = "stop"
            ev.set()
            self.note("останавливаю… потом ↑ вернёт сообщение на правку")
        else:
            self.note("сейчас ничего не выполняется")

    def escape(self):
        q = self.pending
        if q is not None and q["kind"] == "choice":
            self.answer("n")  # Esc на вопросе «разрешить?» = отказ
        else:
            self.stop()

    def send_now(self, item):
        """Поставить сообщение первым и прервать текущий ход."""
        with self.cond:
            self.queue.insert(0, item)
            self.paused = False
            ev = self.cancel if self.busy else None
            if ev is not None:
                self.cancel_reason = "now"
            self.cond.notify_all()
        if ev is not None:
            ev.set()
        self.invalidate()

    def pop_queue(self, i):
        with self.cond:
            if 0 <= i < len(self.queue):
                it = self.queue.pop(i)
            else:
                return None
        self.invalidate()
        return it

    def _load(self, buf, it, slot):
        self.show_input = True  # правка сообщения - поле ввода должно быть видно
        self.att.restore(it.get("attach"))
        buf.text = it["text"]
        buf.cursor_position = len(buf.text)
        self.edit_item, self.edit_slot, self.edit_text = it, slot, it["text"]

    def edit_queue(self, i=None):
        """Вернуть сообщение из очереди в строку ввода (клик по нему или /edit N)."""
        with self.cond:
            idx = len(self.queue) - 1 if i is None else i
        it = self.pop_queue(idx)
        if it is None:
            return False
        s = self.session
        running = s is not None and getattr(s.app, "is_running", False)
        if running:
            buf = s.default_buffer
            self.show_input = True
            if buf.text.strip():  # строка занята: дописываем, позицию в очереди не запоминаем
                self.att.restore(it.get("attach"))
                buf.text = buf.text + "\n" + it["text"]
                buf.cursor_position = len(buf.text)
            else:
                self._load(buf, it, idx)
        else:  # вызвано командой /edit: текст попадёт в следующую строку ввода
            self.att.restore(it.get("attach"))
            self.prefill = it["text"]
            self.edit_item, self.edit_slot, self.edit_text = it, idx, it["text"]
        self.invalidate()
        return True

    def recall(self, buf):
        """↑ на пустой строке: последнее сообщение из очереди; если очередь пуста - сообщение, прерванное стопом.
        Повторный ↑ (текст не менялся) возвращает его на место и берёт предыдущее из очереди."""
        with self.cond:
            if self.edit_item is not None and buf.text == self.edit_text and self.queue:
                self.queue.insert(min(self.edit_slot, len(self.queue)), self.edit_item)
                target = self.edit_slot - 1 if self.edit_slot > 0 else len(self.queue) - 1
                target = max(0, min(target, len(self.queue) - 1))
                self.edit_item = None
                self._load(buf, self.queue.pop(target), target)
            elif not buf.text and self.queue:
                slot = len(self.queue) - 1
                self._load(buf, self.queue.pop(), slot)
            elif not buf.text and self.stopped is not None:
                rec, self.stopped = self.stopped, None
                rolled = bool(self.on_recall and self.on_recall(rec))
                item = {"text": rec["text"]}
                if rec.get("images"):
                    item["images"] = rec["images"]
                if rec.get("attach"):
                    item["attach"] = rec["attach"]
                self._load(buf, item, 0)
                self.note("сообщение возвращено на правку" + (" · контекст откатан до него" if rolled else ""), 6)
        self.invalidate()

    def take_edit(self):
        """(исходное сообщение, позиция в очереди), если пользователь правил сообщение из очереди; иначе (None, None)."""
        it, slot = self.edit_item, self.edit_slot
        self.edit_item, self.edit_text = None, ""
        return (it, slot) if it is not None else (None, None)

    def mark_input(self, _=None):
        now = time.monotonic()
        if self.in_paste:
            self.t_ins = now
            return
        # Терминал без bracketed paste присылает вставку как очень быструю «печать». Серия из BURST_MIN символов
        # подряд - вставка: когда она закончилась, длинный текст сворачивается в метку, путь к файлу разбирается.
        if self.burst is None or now - self.t_ins > PASTE_GAP * 1.2:
            s = self.session
            self.burst = [(s.default_buffer.cursor_position - 1) if s is not None else 0, 0]
        self.burst[1] += 1
        self.t_ins = now
        if self.burst[1] == paste.BURST_MIN:
            self._arm_burst()

    def _arm_burst(self):
        if self.burst_timer is not None:
            return
        t = threading.Timer(0.18, self._burst_check)
        t.daemon = True
        self.burst_timer = t
        t.start()

    def _burst_check(self):
        self.burst_timer = None
        if time.monotonic() - self.t_ins < 0.15:
            self._arm_burst()  # вставка ещё идёт
            return
        b, self.burst = self.burst, None
        s = self.session
        if not b or s is None:
            return
        try:
            s.app.loop.call_soon_threadsafe(lambda: self._collapse(b))
        except Exception:
            pass

    def _collapse(self, b):
        try:
            buf = self.session.default_buffer
            start, end = b[0], buf.cursor_position
            if start < 0 or end - start < paste.BURST_MIN or end > len(buf.text):
                return
            seg = buf.text[start:end]
            if not (paste.is_long(seg) or paste.parse_paths(seg, self.get_root())):
                return
            buf.text = buf.text[:start] + buf.text[end:]
            buf.cursor_position = start
            self.insert_paste(buf, seg)
        except Exception:
            pass

    def _path_piece(self, p):
        root = self.get_root()
        if p.is_file() and p.suffix.lower() in paste.IMG_EXT:
            if not self.vision_ok:
                self.note("модель не видит изображения (vision выключен): вставлен только путь", 6)
                return paste.path_text(p, root)
            try:
                b64, dims, size = image_to_b64(p.read_bytes(), p.name)
            except (ToolError, OSError) as e:
                self.note(str(e), 6)
                return paste.path_text(p, root)
            return self.att.add_image(b64, p.name)
        return paste.path_text(p, root)

    def insert_paste(self, buf, data):
        """Вставка в поле ввода: путь(и) к файлам, длинный текст (-> метка) или обычный текст."""
        data = data.replace("\r\n", "\n").replace("\r", "\n")
        if not data:
            return
        self.in_paste = True
        try:
            paths = paste.parse_paths(data, self.get_root())
            if paths:
                buf.insert_text(" ".join(self._path_piece(p) for p in paths) + " ")
            elif paste.is_long(data):
                buf.insert_text(self.att.add_text(data) + " ")
            else:
                buf.insert_text(data)
        finally:
            self.in_paste = False
            self.t_ins = time.monotonic()
        self.invalidate()

    def paste_clipboard(self, buf):
        """Ctrl+V / Alt+V: картинка из буфера обмена -> [Image #n]; скопированные файлы -> пути; иначе текст."""
        err = ""
        try:
            got = paste.clipboard_image()
        except paste.PasteError as e:
            got, err = None, str(e)
        if got is not None and not isinstance(got, list):
            if not self.vision_ok:
                self.note("модель не видит изображения (vision выключен на сервере)", 6)
                return
            try:
                b64, dims, size = image_to_b64(paste.image_to_png(got), "clipboard.png")
            except (ToolError, OSError, ValueError) as e:
                self.note(f"не удалось вставить картинку: {e}", 6)
                return
            self.in_paste = True
            try:
                buf.insert_text(self.att.add_image(b64) + " ")
            finally:
                self.in_paste = False
            self.note(f"🖼 картинка из буфера обмена вставлена ({dims}, {size // 1024} КБ)", 5)
            return
        if isinstance(got, list):
            self.insert_paste(buf, "\n".join(str(p) for p in got))
            return
        text = paste.clipboard_text()
        if text:
            self.insert_paste(buf, text)
        else:
            self.note(err or "в буфере обмена нет ни картинки, ни текста", 5)

    def take_prefill(self):
        t, self.prefill = self.prefill, ""
        return t

    # ---- вопросы пользователю (подтверждения, ask_user)
    @staticmethod
    def _norm(text, choices, default):
        a = text.strip().lower()
        if a == "":
            return default
        for key, words in (("y", ("y", "yes", "д", "да")), ("n", ("n", "no", "н", "нет")),
                           ("a", ("a", "always", "всегда")), ("k", ("k", "kind", "все"))):
            if a in words and key in choices:
                return key
        return None

    def ask(self, prompt, kind="choice", choices="yna", default="y", allow_text=False, labels=None):
        """-> (key, text). kind=choice: key из choices, либо 't' + text (если allow_text: пользователь
        написал свой комментарий вместо выбора); kind=text: ('t', введённая строка)."""
        if not self.interactive:
            return self._ask_console(prompt, kind, choices, default, allow_text, labels)
        q = {"prompt": prompt, "kind": kind, "choices": choices, "default": default, "allow_text": allow_text,
             "labels": {**self.LABELS, **(labels or {})}, "event": threading.Event(), "answer": None}
        with self.lock:
            self.pending = q
        self.invalidate()
        try:
            while not q["event"].wait(0.2):
                if self.cancel.is_set() or self.quit:
                    raise Cancelled()
            return q["answer"]
        finally:
            with self.lock:
                self.pending = None
            self.invalidate()

    def _ask_console(self, prompt, kind, choices, default, allow_text, labels):
        lab = {**self.LABELS, **(labels or {})}
        try:
            if kind == "text":
                return ("t", console.input(f"[magenta]{escape(prompt)}> [/]").strip())
            opts = ", ".join(f"{c} = {lab[c]}" for c in choices) + (", или просто текст - комментарий" if allow_text else "")
            ans = console.input(f"[yellow]{escape(prompt)} ({escape(opts)}): [/]")
        except EOFError:
            return ("t", "") if kind == "text" else ("n", "")
        r = self._norm(ans, choices, default)
        if r is not None:
            return (r, "")
        return ("t", ans.strip()) if allow_text and ans.strip() else ("n", "")

    def answer(self, text):
        """Ответ на вопрос агента (из строки ввода или кнопки). True - ответ принят."""
        with self.lock:
            q = self.pending
            if q is None:
                return False
            if q["kind"] == "choice":
                res = self._norm(text, q["choices"], q["default"])
                if res is not None:
                    val = (res, "")
                elif q["allow_text"] and text.strip():
                    val = ("t", text.strip())  # свой ответ: отказ + комментарий для модели
                else:
                    return False
            else:
                val = ("t", text)
            q["answer"] = val
            q["event"].set()
        return True

    # ---- отрисовка prompt_toolkit
    def prompt_message(self):
        q = self.pending
        if q is not None:
            hint = (f" [{'/'.join(q['choices'])}{'/текст' if q['allow_text'] else ''}]"
                    if q["kind"] == "choice" else "")
            return [("class:qtext", f"{q['prompt']}{hint} "), ("class:arrow", "› ")]
        if self.hidden:
            return [("class:tbtext", "  t - написать сообщение (попадёт в очередь и уйдёт модели при следующем обращении)")]
        return [("class:dirname", f"{self.dirname} "), ("class:arrow", "› ")]

    def _click(self, fn):
        from prompt_toolkit.mouse_events import MouseEventType

        def handler(event):
            if event.event_type == MouseEventType.MOUSE_UP:
                fn()
                return None
            return NotImplemented
        return handler

    def toolbar(self):
        cols = shutil.get_terminal_size((100, 20)).columns
        with self.lock:
            queue, q, busy = list(self.queue), self.pending, self.busy
            paused, parked, status, since = self.paused, self.parked, self.status, self.since
            hint = self.hint if time.time() < self.hint_until else ""
        out = []

        def add(style, text, h=None):
            out.append((style, text, h) if h else (style, text))

        def btn(label, fn, style="class:btn"):
            add(style, f" {label} ", self._click(fn))
            add("class:tbtext", " ")

        for i, it in enumerate(queue[:4]):
            add("class:tbq", f" ⏳{i + 1} ", self._click(lambda i=i: self.edit_queue(i)))
            add("class:btn-n", " ✕ ", self._click(lambda i=i: self.drop_queue(i)))
            add("class:tbtext", " " + ("🖼 " if it.get("images") else "") + clip(it["text"].replace("\n", " ⏎ "), max(10, cols - 12)) + "\n")
        if len(queue) > 4:
            add("class:tbtext", f"    … ещё {len(queue) - 4}\n")
        if q is not None:
            add("class:tbq", " ❓ ")
            if q["kind"] == "choice":
                labels = q["labels"]
                for c in q["choices"]:
                    btn(labels[c], lambda c=c: self.answer(c), "class:btn-" + c)
                add("class:tbtext", f"Enter = {labels[q['default']]} · Esc = Нет"
                    + (" · или напишите, что сделать иначе" if q["allow_text"] else ""))
            else:
                add("class:tbtext", " введите ответ и Enter")
        elif busy:
            if parked:
                add("class:tbwarn", " ⏸ на паузе ")
            else:
                spin = self.SPIN[int(time.time() * 10) % len(self.SPIN)]
                g = self.gen
                label = self.gen_text(g) if g else f"{status} · {int(time.time() - since)} с"
                add("class:tbtext", f" {spin} {label} ")
            if paused:
                btn("▶ Продолжить", self.resume)
            else:
                btn("⏸ Пауза", self.pause)
            btn("■ Стоп", self.stop)
            add("class:tbtext", "t - поле ввода" if self.hidden else "t/Ctrl+T - спрятать поле")
        elif paused:
            add("class:tbwarn", " ⏸ пауза ")
            btn("▶ Продолжить", self.resume)
        elif not hint:
            add("class:tbtext", " / команды · ↑ правка очереди или прерванного сообщения · Alt+Enter новая строка · Ctrl+D выход")
        if hint:
            add("class:tbwarn", "  " + hint)
        return out


# --------------------------------------------------------------------------- #
# Локальные инструменты
# --------------------------------------------------------------------------- #
class Executor:
    def __init__(self, root: Path, ui: Ui, auto=False, unsafe=False):
        self.root, self.ui, self.auto, self.unsafe = root, ui, auto, unsafe
        self.always, self.session_rules = set(), set()  # разрешения этой сессии (если папка не проект)
        self.proj, self.acct, self.searx = None, None, None
        self.deny_note = ""
        self.bg, self.bg_seq, self.todos = {}, 0, []
        self.depth = 0  # для отступов в выводе субагентов
        self.spawn = None  # callback для spawn_agent
        self.images = []  # картинки, загруженные view_image: уйдут модели вместе с результатом инструмента
        self.audios = []  # звук (base64 WAV), если модель умеет слушать сама: уйдёт вместе с результатом инструмента
        self.info = {}    # сведения о сервере и модели (vision, audio, лимиты); обновляет App
        self.whisper_model = "small"

    # ---- вывод/подтверждения
    def out(self, r):
        console.print(Padding(r, (0, 0, 0, self.depth * 2)))

    def ask(self, kind, preview=None, key=None):
        """Разрешить действие? key - файл/команда/сайт, к которому оно относится (для запоминания)."""
        self.deny_note = ""
        if (self.auto or kind in self.always or (kind, key) in self.session_rules
                or (self.proj and self.proj.allowed(kind, key))):
            return True
        if preview is not None:
            self.out(preview)
        res, text = self.ui.ask(f"Allow {kind}?", "choice", "ynak", "y", allow_text=True,
                                labels={"a": "Всегда: это", "k": f"Всегда: все {kind}"})
        if res in ("a", "k"):
            self.remember(kind, key, wide=(res == "k"))
            return True
        if res == "t":
            self.deny_note = text  # «нет, сделай иначе»: комментарий уйдёт модели
            return False
        return res == "y"

    def remember(self, kind, key, wide):
        if self.proj:  # сохраняется в .MiniCode/permissions.json
            self.proj.add_kind(kind) if (wide or not key) else self.proj.add_rule(kind, key)
        elif wide or not key:
            self.always.add(kind)
        else:
            self.session_rules.add((kind, key))

    def denied(self):
        note = self.deny_note.strip()
        return "User denied this action." + (f" The user says: {note}. Do what they say instead." if note else "")

    def resolve(self, p):
        path = (self.root / (p or ".")).resolve()
        if not self.unsafe and not path.is_relative_to(self.root):
            raise ToolError(f"Path '{p}' is outside the working directory.")
        try:
            if PROJECT_DIR.lower() in (x.lower() for x in path.relative_to(self.root).parts):
                raise ToolError(f"{PROJECT_DIR} is managed by MiniCode (permissions, context). "
                                f"Use the memory tools for notes; do not read or edit it.")
        except ValueError:
            pass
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
            self.ui.check()
            if name not in ("multi_edit", "archive"):
                a = {k: (v[-1] if isinstance(v, list) else v) for k, v in a.items()}
            elif name == "archive":
                a = {k: (v[-1] if isinstance(v, list) and k != "source" else v) for k, v in a.items()}
            fn = getattr(self, f"t_{name}", None)
            if not fn:
                raise ToolError(f"Unknown tool {name}")
            return fn(a)
        except Cancelled:
            raise
        except ToolError as e:
            return f"ERROR: {e}"
        except Exception as e:
            return f"ERROR: {type(e).__name__}: {e}"

    # ---- инструменты
    def t_read_file(self, a):
        path = self.resolve(a["path"])
        if not path.is_file():
            raise ToolError(f"File not found: {path.name}")
        mode = (a.get("mode") or "text").strip().lower()
        if mode == "hex":
            return fileutil.hexdump(path, max(0, int(a.get("offset") or 0)), int(a.get("limit") or 256))
        ext = path.suffix.lower()
        if ext in fileutil.DOC_EXT:  # PDF, DOCX, XLSX, PPTX...: достаём текст
            try:
                text = fileutil.read_document(path) or ""
            except fileutil.FileError as e:
                raise ToolError(str(e))
            if not text.strip():
                raise ToolError(f"{path.name}: no text found (scanned or image-only document). "
                                f"Render pages to images and use view_image if you can see images.")
            text = text.replace("\r\n", "\n")
        else:
            size = path.stat().st_size
            if size > 40 * 1024 * 1024:
                raise ToolError(f"{path.name} is {fileutil.human(size)}: too large to read at once. Use file_info, "
                                f"search, or run_command (head/tail) to look at parts of it.")
            data = path.read_bytes()
            if fileutil.looks_binary(data[:8192]):
                hint = ("view_image" if ext in IMAGE_EXT else "listen_audio / view_video"
                        if ext in media.AUDIO_EXT | media.VIDEO_EXT else "file_info, or read_file with mode=hex")
                raise ToolError(f"{path.name} is a binary file ({fileutil.human(size)}). Use {hint}.")
            text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()  # хвостовой перевод строки - не отдельная строка
        off = max(1, int(a.get("offset") or 1))
        lim = int(a.get("limit") or 2000)
        chunk = lines[off - 1: off - 1 + lim]
        res = "\n".join(f"{i:>5}\t{l}" for i, l in enumerate(chunk, off))
        if off - 1 + lim < len(lines):
            res += f"\n... [{len(lines)} lines total, use offset/limit to read more]"
        return truncate(res or "(empty file)", LIM["read"])

    def take_images(self):
        imgs, self.images = self.images, []
        return imgs

    def take_audios(self):
        auds, self.audios = self.audios, []
        return auds

    def cancelled(self):
        return self.ui.cancel.is_set() or self.ui.quit

    def t_view_image(self, a):
        src = a["path"].strip()
        if re.match(r"^https?://", src):
            if not self.ask("web", Text(f"\nFetch image {src}", "bold"), urllib.parse.urlparse(src).hostname or src):
                return self.denied()
            r = requests.get(src, timeout=20, stream=True, headers={"User-Agent": "Mozilla/5.0 MiniCode"})
            ctype = r.headers.get("content-type", "")
            if r.status_code != 200:
                raise ToolError(f"HTTP {r.status_code}")
            if ctype and not ctype.startswith("image/"):
                raise ToolError(f"Not an image: {ctype}")
            data = b""
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > MAX_IMAGE_BYTES:
                    raise ToolError("Image is too large.")
            name = src
        else:
            path = self.resolve(src)
            if not path.is_file():
                raise ToolError(f"File not found: {src}")
            if path.suffix.lower() not in IMAGE_EXT:
                raise ToolError(f"Not an image file ({', '.join(IMAGE_EXT)}): {src}")
            if path.stat().st_size > MAX_IMAGE_BYTES:
                raise ToolError("Image is too large.")
            data, name = path.read_bytes(), path.name
        b64, dims, size = image_to_b64(data, name)
        self.images.append(b64)
        return f"Image loaded: {name} ({dims}, {size // 1024} KB). It is attached to the next message: look at it now."

    def t_write_file(self, a):
        path = self.resolve(a["path"])
        existed = path.exists()
        content = a["content"]
        prev = Text(f"\n{'Overwrite' if existed else 'Create'} {a['path']} ({len(content.splitlines())} lines)", "bold")
        if not self.ask("write_file", prev, self.show(path)):
            return self.denied()
        _, crlf = self._read(path) if existed else ("", False)
        self._write(path, content, crlf)
        return f"{'Overwrote' if existed else 'Created'} {a['path']} ({len(content.splitlines())} lines)."

    def t_append_file(self, a):
        path = self.resolve(a["path"])
        existed = path.exists()
        content = a["content"]
        prev = Text(f"\n{'Append to' if existed else 'Create'} {a['path']} (+{len(content.splitlines())} lines)", "bold")
        if not self.ask("write_file", prev, self.show(path)):  # то же разрешение, что и у write_file
            return self.denied()
        text, crlf = self._read(path) if existed else ("", False)
        if text and not text.endswith("\n"):
            text += "\n"
        updated = text + content + ("" if content.endswith("\n") else "\n")
        self._write(path, updated, crlf)
        return f"Appended {len(content.splitlines())} lines to {a['path']} (now {len(updated.splitlines())} lines)."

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
        if not self.ask("edit_file", Syntax(diff, "diff", theme="ansi_dark"), self.show(path)):
            return self.denied()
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
            src = re.escape(pat) if str(a.get("regex", "true")).lower() == "false" else pat
            fl = re.I if truthy(a.get("ignore_case")) else 0
            rx = re.compile(src, fl)
            rx_all = re.compile(src, fl | re.M)  # быстрый отсев файлов без совпадений: один проход по всему тексту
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
            self.ui.check()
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
                text = data.decode("utf-8", "replace")
                if not rx_all.search(text.replace("\r\n", "\n")):
                    continue  # в большинстве файлов совпадений нет: построчный разбор им не нужен
                lines = text.splitlines()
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
        return truncate(head + "\n" + "\n".join(res), LIM["search"])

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
        if not self.ask("edit_file", Syntax(diff, "diff", theme="ansi_dark"), self.show(path)):
            return self.denied()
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
        if not self.ask("delete_path", Text("\n" + desc, "bold red"), self.show(path)):
            return self.denied()
        shutil.rmtree(path) if isdir else path.unlink()
        return f"Deleted {self.show(path)}."

    def t_move_path(self, a):
        src, dst = self.resolve(a["source"]), self.resolve(a["destination"])
        if not src.exists():
            raise ToolError("Source not found.")
        if dst.exists():
            raise ToolError("Destination already exists.")
        if not self.ask("move_path", Text(f"\nMove {self.show(src)} -> {self.show(dst)}", "bold"), self.show(src)):
            return self.denied()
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
        if not self.ask("run_command", Text(f"\n$ {cmd}" + ("   (background)" if bg else ""), "bold"), cmd):
            return self.denied()
        if bg:
            self.bg_seq += 1
            jid = str(self.bg_seq)
            self.bg[jid] = BgProc(cmd, self.root)
            return f"Started background command id={jid}. Use command_output to read it and kill_command to stop it."
        p = subprocess.Popen(cmd, shell=True, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                             start_new_session=(os.name != "nt"))
        deadline = time.time() + timeout
        try:
            while True:  # короткие ожидания, чтобы команду можно было прервать (Esc, /stop, /now)
                try:
                    out, _ = p.communicate(timeout=0.25)
                    return truncate((out.strip() or "(no output)") + f"\n[exit code {p.returncode}]")
                except subprocess.TimeoutExpired:
                    if self.ui.cancel.is_set() or self.ui.quit:
                        kill_tree(p)
                        raise Cancelled()
                    if time.time() >= deadline:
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

    # ---- интернет (webkit.py)
    @staticmethod
    def _host(url):
        return urllib.parse.urlparse(url).hostname or url

    @staticmethod
    def _find_passages(text, query, ctx=350, limit=8):
        """Куски текста вокруг совпадений query. -> ([(начало, конец)], всего_совпадений)."""
        q, low, hits, pos = query.strip().lower(), text.lower(), [], 0
        while q and len(hits) < 400:
            i = low.find(q, pos)
            if i < 0:
                break
            hits.append((i, i + len(q)))
            pos = i + len(q)
        if not hits:  # точной фразы нет: ищем место, где рядом встречаются все слова запроса
            words = re.findall(r"\w{3,}", q)
            if len(words) > 1:
                for m in re.finditer(re.escape(words[0]), low):
                    win = low[max(0, m.start() - 400): m.start() + 400]
                    if all(w in win for w in words[1:]):
                        hits.append((m.start(), m.end()))
                    if len(hits) >= 400:
                        break
        spans = []
        for st, en in hits:
            lo, hi = max(0, st - ctx), min(len(text), en + ctx)
            if spans and lo <= spans[-1][1]:
                spans[-1] = (spans[-1][0], hi)
            else:
                spans.append((lo, hi))
        return spans[:limit], len(hits)

    def t_web_fetch(self, a):
        url = a["url"].strip()
        if not re.match(r"^https?://", url):
            raise ToolError("URL must start with http:// or https://")
        if not self.ask("web", Text(f"\nFetch {url}", "bold"), self._host(url)):
            return self.denied()
        mx = max(500, min(int(a.get("max_chars") or 6000), LIM["fetch"]))
        try:
            off = max(0, int(a.get("offset") or 0))
        except ValueError:
            off = 0
        self.ui.set_status(f"читаю {self._host(url)}…")
        try:
            if truthy(a.get("raw")):
                r = webkit.http_request("GET", url, max_bytes=3_000_000)
                if r["body"] is None:
                    raise ToolError(f"Not a text response ({r['ctype']}, {r['size']} bytes): use download_file.")
                pg = {"url": r["url"], "status": r["status"], "title": "", "text": r["body"], "links": [],
                      "meta": {}, "kind": "raw", "note": "", "ctype": r["ctype"]}
            else:
                pg = webkit.fetch_page(url, fresh=truthy(a.get("fresh")), cancel=self.cancelled)
        except webkit.WebError as e:
            raise ToolError(str(e))
        if pg.get("note") and not pg["text"]:
            return f"[HTTP {pg['status']}] {pg['url']}\n{pg['note']}"
        body, total = pg["text"], len(pg["text"])
        head = f"[HTTP {pg['status']}] {pg['url']}" + (f"  (cached)" if pg.get("cached") else "")
        if pg["title"]:
            head += f"\nTitle: {pg['title']}"
        desc = pg["meta"].get("description") or pg["meta"].get("og:description")
        if desc and off == 0 and not a.get("find") and desc[:60] not in body[:1500]:
            head += f"\nDescription: {clip(desc, 300)}"
        if pg.get("note"):
            head += f"\nNote: {pg['note']}"
        find = (a.get("find") or "").strip()
        if find:
            spans, n_hits = self._find_passages(body, find)
            if not spans:
                res = head + f"\n[no passages with '{find}' on this page ({total} characters); try other words or read from the start]"
            else:
                parts, used = [], 0
                for lo, hi in spans:
                    piece = body[lo:hi]
                    if used + len(piece) > mx * 2:
                        break
                    parts.append(f"--- characters {lo}-{hi} ---\n{piece}")
                    used += len(piece)
                res = (head + f"\n[found '{find}': {n_hits} match(es), {len(parts)} passage(s) shown of {total} characters; "
                       f"use offset=N to read around a passage]\n\n" + "\n\n".join(parts))
        else:
            chunk = body[off:off + mx]
            head += (f"\n[characters {off}-{off + len(chunk)} of {total}"
                     + (f"; more: call web_fetch again with offset={off + len(chunk)}" if off + len(chunk) < total else "") + "]")
            res = head + "\n\n" + (chunk or "(no text at this offset)")
        if truthy(a.get("links")) and pg["links"]:
            res += "\n\nLinks:\n" + "\n".join(f"- {t} - {u}" for t, u in pg["links"][:50])
        return res

    def t_web_search(self, a):
        q = (a["query"] or "").strip()
        if not q:
            raise ToolError("Empty query.")
        kind = (a.get("source") or "web").strip().lower()
        if kind not in ("web", "news", "wikipedia"):
            raise ToolError("source must be: web | news | wikipedia")
        tm = (a.get("time") or "").strip().lower()[:1]
        tm = tm if tm in ("d", "w", "m", "y") else ""
        region = (a.get("region") or "").strip().lower()
        if not region and kind == "web" and re.search(r"[а-яё]", q, re.I):
            region = "ru"
        try:
            n_read = max(0, min(int(a.get("read") or 0), 3))
        except ValueError:
            n_read = 0
        n = max(1, min(int(a.get("max_results") or 5), 10))
        prev = f"\nWeb search ({kind}): {q}" + (f"  [+ open top {n_read}]" if n_read else "")
        if not self.ask("web", Text(prev, "bold"), "search"):
            return self.denied()
        self.ui.set_status(f"ищу: {clip(q, 50)}…")
        try:
            res, engine, errs = webkit.web_search(q, n, region, tm, kind, searx=self.searx, cancel=self.cancelled)
        except webkit.WebError as e:
            raise ToolError(str(e))
        if not res:
            raise ToolError("Search returned nothing (" + "; ".join(errs[:4]) + "). Rephrase the query (fewer words, English), "
                            "try source=wikipedia or news, or web_fetch a known URL. For weather: "
                            "https://wttr.in/<city>?format=3")
        when = {"d": "last day", "w": "last week", "m": "last month", "y": "last year"}.get(tm, "")
        out = [f"[{engine}: {len(res)} results" + (f", {when}" if when else "") + "]"]
        for k, (t, u, sn) in enumerate(res, 1):
            out.append(f"{k}. {t}\n   {u}\n   {sn}")
        for k, (t, u, sn) in enumerate(res[:n_read], 1):
            self.ui.check()
            self.ui.set_status(f"открываю [{k}] {self._host(u)}…")
            try:
                pg = webkit.fetch_page(u, cancel=self.cancelled)
                txt = pg["text"].strip()
                out.append(f"\n=== [{k}] {pg['title'] or t} ({u}) ===\n" + (clip(txt, 1800) if txt else (pg.get("note") or "(no text)")))
            except webkit.WebError as e:
                out.append(f"\n=== [{k}] {u} ===\n(could not open: {e})")
        out.append("\nSnippets are hints only: open the relevant pages with web_fetch (find=... jumps to a passage).")
        return "\n".join(out)

    def t_download_file(self, a):
        url = a["url"].strip()
        if not re.match(r"^https?://", url):
            raise ToolError("URL must start with http:// or https://")
        try:
            mx = int(max(1.0, min(float(a.get("max_mb") or 200), 4000.0)) * 1048576)
        except ValueError:
            mx = 200 * 1048576
        target = self.resolve(a["path"]) if a.get("path") else self.root
        name = None
        if not target.is_dir() and a.get("path") and not str(a["path"]).endswith(("/", "\\")):
            dest = target
        else:
            target.mkdir(parents=True, exist_ok=True) if a.get("path") else None
            try:  # имя файла из заголовков сервера (Content-Disposition) или из адреса
                hr = webkit.session().head(url, timeout=10, allow_redirects=True)
                name = webkit.filename_from_response(hr, url)
            except Exception:
                name = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]) or "download"
            dest = self.resolve(str((target / name).relative_to(self.root))) if target.is_relative_to(self.root) else target / name
        resume = truthy(a.get("resume"))
        if dest.exists() and not truthy(a.get("overwrite")) and not resume:
            raise ToolError(f"{self.show(dest)} already exists. Use overwrite=true or another path.")
        if not self.ask("download", Text(f"\nDownload {url}\n  -> {self.show(dest)}   (limit {fileutil.human(mx)})", "bold"),
                        self._host(url)):
            return self.denied()
        t0 = time.time()

        def progress(done, total, speed):
            pct = f" из {fileutil.human(total)} ({100 * done // total}%)" if total else ""
            self.ui.set_status(f"скачиваю {dest.name}: {fileutil.human(done)}{pct} · {fileutil.human(speed)}/с")

        try:
            path, size, sha, ctype, _ = webkit.download(url, dest, mx, progress, self.cancelled, resume=resume)
        except webkit.WebError as e:
            raise ToolError(str(e))
        ext = path.suffix.lower()
        nxt = ("view_image" if ext in IMAGE_EXT else "view_video / listen_audio" if ext in media.AUDIO_EXT | media.VIDEO_EXT
               else "archive (action=extract)" if ext in (".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz") else "read_file / file_info")
        return (f"Saved {self.show(path)}: {fileutil.human(size)}, {ctype or 'unknown type'}, "
                f"{time.time() - t0:.1f}s\nsha256 {sha}\nNext: {nxt}")

    def t_http_request(self, a):
        url = a["url"].strip()
        if not re.match(r"^https?://", url):
            raise ToolError("URL must start with http:// or https://")
        method = (a.get("method") or "GET").strip().upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            raise ToolError("method must be GET, POST, PUT, PATCH, DELETE or HEAD")
        headers = {}
        for line in (a.get("headers") or "").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip()] = v.strip()
        body = a.get("body")
        mx = max(500, min(int(a.get("max_chars") or 6000), LIM["fetch"]))
        kind = "web" if method in ("GET", "HEAD") else "web_post"
        prev = f"\n{method} {url}" + (f"\n{clip(body, 300)}" if body else "") + (f"\nheaders: {', '.join(headers)}" if headers else "")
        if not self.ask(kind, Text(prev, "bold"), self._host(url)):
            return self.denied()
        self.ui.set_status(f"{method} {self._host(url)}…")
        try:
            r = webkit.http_request(method, url, headers, body, max_bytes=2_000_000)
        except webkit.WebError as e:
            raise ToolError(str(e))
        hs = []
        for k, v in r["headers"].items():
            kl = k.lower()
            if kl == "set-cookie":
                v = v.split("=", 1)[0] + "=<hidden>"
            elif kl in ("authorization", "proxy-authorization"):
                v = "<hidden>"
            hs.append(f"{k}: {clip(v, 160)}")
        res = [f"[HTTP {r['status']} {r['reason']}] {r['url']}" + (f"  (redirects: {r['history']})" if r["history"] else ""),
               f"{r['elapsed']:.2f}s, {r['size']} bytes" + (" (cut at 2 MB)" if r["over"] else ""), "\n".join(hs[:30])]
        if r["body"] is not None:
            b = r["body"]
            if "json" in r["ctype"]:
                try:
                    b = json.dumps(json.loads(b), ensure_ascii=False, indent=1)
                except ValueError:
                    pass
            elif "html" in r["ctype"]:
                b = webkit.extract_html(b, r["url"])["text"]
            res.append("\n" + truncate(b, mx))
        elif method != "HEAD":
            res.append(f"\n(binary body, {r['ctype'] or 'unknown type'}: use download_file to save it)")
        return "\n".join(res)

    # ---- файлы: сведения, копирование, архивы
    def t_file_info(self, a):
        path = self.resolve(a.get("path") or ".")
        self.ui.set_status(f"изучаю {path.name or '.'}…")
        try:
            return truncate(fileutil.file_info(path, self.root, a.get("hash") or "", truthy(a.get("hidden")),
                                               cancel=self.cancelled), LIM["read"])
        except fileutil.FileError as e:
            raise ToolError(str(e))

    def t_copy_path(self, a):
        src, dst = self.resolve(a["source"]), self.resolve(a["destination"])
        if not src.exists():
            raise ToolError("Source not found.")
        if dst.exists() and not truthy(a.get("overwrite")):
            raise ToolError("Destination already exists (use overwrite=true to replace it).")
        if src.is_dir() and (dst == src or src in dst.parents):
            raise ToolError("Cannot copy a folder into itself.")
        if not self.ask("copy_path", Text(f"\nCopy {self.show(src)} -> {self.show(dst)}", "bold"), self.show(src)):
            return self.denied()
        if dst.exists():
            shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
            n = sum(len(f) for _, _, f in os.walk(dst))
            return f"Copied folder {self.show(src)} -> {self.show(dst)} ({n} files)."
        shutil.copy2(src, dst)
        return f"Copied {self.show(src)} -> {self.show(dst)} ({fileutil.human(dst.stat().st_size)})."

    def t_archive(self, a):
        action = (a.get("action") or "").strip().lower()
        path = self.resolve(a["path"])
        try:
            if action == "list":
                if not path.is_file():
                    raise ToolError("Archive not found.")
                return truncate(fileutil.archive_list(path), LIM["read"])
            if action == "extract":
                if not path.is_file():
                    raise ToolError("Archive not found.")
                stem = re.sub(r"(\.tar\.(gz|bz2|xz)|\.(zip|tar|tgz|tbz2|txz))$", "", path.name, flags=re.I)
                dest = self.resolve(a.get("destination") or str(path.with_name(stem).relative_to(self.root)
                                                                 if path.is_relative_to(self.root) else stem))
                if not self.ask("archive", Text(f"\nExtract {self.show(path)} -> {self.show(dest)}", "bold"), self.show(path)):
                    return self.denied()
                self.ui.set_status(f"распаковываю {path.name}…")
                n, size = fileutil.archive_extract(path, dest, a.get("only"), self.cancelled)
                return f"Extracted {n} files ({fileutil.human(size)}) into {self.show(dest)}."
            if action == "create":
                raw = a.get("source")
                srcs = raw if isinstance(raw, list) else str(raw or "").split("\n")
                srcs = [x.strip() for x in srcs if x and x.strip()]
                if not srcs:
                    raise ToolError("create needs source (a file or folder; repeat the argument or use one per line).")
                if path.exists():
                    raise ToolError(f"{self.show(path)} already exists.")
                paths = [self.resolve(x) for x in srcs]
                if not self.ask("archive", Text(f"\nCreate {self.show(path)} from {', '.join(self.show(p) for p in paths)}", "bold"),
                                self.show(path)):
                    return self.denied()
                self.ui.set_status(f"архивирую в {path.name}…")
                n, size = fileutil.archive_create(path, paths, self.root, cancel=self.cancelled)
                return f"Created {self.show(path)}: {n} files, {fileutil.human(size)} -> {fileutil.human(path.stat().st_size)}."
        except fileutil.FileError as e:
            raise ToolError(str(e))
        raise ToolError("action must be: list | create | extract")

    # ---- звук и видео (media.py)
    def _media_file(self, a):
        path = self.resolve(a["path"])
        if not path.is_file():
            raise ToolError(f"File not found: {a['path']}")
        return path

    def _grab_audio(self, path, start, end, info):
        """Звук отрезка для модели, которая слушает сама, либо текст распознавания. -> (текст, base64 или None)."""
        dur = info.get("duration") or 0
        end_eff = min(end, dur) if (end is not None and dur) else (end if end is not None else (dur or None))
        if self.info.get("audio"):
            cap = int(self.info.get("max_audio_seconds") or 120)
            cut = end_eff is not None and end_eff - start > cap
            seg_end = start + cap if cut else end_eff
            wav = media.extract_audio(path, start, seg_end, cancel=self.cancelled)
            try:
                b64 = base64.b64encode(Path(wav).read_bytes()).decode()
            finally:
                try:
                    os.unlink(wav)
                except OSError:
                    pass
            txt = f"audio {media.fmt_time(start)}-{media.fmt_time(seg_end or dur)} attached (listen to it now)"
            if cut:
                txt += f"; clips are limited to {cap}s: call again with start={media.fmt_time(seg_end)} for the rest"
            return txt, b64
        self.ui.set_status(f"распознаю речь: {path.name}…")
        wav = media.extract_audio(path, start, end_eff, cancel=self.cancelled)
        try:
            text, lang = media.transcribe(wav, self._lang, self.whisper_model, self.cancelled, start)
        finally:
            try:
                os.unlink(wav)
            except OSError:
                pass
        rng = f"{media.fmt_time(start)}-{media.fmt_time(end_eff or dur)}"
        if not text.strip():
            return f"no speech found in {rng} (silence, music or noise: sounds other than speech cannot be described)", None
        return (f"speech transcript {rng}, language {lang or '?'} ({media.whisper_engine()}, model {self.whisper_model}; "
                f"machine transcription, may contain errors; only speech, no music or other sounds)\n{text}"), None

    def t_listen_audio(self, a):
        path = self._media_file(a)
        try:
            info = media.probe(path)
            if not media.has_stream(info, "audio"):
                return f"{path.name} has no audio track.\n" + media.describe(info)
            start = media.parse_time(a.get("start"), 0.0)
            end = media.parse_time(a.get("end"), None)
            dur = info.get("duration") or 0
            if dur and start >= dur:
                raise ToolError(f"start {media.fmt_time(start)} is past the end ({media.fmt_time(dur)}).")
            self._lang = (a.get("language") or "").strip() or None
            txt, b64 = self._grab_audio(path, start, end, info)
        except media.MediaError as e:
            raise ToolError(str(e))
        if b64:
            self.audios.append(b64)
        return f"{path.name}: {txt}\n(total length {media.fmt_time(info.get('duration'))})"

    def t_view_video(self, a):
        path = self._media_file(a)
        try:
            info = media.probe(path)
            if not media.has_stream(info, "video"):
                return f"{path.name} has no video track (try listen_audio).\n" + media.describe(info)
            dur = info.get("duration") or 0
            start = media.parse_time(a.get("start"), 0.0)
            end = media.parse_time(a.get("end"), None)
            if dur and start >= dur:
                raise ToolError(f"start {media.fmt_time(start)} is past the end ({media.fmt_time(dur)}).")
            out = [f"{path.name}\n" + media.describe(info)]
            if self.info.get("vision"):
                n = max(1, min(int(a.get("frames") or 8), 24))
                it, ctx = int(self.info.get("image_tokens") or 1100), int(self.info.get("context_limit") or 0)
                cap = max(2, int(ctx * 0.2 / it)) if ctx else 24  # кадры не должны съесть контекст
                if n > cap:
                    out.append(f"(frames limited to {cap}: each frame costs ~{it} tokens of context)")
                    n = cap
                self.ui.set_status(f"достаю кадры: {path.name}…")
                frames = media.extract_frames(path, n, start, end, duration=dur, cancel=self.cancelled)
                for _, jpg in frames:
                    self.images.append(base64.b64encode(jpg).decode())
                out.append(f"{len(frames)} frames attached, in time order, at: " + ", ".join(media.fmt_time(t) for t, _ in frames)
                           + "\nLook at them now. To see a part in more detail call again with start/end.")
            else:
                out.append("(frames are not shown: the model cannot see images; only metadata and speech are available)")
            if truthy(a.get("speech", "true")) and media.has_stream(info, "audio"):
                self._lang = (a.get("language") or "").strip() or None
                try:
                    txt, b64 = self._grab_audio(path, start, end, info)
                    out.append(txt)
                    if b64:
                        self.audios.append(b64)
                except media.MediaError as e:
                    out.append(f"(speech not processed: {e})")
        except media.MediaError as e:
            raise ToolError(str(e))
        return "\n".join(out)

    # ---- память
    def memory_store(self, scope):
        scope = (scope or "account").strip().lower()
        if scope == "project":
            if not self.proj:
                raise ToolError("This folder is not a MiniCode project, so project memory is unavailable. Use scope=account.")
            return self.proj.memory
        if scope != "account":
            raise ToolError("scope must be 'account' or 'project'")
        if not self.acct:
            raise ToolError("Account memory is disabled for this client.")
        return self.acct

    def t_memory_read(self, a):
        q = (a.get("query") or "").lower()
        notes = [e for e in self.memory_store(a.get("scope")).list() if q in e["text"].lower()]
        return "\n".join(f"[{e['id']}] {e['text']}  ({e.get('by', '?')}, {e.get('updated', '')[:10]})"
                         for e in notes) or "(no notes)"

    def t_memory_save(self, a):
        store, i = self.memory_store(a.get("scope")), str(a.get("id") or "").strip()
        if i:
            if not i.isdigit():
                raise ToolError("id must be a number")
            e = store.update(int(i), a["text"], "model")
            return f"Updated note [{e['id']}]."
        return f"Saved note [{store.add(a['text'], 'model')['id']}]."

    def t_memory_delete(self, a):
        if not str(a["id"]).strip().isdigit():
            raise ToolError("id must be a number")
        self.memory_store(a.get("scope")).delete(int(str(a["id"]).strip()))
        return f"Deleted note [{str(a['id']).strip()}]."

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
        ans = self.ui.ask("answer", "text")[1]
        return f"User answered: {ans}" if ans else "User gave no answer."

    def t_spawn_agent(self, a):
        return self.spawn(a["agent"], a["task"])


# --------------------------------------------------------------------------- #
# Подсказки при вводе "/" (prompt_toolkit)
# --------------------------------------------------------------------------- #
if HAVE_PT:
    class SlashCompleter(Completer):
        def __init__(self, app):
            self.app = app
            self.paths = PathCompleter(only_directories=True, expanduser=True,
                                       get_paths=lambda: [str(app.ex.root)])

        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            if not text.startswith("/") or "\n" in text:
                return
            if " " not in text:
                typed = text.lower()
                starts = [c for c in COMMANDS if c[0].startswith(typed)]
                inside = [c for c in COMMANDS if len(typed) > 1 and typed[1:] in c[0] and c not in starts]
                for name, args, desc in starts + inside:
                    disp = [("", name)] + ([("class:argh", " " + args)] if args else [])
                    yield Completion(name, start_position=-len(text), display=disp, display_meta=desc)
                return
            cmd, _, rest = text.partition(" ")
            cmd = resolve_cmd(cmd)
            if cmd == "/cd":
                yield from self.paths.get_completions(Document(rest, len(rest)), complete_event)
            elif cmd in ("/edit", "/drop", "/now"):
                with self.app.ui.lock:
                    q = list(self.app.ui.queue)
                for i, it in enumerate(q, 1):
                    if str(i).startswith(rest.strip()):
                        yield Completion(str(i), start_position=-len(rest), display_meta=clip(it["text"], 60))


PASTE_GAP = 0.05  # сек: символы и Enter, пришедшие быстрее, - это вставка из буфера, а не набор руками


def build_keys(ui):
    kb = KeyBindings()
    active = Condition(lambda: ui.busy or ui.pending is not None)
    not_slash = Condition(lambda: not get_app().current_buffer.text.startswith("/"))
    last_vert = [0.0]
    hidden = Condition(lambda: ui.hidden)
    shown_empty = Condition(lambda: ui.busy and ui.pending is None and ui.show_input
                            and not get_app().current_buffer.text)

    # Пока модель работает, поле ввода спрятано. t (в русской раскладке это клавиша «е») показывает его;
    # на пустом поле t или Ctrl+T прячут снова. Остальные клавиши в спрятанном поле игнорируются.
    # Сообщение, которое начинается с латинской «t», начните с пробела.
    for ch in ("t", "T", "е", "Е"):
        @kb.add(ch, filter=hidden)
        def _(event):
            ui.set_input(True)

    @kb.add("t", filter=shown_empty)
    def _(event):
        if time.monotonic() - ui.t_ins < PASTE_GAP:
            event.current_buffer.insert_text("t")  # часть вставленного текста, а не нажатие
        else:
            ui.set_input(False)

    @kb.add("c-t", filter=shown_empty)
    def _(event):
        ui.set_input(False)

    @kb.add("<any>", filter=hidden)
    def _(event):
        pass  # поле спрятано: случайные нажатия не попадают в текст

    @kb.add("delete", filter=Condition(lambda: ui.edit_item is not None and get_app().current_buffer.text == ui.edit_text))
    def _(event):  # Delete на неизменённом сообщении, взятом из очереди = удалить его из очереди
        ui.discard_edit(event.current_buffer)

    def vert_burst():
        """Колесо мыши и тачпад терминал превращает в серию стрелок ↑↓ подряд. Серия - не нажатие."""
        now = time.monotonic()
        burst, last_vert[0] = now - last_vert[0] < 0.12, now
        return burst

    # --- вставка: bracketed paste (почти все терминалы кроме Windows), Ctrl+V / Alt+V (картинка из буфера обмена)
    @kb.add(Keys.BracketedPaste, filter=~hidden)
    def _(event):
        ui.insert_paste(event.current_buffer, event.data)

    @kb.add("c-v", filter=~hidden)
    @kb.add("escape", "v", filter=~hidden)
    def _(event):
        ui.paste_clipboard(event.current_buffer)

    after_mark = Condition(lambda: paste.placeholder_end(get_app().current_buffer.text,
                                                         get_app().current_buffer.cursor_position) is not None)

    @kb.add("backspace", filter=after_mark & ~hidden)
    def _(event):  # Backspace сразу после метки [Image #1] / [Pasted text #2 ...] стирает её целиком
        b = event.current_buffer
        start = paste.placeholder_end(b.text, b.cursor_position)
        b.delete_before_cursor(b.cursor_position - start)

    @kb.add("enter")
    def _(event):
        buf = event.current_buffer
        now = time.monotonic()
        # Вставка многострочного текста: терминал без bracketed paste (Windows и др.) присылает каждый перевод
        # строки как нажатие Enter, и первая же строка уходила как готовое сообщение. Enter, пришедший
        # сразу за символом (или при непустой очереди необработанных клавиш), - это вставка: только перенос строки.
        if now - ui.t_ins < PASTE_GAP or event.app.key_processor.input_queue:
            ui.t_paste_nl = now
            buf.insert_text("\n")
            return
        text = buf.text
        if text.startswith("/") and " " not in text and "\n" not in text:
            name, cs = text.lower(), buf.complete_state
            if name not in CMD_NAMES and name not in ALIASES and cs and cs.completions:
                # частично набранная команда: Enter дописывает её, второй Enter выполняет
                comp = cs.current_completion or cs.completions[0]
                new = comp.text + (" " if comp.text in ARG_CMDS else "")
                buf.complete_state = None
                buf.text = new
                buf.cursor_position = len(new)
                return
            buf.complete_state = None
            if name in ARG_CMDS:
                buf.insert_text(" ")
                return
        elif text.endswith("\\"):  # «\» + Enter = новая строка
            buf.delete_before_cursor(1)
            buf.insert_text("\n")
            return
        buf.validate_and_handle()

    @kb.add("escape", "enter")  # Alt+Enter
    def _(event):
        event.current_buffer.insert_text("\n")

    @kb.add("c-j")
    def _(event):
        buf = event.current_buffer
        if time.monotonic() - ui.t_paste_nl < 0.03 and buf.text.endswith("\n"):
            return  # «\r\n» из вставки: перенос уже вставлен по «\r», второй не нужен
        buf.insert_text("\n")

    @kb.add("tab", filter=not_slash & ~has_completions)
    def _(event):  # Tab в обычном тексте (в том числе во вставленном коде) - отступ, а не потеря символа
        event.current_buffer.insert_text("    ")

    @kb.add("up", filter=~has_completions)
    def _(event):
        # ↑: по многострочному тексту; на пустой строке - правка очереди / прерванного сообщения.
        # История прошлых промптов по ↑↓ больше не подставляется сама (arrow_history в client_config.json).
        b = event.current_buffer
        if b.document.cursor_position_row > 0:
            b.cursor_up()
            return
        if vert_burst():
            return
        if not b.text or (ui.edit_item is not None and b.text == ui.edit_text):
            if ui.queue or ui.stopped is not None or ui.edit_item is not None:
                ui.recall(b)
                return
        if ui.arrow_history:
            b.history_backward()

    @kb.add("down", filter=~has_completions)
    def _(event):
        b = event.current_buffer
        if b.document.cursor_position_row < b.document.line_count - 1:
            b.cursor_down()
            return
        if ui.arrow_history and not vert_burst():
            b.history_forward()

    @kb.add("right", filter=has_completions)
    def _(event):  # при открытом меню подсказок стрелки не подставляют чужой текст, а просто двигают курсор
        b = event.current_buffer
        b.complete_state = None
        b.cursor_right()

    @kb.add("left", filter=has_completions)
    def _(event):
        b = event.current_buffer
        b.complete_state = None
        b.cursor_left()

    @kb.add("escape", filter=active & ~has_completions)
    def _(event):
        ui.escape()

    @kb.add("c-c")
    def _(event):
        buf = event.current_buffer
        if buf.text:
            buf.reset()
            return
        now = time.time()
        if now - ui.last_ctrl_c < 2:
            event.app.exit(exception=EOFError)
            return
        ui.last_ctrl_c = now
        if ui.busy or ui.pending is not None:
            ui.stop()
            ui.note("останавливаю… Ctrl+C ещё раз - выйти")
        else:
            ui.note("Ctrl+C ещё раз - выйти (или Ctrl+D)")

    return kb


class AttachLexer(Lexer):
    """Подсвечивает метки вложений [Image #1], [Pasted text #2 +40 lines] в строке ввода."""

    def lex_document(self, document):
        lines = document.lines

        def line(i):
            text, out, pos = lines[i], [], 0
            for m in paste.PH_RX.finditer(text):
                if m.start() > pos:
                    out.append(("", text[pos:m.start()]))
                out.append(("class:attach", m.group(0)))
                pos = m.end()
            out.append(("", text[pos:]))
            return out
        return line


PT_STYLE = None
if HAVE_PT:
    PT_STYLE = Style.from_dict({
        "dirname": "ansigreen bold", "arrow": "ansigreen bold", "qtext": "ansiyellow bold",
        "completion-menu": "bg:#262626 #d0d0d0",
        "completion-menu.completion.current": "bg:#005f87 #ffffff",
        "completion-menu.meta.completion": "bg:#262626 #808080",
        "completion-menu.meta.completion.current": "bg:#005f87 #d0d0d0",
        "argh": "#808080",
        "bottom-toolbar": "noreverse bg:#202020 #9e9e9e",
        "tbtext": "bg:#202020 #9e9e9e", "tbq": "bg:#5f5f00 #ffffff bold", "tbwarn": "bg:#202020 #ffaf00 bold",
        "btn": "bg:#3a3a3a #ffffff bold", "btn-y": "bg:#005f00 #ffffff bold",
        "btn-n": "bg:#870000 #ffffff bold", "btn-a": "bg:#005f87 #ffffff bold",
        "btn-k": "bg:#5f5f87 #ffffff bold", "attach": "bg:#005f87 #ffffff",
    })


# --------------------------------------------------------------------------- #
# Агент: цикл, субагенты, очередь, REPL
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, api, info, root, auto, unsafe, ui):
        self.api, self.info, self.ui = api, info, ui
        self.ex = Executor(root, ui, auto, unsafe)
        ui.get_root = lambda: self.ex.root
        self.apply_info()
        self.ex.spawn = self.spawn
        self.ex.acct = ServerMemory(api) if info.get("memory", True) else None
        self.proj = None
        ui.dirname = root.name or "/"
        self.messages = []
        self.last_usage = None
        set_limits(info.get("context_limit"))
        self.ctx_used, self.ctx_chars, self.cpt = 0, 0, 2.5  # заполненность контекста по последнему ответу сервера
        self.turn_id, self.turn_gen = 0, [0, 0.0]  # номер хода; токены и секунды генерации за ход
        ui.on_recall = self.rollback
        self.stats = {"calls": 0, "prompt": 0, "completion": 0, "tools": Counter(), "start": time.time()}
        self.env = {"working_directory": str(root), "os": platform.platform(),
                    "shell": os.environ.get("COMSPEC") or os.environ.get("SHELL", "sh"),
                    "date": time.strftime("%Y-%m-%d")}

    @staticmethod
    def slim(messages, keep=6, limit=600):
        """Маленькое окно: старые результаты инструментов урезаются на каждом запросе, чтобы не забивать контекст."""
        out = []
        for i, m in enumerate(messages):
            if m["role"] == "tool" and i < len(messages) - keep and len(m["content"]) > limit:
                m = {**m, "content": m["content"][:limit] + f"\n... [{len(m['content']) - limit} chars of old output omitted]"}
            out.append(m)
        return out

    @staticmethod
    def chars(messages):
        return sum(len(str(m.get("content", ""))) + 8 for m in messages)

    def maybe_compact(self, messages):
        """Большое окно (например 250k): историю НЕ режем на каждом запросе. Любое изменение старых сообщений
        сдвигает префикс промпта, и Ollama приходится заново считать весь контекст вместо того, чтобы взять его из
        кэша. Поэтому ждём, пока контекст заполнится на ~85%, и сжимаем один раз сразу до ~55%:
        сначала старые результаты инструментов, потом самые старые ходы целиком."""
        lim = int(self.info.get("context_limit") or 0)
        if lim < 32768 or not self.ctx_used:
            return
        room = lim - int(self.info["limits"].get("max_new_tokens", 4096))
        cpt = max(1.0, self.cpt)
        est = self.ctx_used + (self.chars(messages) - self.ctx_chars) / cpt
        if est < room * 0.85:
            return
        target, before, dropped = room * 0.55, est, 0
        for m in messages[:-10]:
            if m["role"] == "tool" and len(m["content"]) > 800:
                cut = len(m["content"]) - 800
                m["content"] = m["content"][:800] + f"\n... [{cut} chars of old output removed to free context]"
                est -= (cut - 60) / cpt
        if est > target:
            users = [i for i, m in enumerate(messages) if m["role"] == "user"]
            cut_to = 0
            for j in users[1:]:  # последний ход остаётся всегда
                if est <= target:
                    break
                est -= self.chars(messages[cut_to:j]) / cpt
                cut_to = j
            if cut_to:
                dropped = cut_to
                del messages[:cut_to]
                messages.insert(0, {"role": "user", "content": (
                    f"[The earlier part of this conversation ({cut_to} messages) was removed to free context. "
                    "Continue from the messages below; re-read files or use memory_read if you need old details.]")})
        self.ctx_used, self.ctx_chars = int(est), self.chars(messages)
        console.print(f"[dim]↻ контекст сжат: ~{ktok(before)} → ~{ktok(est)} ток из {ktok(lim)}"
                      + (f" (удалено старых сообщений: {dropped})" if dropped else " (урезаны старые результаты инструментов)")
                      + "[/]")
        self.save_state()

    def inject_queue(self, messages):
        """Сообщения, набранные пользователем, пока модель работала, добавляются в разговор перед ближайшим
        обращением к ней. Если обращений больше не будет (ход закончился), они пойдут отдельными ходами."""
        for it in self.ui.take_injections():
            console.print(Text.assemble(("↳ ", "bold green"), (clip(it["text"], 300), ""), ("  (добавлено в ход)", "dim")))
            m = {"role": "user", "content": "[The user sent a new message while you were working. Take it into account "
                 "now: adjust your plan, answer it, or finish the current work first.]\n" + paste.expand(it["text"], it.get("attach"))}
            if it.get("images"):
                m["images"] = it["images"]
            messages.append(m)

    def prune_images(self, messages):
        """Картинки остаются только в последних max_images сообщениях (остальные - заглушкой): они дорого стоят в токенах
        и в каждом запросе уходили бы по сети заново."""
        keep = max(1, int(self.info.get("max_images", 4)))
        with_img = [m for m in messages if m.get("images")]
        for m in with_img[:-keep]:
            n = len(m.pop("images"))
            m["content"] = str(m["content"]) + f"\n[{n} image(s) removed from context to save space]"
        keep_a = max(1, int(self.info.get("max_audios", 2)))
        with_aud = [m for m in messages if m.get("audios")]
        for m in with_aud[:-keep_a]:
            n = len(m.pop("audios"))
            m["content"] = str(m["content"]) + f"\n[{n} audio clip(s) removed from context to save space]"

    def rollback(self, rec):
        """↑ после стопа вернул сообщение на правку: убираем из контекста этот прерванный ход целиком,
        чтобы исправленное сообщение не дублировало старое. Только если после него ничего не запускалось."""
        if self.ui.busy or rec.get("turn") != self.turn_id:
            return False
        idx = next((i for i, m in enumerate(self.messages) if m is rec["first"]), None)
        if idx is None:  # ход уже вытеснен сжатием контекста
            return False
        del self.messages[idx:]
        self.ctx_used = 0
        self.save_state()
        return True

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

    def call_model(self, agent, messages):
        """Запрос к модели. Временные сбои (сеть, 5xx, занято) переживаются: повторы, затем пауза до /resume."""
        ui, delay, tries = self.ui, 2, 0
        small = int(self.info.get("context_limit") or 0) < 32768
        while True:
            ui.check()
            g = {"agent": agent, "model": self.info["model"], "phase": "wait", "n": 0, "tps": 0.0,
                 "t0": time.time(), "t_first": None, "prompt_est": 0}

            def on_event(ev, g=g):
                t = ev.get("t")
                if t == "start":
                    g["model"], g["prompt_est"] = ev.get("model", g["model"]), ev.get("prompt_est", 0)
                elif t == "gen_start":
                    g["phase"], g["t0"] = "prompt", time.time()
                elif t == "tok":
                    el = float(ev.get("el") or 0.0)
                    g["phase"], g["n"] = "gen", ev["n"]
                    if g["t_first"] is None:
                        g["t_first"] = time.time() - el
                    g["tps"] = ev["n"] / el if el > 0.3 else 0.0
                else:
                    return  # ping: сервер жив
                ui.gen_changed()

            try:
                with ui.working(f"{agent} · ждёт модель", g):
                    return self.api.chat(agent, self.slim(messages) if small else messages, self.env, ui.cancel, on_event)
            except ApiError as e:
                if not e.transient:
                    raise
                tries += 1
                if tries > 4:
                    if not ui.interactive:
                        raise
                    ui.pause()
                    console.print(f"[red]⏸ сервер не отвечает: {escape(str(e))}\n"
                                  f"  /resume - повторить запрос, /stop - отменить[/]")
                    ui.wait_resume()
                    tries, delay = 0, 2
                    continue
                wait = e.retry_after or delay
                delay = min(delay * 2, 20)
                console.print(f"[yellow]⚠ {escape(str(e))} - повтор {tries}/4 через {wait} с[/]")
                ui.sleep(wait)

    def loop(self, agent, messages, max_steps):
        ui = self.ui
        seen, step, bad = [], 0, 0
        while step < max_steps:
            ui.check()
            ui.wait_resume()  # пауза действует между шагами
            step += 1
            main = messages is self.messages
            if main:
                self.maybe_compact(messages)
                self.prune_images(messages)
                if messages[-1]["role"] == "tool":  # ход в разгаре: сообщения из очереди уходят модели прямо сейчас
                    self.inject_queue(messages)
            r = self.call_model(agent, messages)
            self.last_usage = u = r.get("usage") or {}
            if main:  # по ответу сервера знаем, сколько занимает контекст, и калибруем оценку для сжатия
                self.ctx_used = u.get("ctx_used") or u.get("prompt_tokens", 0)
                self.ctx_chars, self.cpt = self.chars(messages), u.get("cpt") or self.cpt
            self.turn_gen[0] += u.get("gen_tokens", 0)
            self.turn_gen[1] += u.get("gen_seconds", 0.0)
            self.stats["calls"] += 1
            self.stats["prompt"] += u.get("prompt_tokens", 0)
            self.stats["completion"] += u.get("completion_tokens", 0)
            messages.append({"role": "assistant", "content": r["text"] or "(no output)"})
            calls = r["tool_calls"]
            self.say(r["content"], final=not calls and not r["error"])
            if r["error"]:
                # ошибка формата/обрыв/пустой ответ: сообщаем модели и даём исправиться, а не падаем
                bad += 1
                step -= 1  # такие ответы не тратят лимит шагов, но ограничены счётчиком bad
                self.ex.out(Text(f"! {r['error']} ({bad}/{MAX_BAD})", "red"))
                messages.append({"role": "tool", "name": "system", "content": r["error"]})
                if bad >= MAX_BAD:
                    msg = (f"(stopped: the model gave {bad} invalid replies in a row. The context is kept - "
                           f"write «continue» to try again, or rephrase the task)")
                    self.ex.out(Text(msg, "red"))
                    return msg
                continue
            bad = 0
            if not calls:
                return r["content"] or "(empty answer)"
            call = calls[0]
            name, args = call["name"], call["arguments"]
            sig = (name, json.dumps(args, sort_keys=True))
            self.stats["tools"][name] += 1
            summary = escape(str(next(iter(args.values()), ""))[:80].replace("\n", " ")) if args else ""
            self.ex.out(f"[bold cyan]●[/] [bold]{name}[/]([dim]{summary}[/])")
            ui.set_status(f"{name}…")
            if seen.count(sig) >= 2:
                result = "ERROR: you already made this exact call twice. Try a different approach or finish."
            else:
                result = self.ex.run(name, args)
            seen.append(sig)
            preview = "\n".join(l[:160] for l in result.splitlines()[:5])
            style = "red" if result.startswith("ERROR") else "dim"
            self.ex.out(Text("  ⎿ " + preview.replace("\n", "\n    "), style))
            tool_msg = {"role": "tool", "name": name, "content": result}
            imgs = self.ex.take_images()
            if imgs:
                tool_msg["images"] = imgs
            auds = self.ex.take_audios()
            if auds:
                tool_msg["audios"] = auds
            messages.append(tool_msg)
        if self.ex.depth == 0 and ui.ask(f"Достигнут лимит шагов ({max_steps}). Продолжить ещё столько же?",
                                         "choice", "yn", "n")[0] == "y":
            return self.loop(agent, messages, max_steps)
        return "(stopped: max steps reached)"

    # ---- ход агента
    def header(self, started, echo):
        console.print()
        if echo:
            console.print(Text.assemble(("› ", "bold green"), (clip(echo, 300), "")))
        console.print(Rule(Text.assemble(("ответ ", "bold cyan"), (fmt_dt(started), "cyan"),
                                         (f" · {self.info['model']}", "dim")), style="cyan", align="left"))

    def show_usage(self):
        u = self.last_usage
        if not u or "tokens_today" not in u:
            return
        line = f"tokens today: {u['tokens_today']}/{u['tokens_per_day']}"
        lim, used = u.get("context_limit"), u.get("ctx_used") or u.get("prompt_tokens", 0)
        if lim:
            line += f" · контекст: {ktok(used)}/{ktok(lim)} ({100 * used / lim:.0f}%)"
        n, sec = self.turn_gen
        if n and sec > 0:
            line += f" · генерация: {n} ток · {n / sec:.1f} ток/с · {fmt_dur(sec)}"
        console.print(f"[dim]{line}  (/stats for details)[/]")
        if lim and lim < 32768 and used / lim >= 0.85:
            console.print("[yellow]⚠ контекст почти заполнен: старые сообщения отбрасываются, и модель может потерять "
                          "задачу. Важное сохраните в память (/memory add ...), затем /clear.[/]")

    def refresh_env(self):
        """Что агент знает о проекте: заметки .MiniCode/instructions.md и память проекта."""
        p = self.proj
        self.env["project"] = f"yes ({PROJECT_DIR} enabled)" if p else "no"
        for k in ("project_instructions", "project_memory"):
            self.env.pop(k, None)
        if p:
            try:
                if p.instructions():
                    self.env["project_instructions"] = p.instructions()
                notes = "\n".join(f"[{e['id']}] {e['text']}" for e in reversed(p.memory.list()))[:1200]
                if notes:
                    self.env["project_memory"] = "\n" + notes
            except Exception:
                pass

    def save_state(self):
        if self.proj:
            try:
                self.proj.save_context(self.messages, self.ex.todos)
            except Exception as e:
                console.print(f"[dim]не удалось сохранить контекст: {escape(str(e))}[/]")

    def turn(self, item):
        text = item["text"]
        started, t0 = datetime.now(), time.time()
        self.turn_id += 1
        self.turn_gen = [0, 0.0]
        self.header(started, text if item.get("echo") else None)
        self.refresh_env()
        first = {"role": "user", "content": paste.expand(text, item.get("attach"))}
        if item.get("images"):
            first["images"] = item["images"]
        self.messages.append(first)
        mark = "✓ завершено"
        try:
            self.loop("main", self.messages, self.info["settings"]["max_steps"])
            self.show_usage()
        except (Cancelled, KeyboardInterrupt):
            mark = "■ прервано"
            if self.messages[-1]["role"] == "assistant":
                self.messages.append({"role": "tool", "name": "system", "content": "Interrupted by user."})
            if self.ui.cancel_reason == "stop":  # остановил пользователь (не /now): ↑ вернёт сообщение на правку
                self.ui.stopped = {"text": text, "images": item.get("images"), "attach": item.get("attach"),
                                   "first": first, "turn": self.turn_id}
                console.print("[dim]↑ вернёт это сообщение в строку ввода на правку[/]")
        except ApiError as e:
            mark = "✗ ошибка сервера"
            console.print(f"[red]server error: {escape(str(e))}[/]\n"
                          f"[dim]сообщение осталось в контексте: напишите «продолжай», когда сервер будет доступен[/]")
        except Exception as e:  # рабочий поток не должен умирать из-за неожиданной ошибки
            mark = "✗ внутренняя ошибка"
            console.print(f"[red]internal error: {escape(type(e).__name__)}: {escape(str(e))}[/]")
        finally:
            self.save_state()
            console.print(Rule(Text(f"{mark} · {datetime.now():%H:%M:%S} · {fmt_dur(time.time() - t0)}", "dim"),
                               style="dim", align="right"))

    # ---- проект
    def open_project(self, root):
        """Папка уже проект - загрузить; нет - спросить разрешения создать .MiniCode (один раз)."""
        ui = self.ui
        self.proj = None
        p = Project(root)
        if p.exists:
            p.touch()
            self.proj = p
        elif not is_declined(root) and root != Path.home():
            console.print(f"[bold]Проект?[/] Папка {escape(str(root))} ещё не отмечена как проект MiniCode.\n"
                          f"[dim]Если согласны, создам в ней скрытую папку {PROJECT_DIR}: настройки, сохранённый контекст, "
                          f"запомненные разрешения и память проекта. Файлы проекта она не затрагивает.[/]")
            ans = ui.ask("Считать папку проектом?", "choice", "yna", "y",
                         labels={"y": "Да", "n": "Не сейчас", "a": "Никогда здесь"})[0]
            if ans == "y":
                p.create(self.info["client"])
                self.proj = p
                console.print(f"[green]проект создан[/] ({PROJECT_DIR})")
            elif ans == "a":
                set_declined(root, True)
                console.print("[dim]больше не спрашиваю для этой папки (создать вручную: /project init)[/]")
        self.ex.proj = self.proj
        if self.proj:
            msgs, todos = self.proj.load_context()
            self.messages, self.ex.todos = msgs, todos
            if msgs:
                console.print(f"[dim]↺ восстановлен контекст проекта: {len(msgs)} сообщений · /clear - начать заново[/]")

    # ---- работа с очередью и рабочий поток
    def worker(self):
        ui = self.ui
        while True:
            item = ui.next_item()
            if item is None:
                return
            try:
                text = item["text"]
                if text.startswith("/"):
                    cmd, _, arg = text.partition(" ")
                    self.run_command(cmd, arg.strip())
                else:
                    self.turn(item)
            except Exception as e:
                console.print(f"[red]internal error: {escape(type(e).__name__)}: {escape(str(e))}[/]")
            finally:
                ui.finish()

    def enqueue(self, item, slot=None):
        """slot: позиция в очереди (сообщение, которое правили, возвращается на своё место, а не в конец)."""
        ui = self.ui
        with ui.cond:
            waiting = ui.busy or bool(ui.queue) or ui.paused
            item["echo"] = bool(item.get("echo")) or waiting
            if slot is None:
                ui.queue.append(item)
                n = len(ui.queue)
            else:
                slot = max(0, min(slot, len(ui.queue)))
                ui.queue.insert(slot, item)
                n = slot + 1
            ui.cond.notify_all()
        if waiting:
            console.print(f"[dim]⏳ в очереди #{n} · ↑ изменить · /now отправить сразу · /queue[/]")
        ui.invalidate()

    # ---- команды
    def apply_info(self):
        """Сведения о сервере и модели нужны инструментам (vision, звук, лимиты) и вставке картинок."""
        i = self.info
        self.ui.vision_ok = bool(i.get("vision"))
        self.ex.info = i
        self.ex.whisper_model = os.environ.get("MINICODE_WHISPER_MODEL") or i.get("whisper_model") or "small"

    def media_line(self):
        c = media.capabilities()
        audio = ("нативно (модель слышит)" if self.info.get("audio")
                 else f"через {c['whisper']}" if c["whisper"] else "нет распознавания речи (pip install faster-whisper)")
        video = ("кадры + звук" if c["ffmpeg"] and self.info.get("vision") else "только звук и сведения" if c["ffmpeg"]
                 else "нет ffmpeg (установите ffmpeg или pip install imageio-ffmpeg)")
        try:
            import ddgs  # noqa: F401
            srch = "DuckDuckGo (ddgs)"
        except ImportError:
            try:
                import duckduckgo_search  # noqa: F401
                srch = "DuckDuckGo (ddgs)"
            except ImportError:
                srch = "резервные движки (pip install ddgs - надёжнее)"
        try:
            import trafilatura  # noqa: F401
            parser = "trafilatura"
        except ImportError:
            parser = "встроенный (pip install trafilatura - точнее)"
        return f"звук: {audio} · видео: {video}\nпоиск: {srch} · разбор страниц: {parser}"

    def banner(self):
        i = self.info
        u, lim = i["usage_today"], i["limits"]
        console.print(f"[bold]MiniCode[/] · client [cyan]{i['client']}[/] · model [cyan]{escape(i['model'])}[/]")
        console.print(f"[dim]dir: {self.ex.root}\n"
                      f"tokens today: {u['tokens']}/{lim['tokens_per_day']} · "
                      f"контекст: {ktok(i.get('context_limit'))} ток · фото: {'да' if i.get('vision') else 'нет'}\n"
                      f"{self.media_line()}\n"
                      f"tools: {', '.join(i['agents']['main'])}\n"
                      f"/help - команды · / - подсказки · Esc - стоп · ↑ - правка очереди/история[/]\n")

    def clear(self):
        self.messages.clear()
        self.ex.todos.clear()
        if self.proj:
            self.proj.clear_context()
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
        self.ui.dirname = p.name or "/"
        self.messages = []  # старый контекст относится к другой папке (сохранённый остаётся в его .MiniCode)
        self.ex.todos = []
        console.print(f"[dim]working directory: {escape(str(p))}[/]")
        self.open_project(p)

    def show_stats(self, only_limits=False):
        self.info = self.api.info()
        self.apply_info()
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
        t.add_row("Queued messages", str(len(self.ui.queue)))
        t.add_row("Auto-approve", "ON" if self.ex.auto else "OFF")
        console.print(t)

    HELP = (
        "[bold]Разговор[/]\n"
        "  /clear, clear, /new   очистить контекст, начать новый разговор\n"
        "  /cd <путь>            сменить рабочую папку агента (контекст очищается)\n"
        "  /pwd                  показать рабочую папку\n"
        "  /exit, exit, quit     выйти (Ctrl+D тоже)\n"
        "[bold]Очередь и управление[/]\n"
        "  (просто текст)        пока агент работает - встаёт в очередь\n"
        "  /queue                показать очередь\n"
        "  /now [N | текст]      отправить сейчас: прервать текущий шаг и выполнить (N - номер из очереди)\n"
        "  /pause, /resume       пауза после текущего шага / продолжить\n"
        "  /stop (Esc)           прервать текущую работу\n"
        "  /edit N, /drop N      вернуть в строку ввода / удалить сообщение из очереди\n"
        "  /clearq               очистить очередь\n"
        "[bold]Фото[/]\n"
        "  /image <файл> [вопрос]  показать модели картинку (если модель видит фото; сама модель смотрит файлы и URL инструментом view_image)\n"
        "  /paste [вопрос]       отправить то, что лежит в буфере обмена: картинку, скопированные файлы или текст\n"
        "  /audio, /video <файл> [вопрос]  дать модели послушать запись / посмотреть видео (кадры и речь)\n"
        "  /doctor               что умеет эта установка: ffmpeg, распознавание речи, поиск, PDF, зрение и слух модели\n"
        "[bold]Память и проект[/]\n"
        "  /memory               долгая память: заметки аккаунта (на сервере) и проекта; модель читает и пишет их сама\n"
        "  /memory add|edit|del  править заметки (/memory project ... - память проекта)\n"
        "  /project [init]       состояние проекта; init - создать скрытую папку .MiniCode\n"
        "  /permissions          запомненные разрешения проекта (del N / clear)\n"
        "[bold]Информация[/]\n"
        "  /stats, /usage        аккаунт, лимиты, настройки и статистика сессии\n"
        "  /limits  /tools  /todos  /help\n"
        "[bold]Агент[/]\n"
        "  /plan <задача>        план от субагента в отдельном контексте\n"
        "  /auto                 автоподтверждение записи и команд вкл/выкл\n"
        "  /mouse                мышь вкл/выкл (выкл - обычное выделение текста в терминале)\n"
        "[bold]Клавиши[/]\n"
        "  /                     подсказки команд (↑↓ или Tab - выбор, Enter - вставить/выполнить, клик мышью)\n"
        "  ↑                     на пустой строке: правка последнего сообщения очереди; ещё ↑ - предыдущего; "
        "если очередь пуста - правка сообщения, прерванного стопом (контекст откатывается до него)\n"
        "  Ctrl+P / Ctrl+N       история прошлых сообщений (↑↓ листают историю, если в client_config.json arrow_history=true)\n"
        "  t                     пока модель работает: показать/спрятать поле ввода (Ctrl+T прячет). Набранное попадает в очередь и "
        "уходит модели при ближайшем обращении к ней, не дожидаясь конца хода; в очереди его можно править (↑, клик ⏳N), "
        "удалить (✕, /drop N, Delete на сообщении, взятом на правку)\n"
        "  Вставка текста с переносами строк не отправляет сообщение; Alt+Enter, Ctrl+J, «\\»+Enter   новая строка\n"
        "  Ctrl+V / Alt+V        вставить из буфера обмена: картинка -> метка [Image #1], скопированные файлы -> пути "
        "(на Windows Ctrl+V перехватывает сам терминал: для картинок жмите Alt+V или /paste)\n"
        "  Вставка длинного текста сворачивается в метку [Pasted text #1 +40 lines] (модели уходит целиком); "
        "путь к файлу (перетащите файл в окно) вставляется как путь, а картинка - как метка [Image #2: имя.png]; "
        "Backspace сразу после метки стирает её целиком\n"
        "  Esc                   стоп (на вопросе «Allow…?» - отказ)\n"
        "  Ctrl+C                очистить строку / стоп; дважды - выход\n"
        "[bold]Мышь[/]\n"
        "  кнопки в нижней панели (Пауза, Стоп, Да/Нет/Всегда), клик по сообщению в очереди - вернуть на правку, "
        "клик по пункту меню подсказок, клик по тексту - переместить курсор\n"
        "[dim]Любой другой текст - задача для агента.[/]")

    def cmd_image(self, arg):
        """/image <файл> [вопрос]: сообщение с картинкой встаёт в очередь как обычное."""
        if not self.info.get("vision"):
            console.print("[yellow]модель не работает с фото (vision выключен на сервере: config.json → vision)[/]")
            return
        m = re.match(r"""^\s*(?:"([^"]+)"|'([^']+)'|(\S+))\s*(.*)$""", arg, re.S)
        if not m:
            console.print("usage: /image <файл> [вопрос]")
            return
        raw = m.group(1) or m.group(2) or m.group(3)
        path = Path(os.path.expanduser(raw))
        path = (path if path.is_absolute() else self.ex.root / path).resolve()
        try:
            if path.suffix.lower() not in IMAGE_EXT or not path.is_file():
                raise ToolError(f"не картинка или файла нет: {path}")
            b64, dims, size = image_to_b64(path.read_bytes(), path.name)
        except (ToolError, OSError) as e:
            console.print(f"[red]{escape(str(e))}[/]")
            return
        text = m.group(4).strip() or "Describe this image."
        console.print(f"[dim]🖼 {escape(path.name)} ({dims}, {size // 1024} KB)[/]")
        self.enqueue({"text": text, "images": [b64]})

    def cmd_paste(self, arg):
        """/paste [вопрос]: то, что лежит в буфере обмена (картинка, скопированные файлы, текст), уходит сообщением."""
        err = ""
        try:
            got = paste.clipboard_image()
        except paste.PasteError as e:
            got, err = None, str(e)
        q = arg.strip()
        imgs, extra = [], []
        files = got if isinstance(got, list) else []
        if got is not None and not isinstance(got, list):
            if not self.info.get("vision"):
                console.print("[yellow]модель не работает с фото (vision выключен на сервере)[/]")
                return
            try:
                b64, dims, size = image_to_b64(paste.image_to_png(got), "clipboard.png")
            except (ToolError, OSError, ValueError) as e:
                console.print(f"[red]{escape(str(e))}[/]")
                return
            imgs.append(b64)
            console.print(f"[dim]🖼 картинка из буфера обмена ({dims}, {size // 1024} KB)[/]")
        for p in files:
            if p.suffix.lower() in IMAGE_EXT and p.is_file() and self.info.get("vision"):
                try:
                    imgs.append(image_to_b64(p.read_bytes(), p.name)[0])
                    console.print(f"[dim]🖼 {escape(p.name)}[/]")
                    continue
                except (ToolError, OSError):
                    pass
            extra.append(paste.path_text(p, self.ex.root))
        text = ""
        if not imgs and not extra:
            text = paste.clipboard_text() or ""
            if not text:
                console.print(f"[yellow]{escape(err or 'в буфере обмена нет ни картинки, ни файлов, ни текста')}[/]")
                return
        body = "\n".join(x for x in (q, " ".join(extra), text) if x) or ("Describe this image." if imgs else "")
        item = {"text": body}
        if imgs:
            item["images"] = imgs
        self.enqueue(item)

    def cmd_media(self, kind, arg):
        """/audio и /video <файл> [вопрос]: сообщение для модели с путём к файлу; смотрит и слушает она сама инструментами."""
        m = re.match(r"""^\s*(?:"([^"]+)"|'([^']+)'|(\S+))\s*(.*)$""", arg, re.S)
        if not m:
            console.print(f"usage: /{kind} <файл> [вопрос]")
            return
        raw = m.group(1) or m.group(2) or m.group(3)
        path = Path(os.path.expanduser(raw))
        path = (path if path.is_absolute() else self.ex.root / path).resolve()
        if not path.is_file():
            console.print(f"[red]файла нет: {escape(str(path))}[/]")
            return
        if kind == "video" and path.suffix.lower() not in media.VIDEO_EXT:
            console.print("[yellow]расширение не похоже на видео, но попробуем[/]")
        rel = paste.path_text(path, self.ex.root)
        q = m.group(4).strip()
        tool = "view_video" if kind == "video" else "listen_audio"
        default = ("Look at this video and describe what happens, including what is said." if kind == "video"
                   else "Listen to this recording and give me the transcript and a short summary.")
        self.enqueue({"text": f"{q or default}\n\nFile: {rel} (use the {tool} tool)"})

    def cmd_doctor(self):
        c = media.capabilities()
        i = self.info
        t = Table(title="Возможности", show_header=True, header_style="bold")
        t.add_column("Что"), t.add_column("Состояние"), t.add_column("Как включить")
        ok = lambda v: "[green]да[/]" if v else "[red]нет[/]"  # noqa: E731

        def have(mod):
            try:
                __import__(mod)
                return True
            except Exception:
                return False
        t.add_row("Модель видит изображения", ok(i.get("vision")), "config.json сервера: vision")
        t.add_row("Модель слышит звук сама", ok(i.get("audio")), "backend=openai и audio=true (llama.cpp / vLLM)")
        t.add_row("Возможности модели (по данным сервера)", ", ".join(i.get("model_capabilities") or []) or "-", "")
        t.add_row("ffmpeg (видео, звук)", ok(c["ffmpeg"]), "установить ffmpeg или pip install imageio-ffmpeg")
        t.add_row("ffprobe (сведения о медиа)", ok(c["ffprobe"]), "идёт вместе с ffmpeg (запасной путь есть)")
        t.add_row("Распознавание речи", c["whisper"] or "[red]нет[/]", "pip install faster-whisper")
        t.add_row("Pillow (картинки, буфер обмена)", ok(c["pillow"]), "pip install pillow")
        t.add_row("Поиск DuckDuckGo (ddgs)", ok(have("ddgs") or have("duckduckgo_search")), "pip install ddgs")
        t.add_row("Разбор страниц trafilatura", ok(have("trafilatura")), "pip install trafilatura (иначе встроенный разбор)")
        t.add_row("Чтение PDF (pypdf)", ok(have("pypdf")), "pip install pypdf")
        t.add_row("Сжатие запросов к серверу", ok(self.api.gzip), "включено, если сервер новый")
        t.add_row("Модель распознавания речи", self.ex.whisper_model, "MINICODE_WHISPER_MODEL=tiny|base|small|medium|large-v3")
        console.print(t)

    def show_queue(self):
        q = list(self.ui.queue)
        if not q:
            console.print("[dim]очередь пуста[/]")
        for i, it in enumerate(q, 1):
            console.print(f"[yellow]{i}.[/] {escape(clip(it['text'].replace(chr(10), ' ⏎ '), 150))}")

    def print_notes(self, scope):
        notes = self.ex.memory_store(scope).list()
        console.print(f"[bold]{'Память аккаунта (на сервере, во всех проектах)' if scope == 'account' else 'Память проекта'}[/]"
                      f" - {len(notes)}")
        for e in notes:
            console.print(f"  [yellow]#{e['id']}[/] {escape(e['text'])}  "
                          f"[dim]({e.get('by', '?')}, {e.get('updated', '')[:16].replace('T', ' ')})[/]")

    def cmd_memory(self, arg):
        words = arg.split(None, 1)
        scope, explicit = "account", False
        if words and words[0].lower() in ("project", "proj", "p"):
            scope, explicit = "project", True
            arg = words[1] if len(words) > 1 else ""
        action, _, rest = arg.strip().partition(" ")
        action, rest = action.lower(), rest.strip()
        prefix = "/memory " + ("project " if scope == "project" else "")
        if action in ("", "list"):
            for sc in ([scope] if explicit else ["account", "project"]):
                try:
                    self.print_notes(sc)
                except ToolError as e:
                    if explicit or sc == "account":
                        console.print(f"[dim]{escape(str(e))}[/]")
            console.print("[dim]/memory add <текст> · /memory edit <id> · /memory del <id> · те же с «project» "
                          "(/memory project add ...)[/]")
            return
        store = self.ex.memory_store(scope)
        if action == "add":
            if not rest:
                console.print(f"usage: {prefix}add <текст заметки>")
            else:
                console.print(f"[green]сохранено[/] #{store.add(rest, 'user')['id']}")
        elif action in ("edit", "update"):
            idp, _, text = rest.partition(" ")
            if not idp.isdigit():
                console.print(f"usage: {prefix}edit <id> [новый текст]")
            elif text.strip():
                store.update(int(idp), text, "user")
                console.print(f"[green]обновлено[/] #{idp}")
            else:  # без текста: кладём заметку в строку ввода, пользователь правит и жмёт Enter
                cur = next((e["text"] for e in store.list() if e["id"] == int(idp)), None)
                if cur is None:
                    console.print(f"[red]нет заметки #{idp}[/]")
                else:
                    self.ui.prefill = f"{prefix}edit {idp} {cur}"
                    console.print("[dim]текст заметки в строке ввода: исправьте и нажмите Enter[/]")
        elif action in ("del", "delete", "rm"):
            if not rest.isdigit():
                console.print(f"usage: {prefix}del <id>")
            else:
                store.delete(int(rest))
                console.print(f"[dim]удалено #{rest}[/]")
        else:
            console.print("usage: /memory [project] [add <текст> | edit <id> [текст] | del <id>]")

    def cmd_project(self, arg):
        root = self.ex.root
        if arg.strip().lower() == "init":
            if self.proj:
                console.print("[dim]папка уже проект[/]")
                return
            p = Project(root)
            p.create(self.info["client"])
            set_declined(root, False)
            self.proj, self.ex.proj = p, p
            console.print(f"[green]проект создан[/] ({PROJECT_DIR})")
            return
        if not self.proj:
            console.print(f"Папка {escape(str(root))} не проект. [dim]/project init - создать {PROJECT_DIR}[/]")
            return
        d, pr = self.proj.read("project.json", {}), self.proj.perms()
        console.print(f"[bold]Проект[/] {escape(str(root))}\n"
                      f"  создан: {d.get('created', '?')} · открыт: {d.get('last_opened', '?')}\n"
                      f"  данные: {escape(str(self.proj.dir))}\n"
                      f"  контекст: {len(self.messages)} сообщений · память проекта: {len(self.proj.memory.list())} заметок\n"
                      f"  разрешения: {len(pr['kinds'])} видов целиком, {len(pr['rules'])} точечных (/permissions)\n"
                      f"[dim]  заметки для агента можно писать в {PROJECT_DIR}/instructions.md[/]")

    def cmd_permissions(self, arg):
        if not self.proj:
            console.print("[dim]запоминание разрешений работает в проекте (/project init); сейчас они живут до выхода[/]")
            return
        words = arg.split()
        pr = self.proj.perms()
        items = [("kind", k) for k in pr["kinds"]] + [("rule", r) for r in pr["rules"]]
        if words and words[0] == "clear":
            self.proj.write("permissions.json", {"kinds": [], "rules": []})
            console.print("[dim]все запомненные разрешения удалены[/]")
        elif words and words[0] in ("del", "rm") and len(words) > 1 and words[1].isdigit() and 1 <= int(words[1]) <= len(items):
            typ, val = items[int(words[1]) - 1]
            (pr["kinds"] if typ == "kind" else pr["rules"]).remove(val)
            self.proj.write("permissions.json", pr)
            console.print("[dim]удалено[/]")
        else:
            if not items:
                console.print("[dim]запомненных разрешений нет[/]")
            for i, (typ, val) in enumerate(items, 1):
                what = f"все {val}" if typ == "kind" else f"{val['kind']}: {val['match']}"
                console.print(f"[yellow]{i}.[/] {escape(what)}")
            console.print("[dim]/permissions del N · /permissions clear · правила с * можно писать в "
                          f"{PROJECT_DIR}/permissions.json вручную[/]")

    def run_command(self, cmd, arg):
        """Выполняет команду, не давая исключению убить интерфейс."""
        try:
            return self.command(cmd, arg)
        except Cancelled:
            console.print("[yellow]прервано[/]")
        except (ApiError, ToolError) as e:
            console.print(f"[red]{escape(str(e))}[/]")
        except KeyboardInterrupt:
            console.print("\n[yellow]interrupted[/]")
        except Exception as e:
            console.print(f"[red]{escape(type(e).__name__)}: {escape(str(e))}[/]")
        return True

    def command(self, cmd, arg):
        """-> False, если нужно выйти."""
        ui = self.ui
        cmd = resolve_cmd(cmd) or cmd
        if cmd == "/exit":
            return False
        if cmd == "/help":
            console.print(self.HELP)
        elif cmd == "/clear":
            self.clear()
        elif cmd == "/cd":
            self.set_dir(arg.strip("\"'"))
        elif cmd == "/pwd":
            console.print(str(self.ex.root))
        elif cmd == "/auto":
            self.ex.auto = not self.ex.auto
            console.print(f"auto-approve: {'ON' if self.ex.auto else 'OFF'}")
        elif cmd == "/stats":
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
                started = datetime.now()
                console.print(Rule(Text.assemble(("план ", "bold magenta"), (fmt_dt(started), "magenta")),
                                   style="magenta", align="left"))
                plan = self.spawn("planner", arg)
                console.print(Markdown(plan))
                if ui.ask("Выполнить этот план основным агентом?", "choice", "yn", "n")[0] == "y":
                    self.turn({"text": f"Execute this plan:\n{plan}\n\nOriginal task: {arg}", "echo": False})
        elif cmd == "/queue":
            self.show_queue()
        elif cmd == "/now":
            if arg.isdigit():
                item = ui.pop_queue(int(arg) - 1)
            elif arg:
                item = {"text": arg}
            else:
                item = ui.pop_queue(0)
            if item is None:
                console.print("[dim]нечего отправлять: очередь пуста или нет такого номера[/]")
            else:
                item["echo"] = True
                ui.send_now(item)
                console.print("[yellow]⏩ отправляю сразу[/]" + (" (текущий шаг прерван)" if ui.busy else ""))
        elif cmd == "/pause":
            ui.pause()
            console.print("[yellow]⏸ пауза: остановлюсь после текущего шага · /resume - продолжить[/]")
        elif cmd == "/resume":
            ui.resume()
            console.print("[green]▶ продолжаю[/]")
        elif cmd == "/stop":
            ui.stop()
        elif cmd in ("/edit", "/drop"):
            if not arg.isdigit() or not 1 <= int(arg) <= len(ui.queue):
                console.print(f"usage: {cmd} <N> (1..{len(ui.queue)}), список: /queue")
            elif cmd == "/edit":
                ui.edit_queue(int(arg) - 1)
                console.print("[dim]сообщение вернулось в строку ввода[/]")
            else:
                ui.pop_queue(int(arg) - 1)
                console.print("[dim]удалено из очереди[/]")
        elif cmd == "/clearq":
            with ui.cond:
                n, ui.queue = len(ui.queue), []
            ui.invalidate()
            console.print(f"[dim]очередь очищена ({n})[/]")
        elif cmd == "/image":
            self.cmd_image(arg)
        elif cmd == "/paste":
            self.cmd_paste(arg)
        elif cmd in ("/audio", "/video"):
            self.cmd_media(cmd[1:], arg)
        elif cmd == "/doctor":
            self.cmd_doctor()
        elif cmd == "/memory":
            self.cmd_memory(arg)
        elif cmd == "/project":
            self.cmd_project(arg)
        elif cmd == "/permissions":
            self.cmd_permissions(arg)
        elif cmd == "/mouse":
            ui.mouse = not ui.mouse
            console.print(f"mouse: {'ON' if ui.mouse else 'OFF (можно выделять текст мышью)'}")
        else:
            console.print("unknown command, /help")
        return True

    # ---- ввод
    def handle_line(self, line):
        """Строка из поля ввода (prompt_toolkit). -> False, если нужно выйти."""
        ui = self.ui
        line = line.strip()
        # вложения строки ввода: метки [Image #n] -> картинки, [Pasted text #n] -> текст (разворачивается перед отправкой)
        imgs, used, lost = ui.att.collect(line)
        for t in lost:
            line = line.replace(t, "")
        if lost:
            console.print(f"[yellow]метка без вложения убрана из сообщения: {escape(', '.join(lost))} "
                          f"(вложения живут, пока метка не стёрта; из истории они не восстанавливаются)[/]")
            line = line.strip()
        edit_item, edit_slot = ui.take_edit()  # правили сообщение из очереди / прерванное: вернуть на то же место
        tok0 = line.split(None, 1)[0] if line else ""
        cmd = resolve_cmd(tok0) if line.startswith("/") else None
        q = ui.pending
        if q is not None and not (q["kind"] == "text" and cmd) and ui.answer(paste.expand(line, used)):
            return True
        if not line:
            return True
        low = line.lower()
        if low in ("exit", "quit", "q", ":q"):
            return False
        if low in ("clear", "cls"):
            line, tok0, cmd = "/clear", "/clear", "/clear"
        elif low in ("help", "?", "h"):
            line, tok0, cmd = "/help", "/help", "/help"
        if line.startswith("/") and not cmd and "/" not in tok0[1:]:
            near = [n for n in CMD_NAMES if n.startswith(tok0.lower())]
            console.print("[red]неизвестная команда[/]" + (f" · возможно: {', '.join(near)}" if near else "") + " · /help")
            return True
        if cmd:
            arg = paste.expand(line[len(tok0):].strip(), used)
            if cmd in DEFERRED:
                self.enqueue({"text": f"{cmd} {arg}".strip()})
            else:
                return self.run_command(cmd, arg)
            return True
        if q is not None:
            console.print("[dim]агент ждёт ответ на вопрос (y/n/a или кнопки): сообщение поставлено в очередь[/]")
        item = {"text": line}
        if used:
            item["attach"] = used
        if imgs:
            item["images"] = imgs
        elif edit_item is not None and edit_item.get("images") and not edit_item.get("attach"):
            item["images"] = edit_item["images"]  # картинка из /image: у неё нет метки в тексте
        self.enqueue(item, edit_slot)
        return True

    def repl(self, simple=False):
        self.banner()
        self.open_project(self.ex.root)
        if simple or not HAVE_PT or not (sys.stdin.isatty() and sys.stdout.isatty()):
            if not HAVE_PT:
                console.print("[yellow]prompt_toolkit не установлен: простой режим без очереди, подсказок и мыши "
                              "(pip install prompt_toolkit)[/]\n")
            return self.repl_simple()
        return self.repl_pt()

    def repl_simple(self):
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
                line = "/clear"
            elif low in ("help", "?", "h"):
                line = "/help"
            if line.startswith("/"):
                tok0, _, arg = line.partition(" ")
                cmd = resolve_cmd(tok0)
                if not cmd and "/" not in tok0[1:]:
                    console.print("unknown command, /help")
                elif cmd:
                    if self.run_command(cmd, arg.strip()) is False:
                        break
                else:
                    self.turn({"text": line, "echo": False})
            else:
                self.turn({"text": line, "echo": False})
            console.print()

    def repl_pt(self):
        ui = self.ui
        ui.interactive = True
        try:
            history = FileHistory(str(Path.home() / ".minicode_history"))
        except Exception:
            history = InMemoryHistory()
        session = PromptSession(
            message=ui.prompt_message, completer=SlashCompleter(self), complete_while_typing=True,
            complete_style=CompleteStyle.COLUMN, reserve_space_for_menu=8, history=history,
            key_bindings=build_keys(ui), bottom_toolbar=ui.toolbar, style=PT_STYLE, lexer=AttachLexer(),
            mouse_support=Condition(lambda: ui.mouse), refresh_interval=0.25, enable_history_search=False,
            auto_suggest=None)  # серых подсказок из прошлых сообщений нет
        session.default_buffer.on_text_insert += ui.mark_input  # для распознавания вставки (см. Enter в build_keys)
        session.app.ttimeoutlen = 0.1  # чтобы Esc срабатывал без заметной задержки
        ui.session = session
        worker = threading.Thread(target=self.worker, daemon=True)
        worker.start()
        try:
            with patch_stdout(raw=True):
                while True:
                    try:
                        line = session.prompt(ui.prompt_message, default=ui.take_prefill())
                    except EOFError:
                        break
                    except KeyboardInterrupt:
                        continue
                    if not self.handle_line(line):
                        break
                if ui.busy:
                    console.print("[dim]останавливаю агента…[/]")
        finally:
            with ui.cond:
                ui.quit = True
                ui.cond.notify_all()
            ui.cancel.set()
            worker.join(timeout=3)


def main():
    ap = argparse.ArgumentParser(description="MiniCode client")
    ap.add_argument("--server", help="http://IP:PORT")
    ap.add_argument("--key", help="API key")
    ap.add_argument("--config", default=str(Path(__file__).with_name("client_config.json")))
    ap.add_argument("--dir", default=".", help="working directory the agent may touch")
    ap.add_argument("--auto", action="store_true", help="approve writes/commands automatically")
    ap.add_argument("--unsafe", action="store_true", help="allow file access outside --dir")
    ap.add_argument("--simple", action="store_true", help="простой режим без prompt_toolkit (без очереди и подсказок)")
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
    app = App(api, info, Path(a.dir).expanduser().resolve(), a.auto, a.unsafe, Ui())
    app.ui.arrow_history = bool(cfg.get("arrow_history", False))
    app.ex.searx = os.environ.get("MINICODE_SEARXNG") or cfg.get("searxng_url")  # свой SearXNG - самый надёжный поиск
    try:
        app.repl(simple=a.simple)
    finally:
        app.ex.cleanup()  # убить фоновые команды


if __name__ == "__main__":
    main()
