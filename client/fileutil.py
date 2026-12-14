#!/usr/bin/env python3
"""
MiniCode fileutil: сведения о файлах и папках, чтение документов, архивы.

  * file_info()     - тип, размер, даты, права, кодировка, число строк, хеш; для картинок, аудио, видео, PDF,
                      архивов - ещё и содержимое; для папки - состав, размер, расширения, самые большие файлы;
  * read_document() - текст из PDF, DOCX, XLSX, PPTX, ODT/ODS/ODP, EPUB, RTF (без внешних пакетов, кроме PDF);
  * hexdump()       - просмотр двоичного файла;
  * archive_*()     - список, создание, безопасная распаковка (защита от выхода за папку и «бомб»).
"""
import hashlib
import io
import mimetypes
import os
import re
import stat
import tarfile
import time
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".mypy_cache"}
DOC_EXT = {".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".rtf"}
MAX_UNPACK_BYTES = 4 * 1024 ** 3
MAX_UNPACK_FILES = 50000


class FileError(Exception):
    pass


def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def ts(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def looks_binary(data):
    if not data:
        return False
    if b"\0" in data[:8192]:
        return True
    sample = data[:8192]
    bad = sum(1 for b in sample if b < 9 or (13 < b < 32))
    return bad / len(sample) > 0.08


def detect_text(data):
    """-> (кодировка или None, перенос строки). None - файл не похож на текст."""
    if looks_binary(data):
        return None, ""
    if data[:3] == b"\xef\xbb\xbf":
        enc = "utf-8 (BOM)"
    elif data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        enc = "utf-16"
    else:
        try:
            data.decode("utf-8")
            enc = "utf-8" if any(b > 127 for b in data[:20000]) else "ascii/utf-8"
        except UnicodeDecodeError:
            try:
                data.decode("cp1251")
                enc = "cp1251 (probably)"
            except UnicodeDecodeError:
                enc = "unknown 8-bit"
    eol = "CRLF" if b"\r\n" in data else "LF" if b"\n" in data else "CR" if b"\r" in data else "none"
    return enc, eol


def hash_file(path, algo="sha256", limit=2 * 1024 ** 3):
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        n = 0
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
            n += len(b)
            if n > limit:
                raise FileError("file is too large to hash")
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# file_info
# --------------------------------------------------------------------------- #
def _dir_summary(path, hidden=False, limit=30000, cancel=None):
    files = dirs = total = 0
    ext = Counter()
    ext_size = Counter()
    biggest, newest = [], (0, "")
    truncated = False
    skipped = []
    for dp, dns, fns in os.walk(path):
        if cancel is not None and cancel():
            raise FileError("cancelled")
        if not hidden:
            keep = []
            for d in dns:
                if d in SKIP_DIRS or d.startswith("."):
                    skipped.append(d)
                else:
                    keep.append(d)
            dns[:] = keep
        dirs += len(dns)
        for fn in fns:
            if not hidden and fn.startswith("."):
                continue
            fp = os.path.join(dp, fn)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            files += 1
            total += st.st_size
            e = os.path.splitext(fn)[1].lower() or "(none)"
            ext[e] += 1
            ext_size[e] += st.st_size
            biggest.append((st.st_size, fp))
            if len(biggest) > 400:
                biggest.sort(reverse=True)
                del biggest[8:]
            if st.st_mtime > newest[0]:
                newest = (st.st_mtime, fp)
            if files >= limit:
                truncated = True
                break
        if truncated:
            break
    biggest.sort(reverse=True)
    return files, dirs, total, ext, ext_size, biggest[:5], newest, truncated, sorted(set(skipped))


def file_info(path, root, want_hash="", hidden=False, cancel=None):
    """Текстовая карточка файла или папки. root - рабочая папка (для коротких путей)."""
    p = Path(path)
    try:
        st = p.lstat()
    except OSError as e:
        raise FileError(f"not found: {e}")
    try:
        shown = p.relative_to(root).as_posix() or "."
    except ValueError:
        shown = str(p)
    L = [f"path: {shown}"]
    if stat.S_ISLNK(st.st_mode):
        L.append(f"type: symlink -> {os.readlink(p)}")
        try:
            st = p.stat()
        except OSError:
            L.append("(broken link)")
            return "\n".join(L)
    L.append(f"modified: {ts(st.st_mtime)}   created/changed: {ts(st.st_ctime)}   accessed: {ts(st.st_atime)}")
    L.append(f"permissions: {stat.filemode(st.st_mode)} ({oct(st.st_mode & 0o777)})"
             + ("" if os.name == "nt" else f"   owner uid={st.st_uid} gid={st.st_gid}"))
    if p.is_dir():
        files, dirs, total, ext, ext_size, big, newest, trunc, skipped = _dir_summary(p, hidden, cancel=cancel)
        L.insert(1, "type: directory")
        L.append(f"contents (recursive): {files} files, {dirs} folders, {human(total)}" + (" (stopped counting at the limit)" if trunc else ""))
        if skipped:
            L.append(f"not counted (hidden/service folders): {', '.join(skipped[:8])}" + (" ..." if len(skipped) > 8 else ""))
        if ext:
            L.append("by extension: " + ", ".join(f"{e} x{c} ({human(ext_size[e])})" for e, c in ext.most_common(8)))
        if big:
            L.append("largest files:\n" + "\n".join(f"  {human(s)}  {Path(f).relative_to(p).as_posix()}" for s, f in big))
        if newest[0]:
            L.append(f"most recently changed: {Path(newest[1]).relative_to(p).as_posix()} ({ts(newest[0])})")
        try:
            top = sorted(os.listdir(p))
            L.append(f"direct children: {len(top)}" + (": " + ", ".join(top[:15]) + (" ..." if len(top) > 15 else "") if top else ""))
        except OSError:
            pass
        try:
            u = __import__("shutil").disk_usage(p)
            L.append(f"disk: {human(u.free)} free of {human(u.total)}")
        except OSError:
            pass
        return "\n".join(L)

    L.insert(1, "type: file")
    L.append(f"size: {human(st.st_size)} ({st.st_size} bytes)")
    mime = mimetypes.guess_type(p.name)[0] or "unknown"
    ext = p.suffix.lower()
    try:
        with open(p, "rb") as f:
            head = f.read(65536)
    except OSError as e:
        L.append(f"cannot read: {e}")
        return "\n".join(L)
    enc, eol = detect_text(head)
    kind = None
    if head[:8] == b"\x89PNG\r\n\x1a\n" or head[:3] == b"\xff\xd8\xff" or head[:6] in (b"GIF87a", b"GIF89a") \
            or head[:4] == b"RIFF" and head[8:12] == b"WEBP" or head[:2] == b"BM":
        kind = "image"
    elif head[:4] == b"%PDF":
        kind = "pdf"
    elif ext in DOC_EXT:
        kind = "document"
    elif head[:4] == b"PK\x03\x04" or head[:2] == b"\x1f\x8b" or head[:3] in (b"BZh",) or head[:6] == b"\xfd7zXZ\x00" \
            or head[257:262] == b"ustar" or head[:6] == b"7z\xbc\xaf\x27\x1c":
        kind = "archive"
    else:
        try:
            import media  # type: ignore
            if ext in media.VIDEO_EXT or ext in media.AUDIO_EXT:
                kind = "media"
        except ImportError:
            pass
    L.append(f"mime: {mime}")
    if enc and kind is None:
        text_stats = ""
        try:
            if st.st_size <= 20 * 1024 * 1024:
                data = p.read_bytes()
                text_stats = f", {data.count(b'\n') + (0 if data.endswith(b'\n') or not data else 1)} lines"
        except OSError:
            pass
        L.append(f"text: yes, encoding {enc}, line endings {eol}{text_stats}")
    elif kind is None:
        L.append("text: no (binary file; use read_file with mode=hex to peek, or a specialised tool)")
    if kind == "image":
        try:
            from PIL import Image  # type: ignore
            with Image.open(p) as im:
                L.append(f"image: {im.format} {im.width}x{im.height}, mode {im.mode}"
                         + (", animated" if getattr(im, "is_animated", False) else ""))
                exif = getattr(im, "getexif", lambda: {})()
                if exif:
                    named = {271: "camera make", 272: "camera model", 306: "taken/edited", 274: "orientation"}
                    ex = [f"{n}: {exif[k]}" for k, n in named.items() if k in exif]
                    if ex:
                        L.append("exif: " + "; ".join(str(x) for x in ex))
        except Exception:
            L.append("image: (Pillow not installed or unreadable; pip install pillow)")
    elif kind == "pdf":
        try:
            from pypdf import PdfReader  # type: ignore
            r = PdfReader(str(p))
            L.append(f"pdf: {len(r.pages)} pages" + (", encrypted" if r.is_encrypted else ""))
            md = r.metadata or {}
            for k in ("/Title", "/Author", "/Producer", "/CreationDate"):
                if md.get(k):
                    L.append(f"  {k[1:].lower()}: {str(md[k])[:100]}")
        except Exception:
            L.append("pdf: (install pypdf for page count and metadata)")
    elif kind == "archive":
        try:
            L.append("archive: " + archive_summary(p))
        except Exception as e:
            L.append(f"archive: unreadable ({e})")
    elif kind == "media":
        try:
            import media  # type: ignore
            L.append(media.describe(media.probe(p)))
        except Exception as e:
            L.append(f"media: {e}")
    elif kind == "document":
        L.append("document: read_file extracts its text automatically")
        try:
            doc = read_document(p) or ""
            L.append(f"extracted text: {len(doc)} characters, ~{len(doc.split())} words")
        except FileError as e:
            L.append(f"extracted text: unavailable ({e})")
    if want_hash:
        algo = want_hash.lower() if want_hash.lower() in ("md5", "sha1", "sha256", "sha512") else "sha256"
        L.append(f"{algo}: {hash_file(p, algo)}")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Документы
# --------------------------------------------------------------------------- #
def _xml_text(xml, para_tags=("w:p", "text:p", "a:p")):
    xml = re.sub(r"<(?:w:tab|w:br|text:tab|text:line-break)\s*/?>", " ", xml)
    for t in para_tags:
        xml = xml.replace(f"</{t}>", "\n")
    xml = re.sub(r"<[^>]+>", "", xml)
    import html
    return re.sub(r"[ \t]+", " ", html.unescape(xml)).strip()


def _read_docx(z):
    out = []
    for name in ("word/document.xml",) + tuple(sorted(n for n in z.namelist() if re.match(r"word/(header|footer|footnotes)\d*\.xml", n))):
        if name in z.namelist():
            t = _xml_text(z.read(name).decode("utf-8", "replace"))
            if t:
                out.append(t if name.endswith("document.xml") else f"[{name.split('/')[-1]}]\n{t}")
    return "\n\n".join(out)


def _read_xlsx(z, max_rows=500):
    import html
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
        shared = [html.unescape(re.sub(r"<[^>]+>", "", m)) for m in re.findall(r"<si>(.*?)</si>", sx, re.S)]
    names = {}
    if "xl/workbook.xml" in z.namelist():
        wb = z.read("xl/workbook.xml").decode("utf-8", "replace")
        names = {i + 1: html.unescape(n) for i, n in enumerate(re.findall(r"<sheet [^>]*name=\"([^\"]+)\"", wb))}
    out = []
    sheets = sorted((n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                    key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)))
    for n in sheets:
        idx = int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1))
        xml = z.read(n).decode("utf-8", "replace")
        rows = []
        for r in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
            cells = []
            for attrs, body in re.findall(r"<c([^>]*?)(?:/>|>(.*?)</c>)", r, re.S):
                v = re.search(r"<v>(.*?)</v>", body or "", re.S)
                isv = re.search(r"<is>(.*?)</is>", body or "", re.S)
                f = re.search(r"<f[^>]*>(.*?)</f>", body or "", re.S)
                val = ""
                if 't="s"' in attrs and v:
                    i = int(v.group(1))
                    val = shared[i] if i < len(shared) else ""
                elif isv:
                    val = html.unescape(re.sub(r"<[^>]+>", "", isv.group(1)))
                elif v:
                    val = html.unescape(v.group(1))
                if f and not val:
                    val = "=" + html.unescape(f.group(1))
                cells.append(val)
            if any(cells):
                rows.append(" | ".join(cells).rstrip(" |"))
            if len(rows) >= max_rows:
                rows.append(f"... [more rows not shown, sheet cut at {max_rows} rows]")
                break
        out.append(f"## sheet: {names.get(idx, idx)}\n" + "\n".join(rows))
    return "\n\n".join(out)


def _read_pptx(z):
    slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                    key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)))
    out = []
    for i, n in enumerate(slides, 1):
        t = _xml_text(z.read(n).decode("utf-8", "replace"))
        notes = f"ppt/notesSlides/notesSlide{re.search(r'(\d+)', n.rsplit('/', 1)[-1]).group(1)}.xml"
        nt = _xml_text(z.read(notes).decode("utf-8", "replace")) if notes in z.namelist() else ""
        out.append(f"--- slide {i} ---\n{t}" + (f"\n[notes] {nt}" if nt else ""))
    return "\n\n".join(out)


def _read_epub(z):
    import html
    out = []
    for n in sorted(z.namelist()):
        if n.lower().endswith((".xhtml", ".html", ".htm")):
            t = z.read(n).decode("utf-8", "replace")
            t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", t)
            t = re.sub(r"(?i)</(p|div|h[1-6]|li|br)>", "\n", t)
            t = html.unescape(re.sub(r"<[^>]+>", "", t))
            t = re.sub(r"\n\s*\n+", "\n\n", t).strip()
            if t:
                out.append(t)
    return "\n\n".join(out)


def _read_rtf(data):
    s = data.decode("latin-1")
    s = re.sub(r"\\'([0-9a-f]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1251", "replace"), s)
    s = re.sub(r"\\par[d]?", "\n", s)
    s = re.sub(r"\{\\\*[^{}]*\}", "", s)
    s = re.sub(r"\\[a-z]+-?\d* ?", "", s)
    return re.sub(r"[{}]", "", s).strip()


def read_document(path):
    """-> текст документа или None, если формат не документ. Ошибки - FileError."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext not in DOC_EXT:
        return None
    try:
        if ext == ".pdf":
            try:
                from pypdf import PdfReader  # type: ignore
            except ImportError:
                raise FileError("reading PDF needs the 'pypdf' package on the client (pip install pypdf)")
            r = PdfReader(str(p))
            if r.is_encrypted:
                try:
                    r.decrypt("")
                except Exception:
                    raise FileError("PDF is password-protected")
            parts = []
            for i, pg in enumerate(r.pages, 1):
                t = (pg.extract_text() or "").strip()
                parts.append(f"--- page {i} ---\n{t}" if t else f"--- page {i} (no text layer: scanned image?) ---")
            return "\n\n".join(parts)
        if ext == ".rtf":
            return _read_rtf(p.read_bytes())
        with zipfile.ZipFile(p) as z:
            if ext == ".docx":
                return _read_docx(z)
            if ext == ".xlsx":
                return _read_xlsx(z)
            if ext == ".pptx":
                return _read_pptx(z)
            if ext in (".odt", ".ods", ".odp"):
                return _xml_text(z.read("content.xml").decode("utf-8", "replace"), ("text:p", "text:h"))
            if ext == ".epub":
                return _read_epub(z)
    except FileError:
        raise
    except zipfile.BadZipFile:
        raise FileError(f"{p.name} is not a valid {ext[1:].upper()} file")
    except Exception as e:
        raise FileError(f"cannot read {p.name}: {type(e).__name__}: {e}")
    return None


def hexdump(path, offset=0, length=256):
    length = max(16, min(int(length), 4096))
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(length)
    size = os.path.getsize(path)
    lines = [f"{path.name}: {size} bytes, showing {offset}..{offset + len(data)}"]
    for i in range(0, len(data), 16):
        row = data[i:i + 16]
        hx = " ".join(f"{b:02x}" for b in row).ljust(47)
        lines.append(f"{offset + i:08x}  {hx}  {''.join(chr(b) if 32 <= b < 127 else '.' for b in row)}")
    if offset + len(data) < size:
        lines.append(f"... [use offset={offset + len(data)} to continue]")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Архивы
# --------------------------------------------------------------------------- #
def _kind(path):
    n = Path(path).name.lower()
    if n.endswith(".zip") or n.endswith((".docx", ".xlsx", ".pptx", ".jar", ".apk", ".epub")):
        return "zip"
    if n.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        return "tar"
    if zipfile.is_zipfile(path):
        return "zip"
    if tarfile.is_tarfile(path):
        return "tar"
    raise FileError("unsupported archive type (supported: .zip, .tar, .tar.gz, .tgz, .tar.bz2, .tar.xz)")


def archive_entries(path, limit=300):
    """-> (список (имя, размер, это_папка), всего_записей, суммарный_размер)."""
    k = _kind(path)
    out, total, size = [], 0, 0
    if k == "zip":
        with zipfile.ZipFile(path) as z:
            for i in z.infolist():
                total += 1
                size += i.file_size
                if len(out) < limit:
                    out.append((i.filename, i.file_size, i.is_dir()))
    else:
        with tarfile.open(path) as t:
            for m in t:
                total += 1
                size += m.size
                if len(out) < limit:
                    out.append((m.name, m.size, m.isdir()))
    return out, total, size


def archive_summary(path):
    ents, total, size = archive_entries(path, 8)
    return f"{total} entries, {human(size)} unpacked; first: " + ", ".join(n for n, _, _ in ents[:6])


def archive_list(path, limit=300):
    ents, total, size = archive_entries(path, limit)
    lines = [f"{total} entries, {human(size)} unpacked"]
    lines += [f"{human(s):>10}  {n}" for n, s, d in ents]
    if total > len(ents):
        lines.append(f"... [{total - len(ents)} more entries]")
    return "\n".join(lines)


def _safe_target(dest, name):
    target = (dest / name).resolve()
    if not (target == dest or dest in target.parents):
        raise FileError(f"unsafe path in archive (would leave the destination folder): {name}")
    return target


def archive_extract(path, dest, only=None, cancel=None):
    """Распаковка с защитой: пути за пределами dest, ссылки, число файлов и общий размер."""
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    k = _kind(path)
    n = size = 0
    if k == "zip":
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if not only or i.filename.startswith(only)]
            if len(infos) > MAX_UNPACK_FILES or sum(i.file_size for i in infos) > MAX_UNPACK_BYTES:
                raise FileError("archive is too big to unpack (file count or total size over the safety limit)")
            for i in infos:
                if cancel is not None and cancel():
                    raise FileError("cancelled")
                t = _safe_target(dest, i.filename)
                if i.is_dir():
                    t.mkdir(parents=True, exist_ok=True)
                    continue
                t.parent.mkdir(parents=True, exist_ok=True)
                with z.open(i) as src, open(t, "wb") as dst:
                    while True:
                        b = src.read(1 << 20)
                        if not b:
                            break
                        dst.write(b)
                        size += len(b)
                n += 1
    else:
        with tarfile.open(path) as t:
            members = [m for m in t.getmembers() if not only or m.name.startswith(only)]
            if len(members) > MAX_UNPACK_FILES or sum(m.size for m in members) > MAX_UNPACK_BYTES:
                raise FileError("archive is too big to unpack (file count or total size over the safety limit)")
            for m in members:
                if cancel is not None and cancel():
                    raise FileError("cancelled")
                tg = _safe_target(dest, m.name)
                if m.isdir():
                    tg.mkdir(parents=True, exist_ok=True)
                    continue
                if not m.isfile():
                    continue  # ссылки и устройства пропускаем
                tg.parent.mkdir(parents=True, exist_ok=True)
                src = t.extractfile(m)
                with open(tg, "wb") as dst:
                    while True:
                        b = src.read(1 << 20)
                        if not b:
                            break
                        dst.write(b)
                        size += len(b)
                n += 1
    return n, size


def archive_create(out_path, sources, root, fmt=None, hidden=False, cancel=None):
    """sources: список путей (файлы и папки). Пути в архиве - относительно root. -> (файлов, байт до сжатия)."""
    fmt = fmt or ("zip" if out_path.name.lower().endswith(".zip") else "tar")
    files = []
    for s in sources:
        s = Path(s)
        if s.is_dir():
            for dp, dns, fns in os.walk(s):
                if not hidden:
                    dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".")]
                for fn in sorted(fns):
                    if hidden or not fn.startswith("."):
                        files.append(Path(dp) / fn)
        elif s.is_file():
            files.append(s)
        else:
            raise FileError(f"not found: {s}")
    files = [f for f in files if f.resolve() != out_path.resolve()]
    if not files:
        raise FileError("nothing to archive")
    if len(files) > MAX_UNPACK_FILES:
        raise FileError(f"too many files ({len(files)})")

    def arc(f):
        try:
            return f.resolve().relative_to(root).as_posix()
        except ValueError:
            return f.name

    out_path.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    if fmt == "zip":
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in files:
                if cancel is not None and cancel():
                    raise FileError("cancelled")
                z.write(f, arc(f))
                size += f.stat().st_size
    else:
        mode = "w:gz" if out_path.name.lower().endswith((".gz", ".tgz")) else "w:bz2" if out_path.name.lower().endswith(("bz2", ".tbz2")) \
            else "w:xz" if out_path.name.lower().endswith(("xz", ".txz")) else "w"
        with tarfile.open(out_path, mode) as t:
            for f in files:
                if cancel is not None and cancel():
                    raise FileError("cancelled")
                t.add(f, arc(f), recursive=False)
                size += f.stat().st_size
    return len(files), size
