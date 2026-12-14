#!/usr/bin/env python3
"""
MiniCode paste: вставка в строку ввода «как в Claude Code».

  * картинка из буфера обмена  (Ctrl+V, на Windows ещё Alt+V, или /paste)  -> метка [Image #1]
  * перетащенный/вставленный путь к файлу -> картинка станет меткой [Image #2: photo.png],
    любой другой файл или папка вставляется как путь (с кавычками, если в нём пробелы)
  * длинный текст (много строк или символов) -> сворачивается в метку [Pasted text #3 +120 lines];
    в поле ввода он занимает одну строку, а модели уходит целиком

Метки - обычный текст в строке ввода: их можно двигать, стирать (Backspace стирает метку целиком),
писать текст до и после. Вложение привязано к номеру метки; стёрли метку - вложения нет.
"""
import io
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

PASTE_MIN_CHARS = 600   # свернуть вставку, если символов больше
PASTE_MIN_LINES = 6     # или строк не меньше
BURST_MIN = 12          # вставка без bracketed paste: столько символов подряд уже считаем вставкой

PH_RX = re.compile(r"\[(Image|Pasted text) #(\d+)[^\]\n]*\]")
IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


class PasteError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Вложения
# --------------------------------------------------------------------------- #
class Attachments:
    """Номерной реестр вложений строки ввода. Номера сквозные до очистки реестра."""

    def __init__(self):
        self.n = 0
        self.items = {}   # id -> {"kind": "image"|"text", ...}

    def _new(self, entry):
        self.n += 1
        self.items[self.n] = entry
        return self.n

    def add_image(self, b64, name=""):
        i = self._new({"kind": "image", "b64": b64, "name": name})
        return f"[Image #{i}" + (f": {name[:40]}" if name else "") + "]"

    def add_text(self, text):
        lines = text.count("\n") + 1
        i = self._new({"kind": "text", "text": text})
        size = f"+{lines} lines" if lines > 1 else f"{len(text)} chars"
        return f"[Pasted text #{i} {size}]"

    def restore(self, att):
        """Вернуть вложения сообщения, взятого из очереди на правку. Номера сохраняются."""
        for i, e in (att or {}).items():
            self.items[int(i)] = e
            self.n = max(self.n, int(i))

    def collect(self, text):
        """-> (картинки по порядку меток, {id: вложение}, [метки без вложения]). Использованные уходят из реестра."""
        images, used, lost = [], {}, []
        for m in PH_RX.finditer(text):
            kind, i = m.group(1), int(m.group(2))
            e = self.items.get(i) or used.get(i)
            want = "image" if kind == "Image" else "text"
            if e is None or e["kind"] != want:
                lost.append(m.group(0))
                continue
            if i not in used:
                used[i] = e
                if want == "image":
                    images.append(e["b64"])
        for i in used:
            self.items.pop(i, None)
        if not self.items:
            self.n = 0  # нет висящих вложений: нумерация начинается заново
        return images, used, lost

    def clear(self):
        self.items.clear()
        self.n = 0


def expand(text, att):
    """Метки текстовых вставок -> полный текст. Метки картинок остаются: так модель знает, какая картинка где."""
    if not att:
        return text

    def r(m):
        e = att.get(int(m.group(2))) or att.get(str(m.group(2)))
        return e["text"] if e and e["kind"] == "text" and m.group(1) == "Pasted text" else m.group(0)
    return PH_RX.sub(r, text)


def is_long(text):
    return len(text) >= PASTE_MIN_CHARS or text.count("\n") + 1 >= PASTE_MIN_LINES


def placeholder_end(text, pos):
    """Если прямо перед позицией pos заканчивается метка - её начало, иначе None (для Backspace)."""
    for m in PH_RX.finditer(text[:pos]):
        if m.end() == pos:
            return m.start()
    return None


# --------------------------------------------------------------------------- #
# Пути
# --------------------------------------------------------------------------- #
_TOKEN = re.compile(r'"([^"]+)"|\'([^\']+)\'|((?:\\.|[^\s\\])+)')


def parse_paths(data, root):
    """Вставка - это один или несколько существующих путей (перетаскивание файла в терминал, «Копировать как путь»)?
    -> список Path или None. Поддерживает кавычки, file://, «\\ » в путях macOS/Linux, ~."""
    s = data.strip().strip("\x00")
    if not s or len(s) > 4000:
        return None
    toks = []
    for line in s.splitlines():
        line = line.strip()
        if not line:
            continue
        # строка целиком - один путь (в нём могут быть пробелы без кавычек, как при «Копировать как путь»)
        whole = _as_path(line, root, unescape=False)
        if whole is not None:
            toks.append(whole)
            continue
        for m in _TOKEN.finditer(line):
            raw = m.group(1) or m.group(2) or m.group(3)
            p = _as_path(raw, root, unescape=bool(m.group(3)))
            if p is None:
                return None
            toks.append(p)
    return toks if toks and len(toks) <= 12 else None


def _as_path(raw, root, unescape):
    raw = raw.strip().strip("\"'")
    if raw.lower().startswith("file://"):
        u = urllib.parse.urlparse(raw)
        raw = urllib.parse.unquote(u.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", raw):
            raw = raw[1:]
    if unescape and os.name != "nt":
        raw = re.sub(r"\\(.)", r"\1", raw)
    if not raw or len(raw) > 1024 or "\n" in raw:
        return None
    try:
        p = Path(os.path.expanduser(raw))
        p = p if p.is_absolute() else Path(root) / p
        return p.resolve() if p.exists() else None
    except (OSError, ValueError):
        return None


def path_text(p, root):
    """Как вставить путь в текст: короткий (от рабочей папки), в кавычках, если есть пробелы."""
    try:
        s = p.relative_to(Path(root).resolve()).as_posix() or "."
    except ValueError:
        s = str(p)
    return f'"{s}"' if " " in s else s


# --------------------------------------------------------------------------- #
# Буфер обмена
# --------------------------------------------------------------------------- #
def clipboard_image():
    """-> PIL.Image | [Path, ...] (скопированные файлы) | None (в буфере нет картинки)."""
    try:
        from PIL import ImageGrab
    except ImportError:
        raise PasteError("для вставки картинок нужен Pillow: pip install pillow")
    try:
        got = ImageGrab.grabclipboard()
    except NotImplementedError:
        raise PasteError("на Linux для картинок из буфера нужен wl-clipboard (Wayland) или xclip (X11)")
    except Exception as e:
        raise PasteError(f"буфер обмена недоступен: {type(e).__name__}: {str(e)[:80]}")
    if got is None:
        return None
    if isinstance(got, (list, tuple)):
        return [Path(p) for p in got if os.path.exists(p)] or None
    return got


def image_to_png(im):
    buf = io.BytesIO()
    if im.mode not in ("RGB", "RGBA", "L", "LA"):
        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
    im.save(buf, "PNG")
    return buf.getvalue()


def clipboard_text():
    """Текст из буфера обмена или None. Без обязательных зависимостей."""
    try:
        import pyperclip  # type: ignore
        t = pyperclip.paste()
        return t or None
    except Exception:
        pass
    cmds = []
    if sys.platform == "win32":
        cmds = [["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"]]
    elif sys.platform == "darwin":
        cmds = [["pbpaste"]]
    else:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            cmds.append(["wl-paste", "--no-newline"])
        if shutil.which("xclip"):
            cmds.append(["xclip", "-selection", "clipboard", "-o"])
        if shutil.which("xsel"):
            cmds.append(["xsel", "-ob"])
    for c in cmds:
        try:
            kw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
            p = subprocess.run(c, capture_output=True, timeout=4, **kw)
            if p.returncode == 0 and p.stdout:
                return p.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
        except Exception:
            continue
    try:
        import tkinter
        r = tkinter.Tk()
        r.withdraw()
        try:
            return r.clipboard_get()
        finally:
            r.destroy()
    except Exception:
        return None
