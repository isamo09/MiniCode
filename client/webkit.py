#!/usr/bin/env python3
"""
MiniCode webkit: всё, что связано с интернетом.

  * общая HTTP-сессия (пул соединений, gzip, повторы при 429/5xx);
  * поиск: SearXNG -> DuckDuckGo (пакет ddgs, затем HTML и Lite) -> Bing; новости; Википедия;
  * парсер страниц: trafilatura (если установлена) или встроенный HTML -> Markdown
    (заголовки, списки, таблицы, код, ссылки, выбор основного блока main/article);
  * PDF (pypdf), JSON, RSS/Atom, текст; определение кодировки;
  * кэш страниц (чтение длинной страницы кусками не качает её заново);
  * скачивание файлов (аналог wget) и произвольные HTTP-запросы (аналог curl).

Без внешних пакетов работает всё, кроме PDF и пакета ddgs: они подключаются, если установлены.
"""
import base64
import hashlib
import html
import json
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from html.parser import HTMLParser

import requests
from requests.adapters import HTTPAdapter

try:
    from urllib3.util.retry import Retry
except Exception:  # pragma: no cover
    Retry = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/126.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "ru,en;q=0.8", "Accept-Encoding": "gzip, deflate"}
MAX_PAGE_BYTES = 12 * 1024 * 1024
MAX_PDF_BYTES = 40 * 1024 * 1024
TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|yclid$|mc_eid$|mc_cid$|ref_src$|_hsenc$|_hsmi$|igshid$)", re.I)


class WebError(Exception):
    pass


# --------------------------------------------------------------------------- #
# Сессия
# --------------------------------------------------------------------------- #
_local = threading.local()


def session():
    """Одна сессия на поток: пул соединений и повторы. Сессии requests не потокобезопасны."""
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        if Retry is not None:
            retry = Retry(total=2, connect=2, read=1, backoff_factor=0.6, status_forcelist=(429, 502, 503, 504),
                          allowed_methods=frozenset(["GET", "HEAD"]), respect_retry_after_header=True)
            ad = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        else:
            ad = HTTPAdapter(pool_connections=8, pool_maxsize=8)
        s.mount("http://", ad)
        s.mount("https://", ad)
        _local.s = s
    return s


def clean_url(url):
    """Убирает трекинговые параметры (utm_*, fbclid...) и якорь."""
    try:
        p = urllib.parse.urlsplit(url)
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not TRACKING.match(k)]
        return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))
    except Exception:
        return url


def _h(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def host_of(url):
    return urllib.parse.urlparse(url).hostname or url


# --------------------------------------------------------------------------- #
# HTML -> Markdown
# --------------------------------------------------------------------------- #
SKIP = {"script", "style", "noscript", "svg", "head", "template", "iframe", "canvas", "object", "embed",
        "select", "option", "button", "dialog", "audio", "video", "map"}
CHROME = {"nav", "footer", "aside", "header"}  # шапки, подвалы, меню: не нужны, если есть основной блок
BLOCK = {"p", "div", "section", "article", "main", "ul", "ol", "li", "tr", "table", "blockquote", "pre",
         "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "figure", "figcaption", "details", "summary",
         "form", "fieldset", "hr", "br", "address", "center"}
VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
NOISE_RX = re.compile(r"(cookie|consent|banner|popup|modal|subscribe|newsletter|advert|sidebar|breadcrumb|"
                      r"share|social|comment-form|related|promo)", re.I)


IMPLIED = {"li": {"li"}, "td": {"td", "th"}, "th": {"td", "th"}, "tr": {"td", "th", "tr"}, "p": {"p"},
           "dt": {"dt", "dd"}, "dd": {"dt", "dd"}, "option": {"option"}}


class _MD(HTMLParser):
    """Один проход: собирает полный текст и текст основного блока (main / article / role=main)."""

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.title, self.meta = "", {}
        self.links, self.seen_links = [], set()
        self.skip = 0
        self.chrome = 0
        self.noise = []          # стек глубин «шумных» блоков (cookie, share...)
        self.depth = 0
        self.in_title = False
        self.main_depth = []     # стек глубин main/article
        self.full, self.main = [], []
        self.a_href, self.a_buf = None, None
        self.pre = 0
        self.lists = []          # стек: ["ul"|"ol", счётчик]
        self.tr_cells = None
        self.bq = 0
        self.stack = []          # (tag, was_noise, was_chrome, was_main)
        self.last_nl = 2         # сколько переводов строки подряд уже выведено (чтобы не плодить пустые строки)
        self.row_th, self.row_n, self.rows = False, 0, 0

    # ---- вывод
    def _out(self, s, main_only=False):
        if self.a_buf is not None:
            self.a_buf.append(s)
            return
        self._emit(s)

    def _emit(self, s):
        if self.skip:
            return
        if s.strip("\n") == "" and s:
            self.last_nl += len(s)
        elif s.strip():
            self.last_nl = len(s) - len(s.rstrip("\n"))
        if not self.chrome and not self.noise:
            self.full.append(s)
        if self.main_depth and not self.noise:
            self.main.append(s)

    def _nl(self, n=1):
        need = n - self.last_nl
        if need > 0:
            self._out("\n" * need)

    # ---- теги
    def handle_starttag(self, tag, attrs):
        a = dict((k, v or "") for k, v in attrs)
        if tag == "meta":
            k = (a.get("name") or a.get("property") or "").lower()
            if k in ("description", "og:description", "og:title", "og:site_name", "article:published_time",
                     "og:type", "author", "keywords") and a.get("content"):
                self.meta.setdefault(k, a["content"].strip())
            return
        if tag == "link":
            if a.get("rel", "").lower() == "canonical" and a.get("href"):
                self.meta.setdefault("canonical", urllib.parse.urljoin(self.base, a["href"]))
            return
        if tag == "title":
            self.in_title = True
            return
        if tag in VOID:
            if tag == "br":
                self._out("\n")
            elif tag == "hr":
                self._out("\n\n---\n\n")
            elif tag == "img":
                alt = (a.get("alt") or "").strip()
                if alt and len(alt) > 3 and not self.skip:
                    self._out(f"[image: {alt[:120]}]")
            return
        closers = IMPLIED.get(tag)
        while closers and self.stack and self.stack[-1][0] in closers:  # <li>a<li>b, <td>1<td>2: неявные закрытия
            self.handle_endtag(self.stack[-1][0])
        self.depth += 1
        cls = (a.get("class", "") + " " + a.get("id", "")).strip()
        is_noise = bool(cls and NOISE_RX.search(cls)) and tag in ("div", "section", "ul", "span", "aside", "form")
        is_chrome = tag in CHROME and not self.main_depth
        is_main = tag in ("main", "article") or a.get("role", "").lower() == "main"
        if a.get("aria-hidden") == "true" or "hidden" in a or a.get("role", "").lower() in ("navigation", "banner", "contentinfo"):
            is_noise = True
        self.stack.append((tag, is_noise, is_chrome, is_main, tag in SKIP))
        if tag in SKIP:
            self.skip += 1
            return
        if is_noise:
            self.noise.append(self.depth)
        if is_chrome:
            self.chrome += 1
        if is_main:
            self.main_depth.append(self.depth)
        if tag in BLOCK:
            nested = tag in ("ul", "ol") and bool(self.lists)
            self._nl(2 if tag in ("p", "table", "ul", "ol", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6") and not nested else 1)
        if re.fullmatch(r"h[1-6]", tag):
            self._out("#" * int(tag[1]) + " ")
        elif tag in ("ul", "ol"):
            self.lists.append([tag, 0])
        elif tag == "li":
            ind = "  " * max(0, len(self.lists) - 1)
            if self.lists and self.lists[-1][0] == "ol":
                self.lists[-1][1] += 1
                self._out(f"{ind}{self.lists[-1][1]}. ")
            else:
                self._out(f"{ind}- ")
        elif tag == "a":
            href = a.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self.a_href = clean_url(urllib.parse.urljoin(self.base, html.unescape(href)))
                self.a_buf = []
        elif tag in ("b", "strong"):
            self._out("**")
        elif tag == "pre":
            self.pre += 1
            self._out("```\n")
        elif tag == "code" and not self.pre:
            self._out("`")
        elif tag == "blockquote":
            self.bq += 1
            self._out("> ")
        elif tag == "tr":
            self.tr_cells = []
            self.row_th, self.row_n = False, 0
            self._out("| ")
        elif tag in ("td", "th") and self.tr_cells is not None:
            self.tr_cells.append([])
            self.row_n += 1
            self.row_th = self.row_th or tag == "th"

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
            return
        if tag in VOID:
            return
        # закрываем до ближайшего такого же открытого тега (HTML бывает кривым)
        idx = next((i for i in range(len(self.stack) - 1, -1, -1) if self.stack[i][0] == tag), None)
        if idx is None:
            return
        while len(self.stack) > idx:
            t, was_noise, was_chrome, was_main, was_skip = self.stack.pop()
            self._close(t, was_noise, was_chrome, was_main, was_skip)

    def _close(self, tag, was_noise, was_chrome, was_main, was_skip):
        if was_skip:
            self.skip = max(0, self.skip - 1)
        else:
            if tag == "a" and self.a_buf is not None:
                text = re.sub(r"\s+", " ", "".join(self.a_buf)).strip()
                href, self.a_href, self.a_buf = self.a_href, None, None
                if text:
                    self._emit(f"[{text}]({href})" if len(text) < 200 and href else text)
                    if href and href.startswith(("http://", "https://")) and href not in self.seen_links \
                            and not self.skip and not self.chrome and len(text) >= 3:
                        self.seen_links.add(href)
                        self.links.append((text[:90], href))
            elif tag in ("b", "strong"):
                self._out("**")
            elif tag == "pre":
                self.pre = max(0, self.pre - 1)
                self._out("\n```")
            elif tag == "code" and not self.pre:
                self._out("`")
            elif tag in ("ul", "ol") and self.lists:
                self.lists.pop()
                if self.lists:  # закрыт вложенный список
                    self._nl(1)
            elif tag == "blockquote":
                self.bq = max(0, self.bq - 1)
            elif tag in ("td", "th") and self.tr_cells:
                self._out(" | ")
            elif tag == "tr":
                self.tr_cells = None
                self.rows += 1
                if self.row_th and self.row_n:
                    self._out("\n" + "|" + "---|" * self.row_n)
            elif tag == "table":
                self.rows = 0
            if tag in BLOCK and not (tag in ("ul", "ol") and self.lists):
                self._nl(2 if tag in ("p", "table", "ul", "ol", "blockquote", "pre") or re.fullmatch(r"h[1-6]", tag) else 1)
        if was_noise and self.noise:
            self.noise.pop()
        if was_chrome:
            self.chrome = max(0, self.chrome - 1)
        if was_main and self.main_depth:
            self.main_depth.pop()
        self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip:
            return
        if self.pre:
            self._out(data)
            return
        t = re.sub(r"\s+", " ", data)
        if self.a_buf is None and self.last_nl and not self.pre:
            t = t.lstrip()  # в начале строки пробелы не нужны
        if t.strip() or t == " ":
            self._out(t)


def _tidy(parts):
    s = "".join(parts)
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"( \| ){2,}", " | ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    # подряд идущие одинаковые строки (повторяющиеся меню/кнопки) схлопываем
    out, prev = [], None
    for line in s.split("\n"):
        key = line.strip()
        if key and key == prev and len(key) < 120:
            continue
        out.append(line)
        prev = key or prev
    return "\n".join(out).strip()


def html_to_markdown(raw, base=""):
    """-> dict(title, text, links, meta). Основной блок выбирается автоматически."""
    p = _MD(base)
    try:
        p.feed(raw)
        p.close()
    except Exception:
        pass
    full, main = _tidy(p.full), _tidy(p.main)
    text = main if len(main) >= 400 and len(main) >= 0.25 * len(full) else full
    title = re.sub(r"\s+", " ", html.unescape(p.title)).strip() or p.meta.get("og:title", "")
    return {"title": title, "text": text, "links": p.links, "meta": p.meta}


def html_to_text(h):
    """Короткий вариант для сниппетов поисковиков."""
    h = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h[1-6]|section|article)>", "\n", h)
    h = html.unescape(re.sub(r"(?s)<[^>]+>", "", h))
    h = re.sub(r"[ \t\r\f\v]+", " ", h)
    return re.sub(r"\n\s*\n+", "\n\n", h).strip()


def extract_html(raw, url):
    """trafilatura (лучший вариант для статей), если установлена; иначе встроенный разбор."""
    own = html_to_markdown(raw, url)
    try:
        import trafilatura  # type: ignore
        try:
            txt = trafilatura.extract(raw, url=url, output_format="markdown", include_links=True,
                                      include_tables=True, include_comments=False, favor_recall=True)
        except TypeError:  # старая версия без output_format
            txt = trafilatura.extract(raw, url=url, include_links=True, include_tables=True, favor_recall=True)
        if txt and len(txt) >= 300 and len(txt) >= 0.35 * len(own["text"]):
            txt = re.sub(r"\]\((https?://[^)\s]+)\)", lambda m: "](" + clean_url(m.group(1)) + ")", txt)
            own["text"] = txt.strip()
            own["engine"] = "trafilatura"
    except Exception:
        pass
    own.setdefault("engine", "builtin")
    return own


# --------------------------------------------------------------------------- #
# Другие форматы
# --------------------------------------------------------------------------- #
def pdf_to_text(data, max_pages=300):
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        raise WebError("PDF needs the 'pypdf' package on the client (pip install pypdf).")
    import io
    r = PdfReader(io.BytesIO(data))
    if r.is_encrypted:
        try:
            r.decrypt("")
        except Exception:
            raise WebError("PDF is password-protected.")
    out = []
    for i, pg in enumerate(r.pages[:max_pages], 1):
        try:
            t = (pg.extract_text() or "").strip()
        except Exception:
            t = ""
        out.append(f"--- page {i} ---\n{t}" if t else f"--- page {i} (no text layer: scanned?) ---")
    if len(r.pages) > max_pages:
        out.append(f"... [{len(r.pages) - max_pages} more pages not read]")
    meta = r.metadata or {}
    title = str(meta.get("/Title") or "").strip()
    return title, "\n\n".join(out), len(r.pages)


def feed_to_text(raw):
    """RSS / Atom -> список записей. None, если это не фид."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(raw.encode("utf-8") if isinstance(raw, str) else raw)
    except ET.ParseError:
        return None
    tag = lambda e: e.tag.rsplit("}", 1)[-1].lower()  # noqa: E731
    if tag(root) not in ("rss", "feed", "rdf"):
        return None
    items = [e for e in root.iter() if tag(e) in ("item", "entry")]
    title = next((e.text for e in root.iter() if tag(e) == "title" and e.text), "")
    lines = [f"Feed: {title}".strip(), f"{len(items)} entries", ""]
    for k, it in enumerate(items[:60], 1):
        f = {}
        for ch in it:
            t = tag(ch)
            if t == "link":
                f.setdefault("link", ch.get("href") or (ch.text or "").strip())
            elif t in ("title", "pubdate", "published", "updated", "date"):
                f.setdefault("date" if t != "title" else "title", (ch.text or "").strip())
            elif t in ("description", "summary", "content", "encoded"):
                f.setdefault("sum", html_to_text(ch.text or "")[:400])
        lines.append(f"{k}. {f.get('title', '')}  {f.get('date', '')}\n   {f.get('link', '')}\n   {f.get('sum', '')}")
    return "\n".join(lines)


def decode_body(r, data):
    """Кодировка: заголовок -> meta charset -> BOM -> определение по содержимому."""
    ct = r.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ct, re.I)
    enc = m.group(1) if m else None
    if not enc:
        head = data[:4096].decode("ascii", "ignore")
        m = re.search(r"""<meta[^>]+charset\s*=\s*["']?([\w-]+)""", head, re.I)
        enc = m.group(1) if m else None
    if not enc and data[:3] == b"\xef\xbb\xbf":
        enc = "utf-8-sig"
    for e in ([enc] if enc else []) + ["utf-8"]:
        try:
            return data.decode(e)
        except (LookupError, UnicodeDecodeError):
            continue
    try:
        from charset_normalizer import from_bytes  # type: ignore
        best = from_bytes(data[:200000]).best()
        if best:
            return data.decode(best.encoding, "replace")
    except Exception:
        pass
    return data.decode("cp1251" if re.search(rb"[\xc0-\xff]{3,}", data[:2000]) else "utf-8", "replace")


# --------------------------------------------------------------------------- #
# Загрузка страницы + кэш
# --------------------------------------------------------------------------- #
class PageCache:
    def __init__(self, size=24, ttl=900):
        self.size, self.ttl, self.d, self.lock = size, ttl, OrderedDict(), threading.Lock()

    def get(self, key):
        with self.lock:
            v = self.d.get(key)
            if v and time.time() - v["t"] < self.ttl:
                self.d.move_to_end(key)
                return v
            self.d.pop(key, None)
        return None

    def put(self, key, val):
        val["t"] = time.time()
        with self.lock:
            self.d[key] = val
            while len(self.d) > self.size:
                self.d.popitem(last=False)


CACHE = PageCache()


def _read_limited(r, limit, cancel=None):
    buf, n = [], 0
    for chunk in r.iter_content(65536):
        if cancel is not None and cancel():
            raise WebError("cancelled")
        buf.append(chunk)
        n += len(chunk)
        if n > limit:
            break
    return b"".join(buf), n > limit


def fetch_page(url, fresh=False, cancel=None, timeout=25):
    """-> dict(url, status, ctype, title, text, links, meta, kind, note). Результат кэшируется."""
    key = clean_url(url) if not fresh else None
    if key:
        hit = CACHE.get(key)
        if hit:
            return {**hit, "cached": True}
    try:
        r = session().get(url, timeout=(10, timeout), stream=True, allow_redirects=True)
    except requests.exceptions.SSLError as e:
        raise WebError(f"SSL error: {str(e)[:160]}")
    except requests.exceptions.ConnectionError as e:
        raise WebError(f"cannot connect to {host_of(url)}: {str(e)[:160]}")
    except requests.exceptions.Timeout:
        raise WebError(f"timeout while loading {host_of(url)}")
    except requests.exceptions.RequestException as e:
        raise WebError(f"{type(e).__name__}: {str(e)[:160]}")
    try:
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        res = {"url": r.url, "status": r.status_code, "ctype": ctype, "title": "", "text": "", "links": [],
               "meta": {}, "kind": "text", "note": ""}
        if ctype.startswith(("image/", "audio/", "video/")) or ctype in (
                "application/zip", "application/octet-stream", "application/gzip", "application/x-tar",
                "application/vnd.android.package-archive", "application/x-msdownload"):
            kind = ctype.split("/")[0] if ctype.split("/")[0] in ("image", "audio", "video") else "binary"
            res.update(kind="binary", note=f"This is a {kind} file ({ctype}, "
                                           f"{r.headers.get('content-length', '?')} bytes), not a page. "
                                           f"Use download_file to save it" + (", then view_image / view_video / listen_audio."
                                                                              if kind in ("image", "video", "audio") else "."))
            return res
        is_pdf = ctype == "application/pdf" or r.url.lower().split("?")[0].endswith(".pdf")
        data, over = _read_limited(r, MAX_PDF_BYTES if is_pdf else MAX_PAGE_BYTES, cancel)
        if is_pdf and not data.startswith(b"%PDF"):
            is_pdf = False  # сервер отдал не PDF (страница ошибки и т.п.)
        if over:
            res["note"] = f"Page is larger than {(MAX_PDF_BYTES if is_pdf else MAX_PAGE_BYTES) // 1048576} MB: only the beginning was read."
    finally:
        r.close()
    if is_pdf:
        if over:
            raise WebError("PDF is too large to read online; use download_file and read it from disk.")
        try:
            title, text, pages = pdf_to_text(data)
        except WebError:
            raise
        except Exception as e:
            raise WebError(f"cannot read this PDF: {type(e).__name__}: {str(e)[:120]}")
        res.update(kind="pdf", title=title, text=text, note=f"PDF, {pages} pages.")
    else:
        raw = decode_body(r, data)
        low = raw[:2000].lstrip().lower()
        if "json" in ctype or (low[:1] in "{[" and ctype in ("", "text/plain")):
            try:
                res.update(kind="json", text=json.dumps(json.loads(raw), ensure_ascii=False, indent=1))
            except ValueError:
                res.update(text=raw)
        elif "html" in ctype or low.startswith(("<!doctype html", "<html")) or "<body" in low:
            ex = extract_html(raw, r.url)
            res.update(kind="html", title=ex["title"], text=ex["text"], links=ex["links"], meta=ex["meta"],
                       engine=ex.get("engine", "builtin"))
            if len(ex["text"]) < 250 and re.search(r"(?i)<script", raw):
                res["note"] = ("The page has almost no text: it probably needs JavaScript or blocks bots. "
                               "Try another source, a mobile/AMP/print version, or its RSS/API.")
            if r.status_code in (403, 429, 503) or re.search(r"(?i)(captcha|are you a robot|access denied|cloudflare)", ex["text"][:600]):
                res["note"] = (res["note"] + " The site seems to block automatic access (captcha / bot protection). "
                               "Use another source.").strip()
        elif "xml" in ctype or low.startswith("<?xml") or low.startswith(("<rss", "<feed")):
            feed = feed_to_text(raw)
            res.update(kind="feed" if feed else "xml", text=feed or raw)
        else:
            res.update(text=raw)
    if r.status_code < 400 or res["text"]:
        if key:
            CACHE.put(key, res)
    return res


# --------------------------------------------------------------------------- #
# Поиск
# --------------------------------------------------------------------------- #
def _ddg_url(href):
    m = re.search(r"uddg=([^&]+)", href)
    if m:
        return urllib.parse.unquote(m.group(1))
    return "https:" + href if href.startswith("//") else href


def _attrs(tag):
    return {k.lower(): html.unescape(v1 or v2 or v3) for k, v1, v2, v3 in
            re.findall(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", tag)}


REGION_DDG = {"ru": "ru-ru", "us": "us-en", "en": "wt-wt", "world": "wt-wt", "de": "de-de", "fr": "fr-fr",
              "uk": "uk-en", "se": "se-sv", "ua": "ua-uk", "pl": "pl-pl", "es": "es-es", "it": "it-it"}


def _ddg_region(region):
    r = (region or "").strip().lower()
    return REGION_DDG.get(r, r if re.fullmatch(r"[a-z]{2}-[a-z]{2}", r) else "wt-wt")


def search_ddgs(q, n, region="", time_limit="", kind="web", **_):
    """Пакет ddgs (бывший duckduckgo_search): сам ходит в DuckDuckGo и обходит его защиту. pip install ddgs"""
    try:
        from ddgs import DDGS  # type: ignore
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # type: ignore
        except ImportError:
            raise WebError("package ddgs is not installed (pip install ddgs)")
    kw = dict(region=_ddg_region(region), safesearch="off", max_results=n)
    if time_limit:
        kw["timelimit"] = time_limit
    with DDGS(timeout=15) as d:
        rows = d.news(q, **kw) if kind == "news" else d.text(q, **kw)
        rows = list(rows or [])
    out = []
    for x in rows:
        url = x.get("href") or x.get("url") or ""
        sn = x.get("body") or x.get("excerpt") or ""
        if kind == "news":
            sn = f"[{x.get('source', '')} {str(x.get('date', ''))[:16]}] {sn}".replace("[ ]", "").strip()
        out.append((x.get("title", ""), url, sn))
    return out


def search_ddg_html(q, n, region="", time_limit="", **_):
    data = {"q": q}
    if region:
        data["kl"] = _ddg_region(region)
    if time_limit in ("d", "w", "m", "y"):
        data["df"] = time_limit
    r = session().post("https://html.duckduckgo.com/html/", data=data, timeout=20,
                       headers={"Referer": "https://html.duckduckgo.com/", "Content-Type": "application/x-www-form-urlencoded"})
    if r.status_code == 202 or "anomaly" in r.text[:3000].lower():
        raise WebError("DuckDuckGo asks for a captcha (too many requests)")
    out = []
    blocks = re.split(r'(?=<div[^>]+class="[^"]*\bresult\b[^"]*")', r.text)
    for blk in blocks:
        if "result--ad" in blk[:300] or "result__a" not in blk:
            continue
        m = re.search(r"<a\b[^>]*\bresult__a\b[^>]*>(.*?)</a>", blk, re.S)
        if not m:
            continue
        href = _attrs(re.search(r"<a\b[^>]*\bresult__a\b[^>]*>", blk).group(0)).get("href", "")
        url = _ddg_url(href)
        if "duckduckgo.com/y.js" in url or not url.startswith("http"):
            continue
        sn = re.search(r'class="result__snippet"[^>]*>(.*?)</(?:a|td|div)>', blk, re.S)
        out.append((html_to_text(m.group(1)), url, html_to_text(sn.group(1)) if sn else ""))
        if len(out) >= n:
            break
    return out


def search_ddg_lite(q, n, region="", time_limit="", **_):
    data = {"q": q}
    if region:
        data["kl"] = _ddg_region(region)
    if time_limit in ("d", "w", "m", "y"):
        data["df"] = time_limit
    r = session().post("https://lite.duckduckgo.com/lite/", data=data, timeout=20)
    if r.status_code == 202:
        raise WebError("DuckDuckGo Lite asks for a captcha")
    links = []
    for m in re.finditer(r"<a\b([^>]*\bresult-link\b[^>]*)>(.*?)</a>", r.text, re.S):
        href = _attrs("<a " + m.group(1) + ">").get("href", "")
        links.append((html_to_text(m.group(2)), _ddg_url(href)))
    snips = re.findall(r"""class=["']result-snippet["'][^>]*>(.*?)</td>""", r.text, re.S)
    return [(t, u, html_to_text(snips[i]) if i < len(snips) else "") for i, (t, u) in enumerate(links[:n])
            if u.startswith("http")]


def _bing_url(url):
    if "bing.com/ck/a" in url:
        v = urllib.parse.parse_qs(urllib.parse.urlparse(html.unescape(url)).query).get("u", [""])[0]
        if v.startswith("a1"):
            try:
                return base64.urlsafe_b64decode(v[2:] + "=" * (-len(v[2:]) % 4)).decode("utf-8", "replace")
            except Exception:
                pass
    return html.unescape(url)


def search_bing(q, n, region="", time_limit="", **_):
    params = {"q": q, "setlang": "ru" if region in ("", "ru") else "en"}
    if time_limit in ("d", "w", "m"):
        params["filters"] = {"d": 'ex1:"ez1"', "w": 'ex1:"ez2"', "m": 'ex1:"ez3"'}[time_limit]
    r = session().get("https://www.bing.com/search", params=params, timeout=20)
    out = []
    for blk in re.findall(r'<li class="b_algo".*?</li>', r.text, re.S)[:n]:
        m = re.search(r'<h2[^>]*><a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        sn = re.search(r"<p[^>]*>(.*?)</p>", blk, re.S)
        if m:
            out.append((html_to_text(m.group(2)), _bing_url(m.group(1)), html_to_text(sn.group(1)) if sn else ""))
    return out


def search_searx(q, n, searx=None, time_limit="", kind="web", **_):
    params = {"q": q, "format": "json"}
    if kind == "news":
        params["categories"] = "news"
    if time_limit in ("d", "w", "m", "y"):
        params["time_range"] = {"d": "day", "w": "week", "m": "month", "y": "year"}[time_limit]
    r = session().get(searx.rstrip("/") + "/search", params=params, timeout=20)
    return [(x.get("title", ""), x.get("url", ""), (x.get("content") or "")[:300]) for x in r.json().get("results", [])[:n]]


def search_wikipedia(q, n, lang="ru", **_):
    """Википедия: надёжный API без ключей. Язык: ru, en, de... (параметр region или lang)."""
    lang = lang if re.fullmatch(r"[a-z]{2,3}", lang or "") else "en"
    r = session().get(f"https://{lang}.wikipedia.org/w/api.php", timeout=20,
                      params={"action": "query", "list": "search", "srsearch": q, "srlimit": n, "format": "json",
                              "utf8": 1})
    out = []
    for x in r.json().get("query", {}).get("search", []):
        t = x["title"]
        out.append((t, f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(t.replace(' ', '_'))}",
                    html_to_text(x.get("snippet", ""))))
    return out


def web_search(q, n=5, region="", time_limit="", kind="web", searx=None, cancel=None):
    """-> (results, engine, errors). Поисковики пробуются по очереди, пока один не вернёт результат."""
    n = max(1, min(int(n), 10))
    q = q.strip()
    if kind == "wikipedia":
        lang = region if re.fullmatch(r"[a-z]{2,3}", region or "") else ("ru" if re.search(r"[а-яё]", q, re.I) else "en")
        engines = [("wikipedia", search_wikipedia)]
    else:
        engines = ([("searxng", search_searx)] if searx else []) + [("ddgs", search_ddgs)]
        if kind == "web":
            engines += [("duckduckgo", search_ddg_html), ("duckduckgo-lite", search_ddg_lite), ("bing", search_bing)]
        else:  # news: html-варианты новостей не умеют
            engines += [("bing", search_bing)]
        lang = region
    errors = []
    for name, fn in engines:
        if cancel is not None and cancel():
            raise WebError("cancelled")
        try:
            res = fn(q, n * 2, searx=searx, region=region, time_limit=time_limit, kind=kind, lang=lang)
        except Exception as e:
            errors.append(f"{name}: {str(e)[:90] or type(e).__name__}")
            continue
        seen, clean = set(), []
        for t, u, sn in res:
            u = clean_url(u)
            key = re.sub(r"^https?://(www\.)?", "", u).rstrip("/").lower()
            if not u.startswith("http") or key in seen:
                continue
            seen.add(key)
            clean.append((re.sub(r"\s+", " ", t).strip()[:140], u, re.sub(r"\s+", " ", sn).strip()[:300]))
            if len(clean) >= n:
                break
        if clean:
            return clean, name, errors
        errors.append(f"{name}: no results")
    return [], "", errors


# --------------------------------------------------------------------------- #
# Скачивание (wget) и произвольные запросы (curl)
# --------------------------------------------------------------------------- #
def filename_from_response(r, url):
    cd = r.headers.get("content-disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
    name = urllib.parse.unquote(m.group(1).strip().strip('"')) if m else ""
    if not name:
        name = urllib.parse.unquote(urllib.parse.urlparse(r.url or url).path.rsplit("/", 1)[-1])
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "download"
    return name[:150]


def download(url, dest_file, max_bytes, progress=None, cancel=None, headers=None, resume=False):
    """Потоковое скачивание во временный файл .part, затем переименование. -> (путь, байт, sha256, content-type)."""
    import os
    part = dest_file.with_name(dest_file.name + ".part")
    start = part.stat().st_size if resume and part.exists() else 0
    h = dict(headers or {})
    if start:
        h["Range"] = f"bytes={start}-"
    try:
        r = session().get(url, stream=True, timeout=(10, 30), headers=h, allow_redirects=True)
    except requests.exceptions.RequestException as e:
        raise WebError(f"{type(e).__name__}: {str(e)[:160]}")
    try:
        if r.status_code >= 400:
            raise WebError(f"HTTP {r.status_code} for {url}")
        if start and r.status_code != 206:
            start = 0  # сервер не умеет докачку: качаем заново
        total = int(r.headers.get("content-length") or 0) + start
        if total and total > max_bytes:
            raise WebError(f"file is {_h(total)}, limit is {_h(max_bytes)} (raise max_mb)")
        sha = hashlib.sha256()
        if start:
            with open(part, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    sha.update(b)
        done, t0, last = start, time.time(), 0.0
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        with open(part, "ab" if start else "wb") as f:
            for chunk in r.iter_content(1 << 16):
                if cancel is not None and cancel():
                    raise WebError("cancelled")
                f.write(chunk)
                sha.update(chunk)
                done += len(chunk)
                if done > max_bytes:
                    raise WebError(f"download exceeded {_h(max_bytes)} and was stopped")
                now = time.time()
                if progress and now - last > 0.5:
                    last = now
                    progress(done, total, done / max(now - t0, 0.01))
        os.replace(part, dest_file)
        return dest_file, done, sha.hexdigest(), r.headers.get("content-type", "").split(";")[0], r
    except WebError:
        if not resume:
            try:
                part.unlink()
            except OSError:
                pass
        raise
    finally:
        r.close()


def http_request(method, url, headers=None, body=None, timeout=30, max_bytes=2_000_000):
    """Один запрос без редиректов вручную: -> dict(status, reason, headers, body(text|None), size, url, elapsed)."""
    t0 = time.time()
    kw = {"headers": headers or {}, "timeout": (10, timeout), "stream": True, "allow_redirects": True}
    if body is not None and method not in ("GET", "HEAD"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        kw["data"] = data
        if "content-type" not in {k.lower() for k in kw["headers"]}:
            s = body.lstrip()[:1]
            kw["headers"]["Content-Type"] = "application/json" if s in "{[" else "application/x-www-form-urlencoded" \
                if "=" in body and "\n" not in body and " " not in body[:40] else "text/plain; charset=utf-8"
    try:
        r = session().request(method, url, **kw)
    except requests.exceptions.RequestException as e:
        raise WebError(f"{type(e).__name__}: {str(e)[:200]}")
    try:
        data, over = _read_limited(r, max_bytes)
    finally:
        r.close()
    ctype = r.headers.get("content-type", "")
    textual = any(x in ctype for x in ("text", "json", "xml", "javascript", "html", "yaml", "csv")) or not ctype
    return {"status": r.status_code, "reason": r.reason, "headers": dict(r.headers), "url": r.url,
            "history": [h.status_code for h in r.history], "elapsed": time.time() - t0, "size": len(data),
            "over": over, "ctype": ctype, "body": decode_body(r, data) if textual and method != "HEAD" else None}
