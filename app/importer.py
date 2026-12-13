#!/usr/bin/env python3
"""
txt-conversion: scan a directory for text files, convert them into a form
paperless-ngx accepts, extract story-code designators from the top of each
document, and upload them to paperless-ngx with those codes as tags.

Paperless-ngx only accepts text/plain and text/csv among text types, so:
  * text/plain, text/csv      -> normalized to UTF-8 and uploaded as .txt / .csv
  * text/html (and XHTML)     -> rendered to a searchable PDF (HTML_MODE=pdf, default)
                                 or stripped to plain text (HTML_MODE=text)
  * any other text/* (markdown, xml, json, code, ...) -> normalized to .txt
  * if libmagic would still classify the converted .txt as something paperless
    rejects, the text is rendered to PDF instead so it is never refused.
  * PDF (IMPORT_PDF=true, default) -> uploaded unchanged; story codes are read
                                 from its text layer, or, for scanned PDFs, from
                                 the OCR text paperless produces after import.
Other binary files (images, office documents, ...) are skipped.
"""
from __future__ import annotations

import argparse
import hashlib
import html as htmlmod
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import magic
import requests
from bs4 import BeautifulSoup
from charset_normalizer import from_bytes

log = logging.getLogger("txt-conversion")


# --------------------------------------------------------------------------- config

def _bool(v: str | None, default: bool = False) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _list(v: str | None) -> list[str]:
    if not v:
        return []
    return [x.strip() for x in re.split(r"[,\n]", v) if x.strip()]


DEFAULT_CODE_REGEX = r"(?<![A-Za-z0-9])[A-Z]{2}[A-Z0-9]{0,6}(?![A-Za-z0-9])"

# Uppercase words that commonly show up in headers/headlines but are not codes.
DEFAULT_STOPWORDS = {
    "A", "AN", "AND", "ARE", "AS", "AT", "BE", "BUT", "BY", "FOR", "FROM", "HAS",
    "HAVE", "HE", "HER", "HIS", "IN", "IS", "IT", "ITS", "NEW", "NOT", "OF", "ON",
    "OR", "OUT", "SHE", "THAT", "THE", "THEY", "THIS", "TO", "UP", "WAS", "WE",
    "WERE", "WILL", "WITH", "YOU", "AM", "PM", "UTC", "CST", "CDT", "EST", "EDT",
    "PST", "PDT", "MST", "MDT", "GMT", "HTML", "HEAD", "BODY", "TITLE", "DOCTYPE",
    "END", "MORE", "PAGE", "NO", "NOTE", "EDS", "ADV", "URGENT",
}


@dataclass
class Config:
    paperless_url: str
    token: str | None
    username: str | None
    password: str | None
    source_dir: Path
    state_dir: Path
    recursive: bool
    scan_interval: int
    min_file_age: int
    max_file_mb: float
    html_mode: str
    header_lines: int
    code_regex: re.Pattern
    code_line_regex: re.Pattern | None
    code_line_min_ratio: float
    allowlist: set[str]
    stopwords: set[str]
    tag_prefix: str
    tag_case: str
    extra_tags: list[str]
    after_import: str
    done_dir: Path | None
    dry_run: bool
    import_pdf: bool
    pdf_header_pages: int
    wait_for_task: bool
    task_timeout: int
    max_attempts: int
    verify_tls: bool | str
    exclude_globs: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        allow_raw = e("STORY_CODE_ALLOWLIST", "")
        allow: list[str] = []
        if allow_raw and Path(allow_raw).is_file():
            allow = [ln.split("#")[0].strip() for ln in Path(allow_raw).read_text().splitlines()]
            allow = [a for a in allow if a]
        else:
            allow = _list(allow_raw)
        line_re = e("STORY_CODE_LINE_REGEX", "")
        verify = e("PAPERLESS_VERIFY_TLS", "true")
        verify_tls: bool | str = verify if (verify and Path(verify).exists()) else _bool(verify, True)
        done = e("DONE_DIR", "")
        return cls(
            paperless_url=(e("PAPERLESS_URL", "") or "").rstrip("/"),
            token=e("PAPERLESS_TOKEN") or None,
            username=e("PAPERLESS_USERNAME") or None,
            password=e("PAPERLESS_PASSWORD") or None,
            source_dir=Path(e("SOURCE_DIR", "/source")),
            state_dir=Path(e("STATE_DIR", "/data")),
            recursive=_bool(e("RECURSIVE"), True),
            scan_interval=int(e("SCAN_INTERVAL", "300")),
            min_file_age=int(e("MIN_FILE_AGE", "30")),
            max_file_mb=float(e("MAX_FILE_MB", "50")),
            html_mode=(e("HTML_MODE", "pdf") or "pdf").lower(),
            header_lines=int(e("HEADER_LINES", "10")),
            code_regex=re.compile(e("STORY_CODE_REGEX", "") or DEFAULT_CODE_REGEX),
            code_line_regex=re.compile(line_re) if line_re else None,
            code_line_min_ratio=float(e("STORY_CODE_LINE_MIN_RATIO", "0.5")),
            allowlist={a.upper() for a in allow},
            stopwords=DEFAULT_STOPWORDS | {s.upper() for s in _list(e("STORY_CODE_STOPWORDS"))},
            tag_prefix=e("TAG_PREFIX", "") or "",
            tag_case=(e("TAG_CASE", "upper") or "upper").lower(),
            extra_tags=_list(e("EXTRA_TAGS")),
            after_import=(e("AFTER_IMPORT", "keep") or "keep").lower(),
            done_dir=Path(done) if done else None,
            dry_run=_bool(e("DRY_RUN"), False),
            import_pdf=_bool(e("IMPORT_PDF"), True),
            pdf_header_pages=int(e("PDF_HEADER_PAGES", "2")),
            wait_for_task=_bool(e("WAIT_FOR_TASK"), True),
            task_timeout=int(e("TASK_TIMEOUT", "600")),
            max_attempts=int(e("MAX_ATTEMPTS", "3")),
            verify_tls=verify_tls,
            exclude_globs=_list(e("EXCLUDE_GLOBS")),
        )

    def validate(self, need_api: bool) -> None:
        errs = []
        if need_api:
            if not self.paperless_url:
                errs.append("PAPERLESS_URL is required")
            if not self.token and not (self.username and self.password):
                errs.append("set PAPERLESS_TOKEN or PAPERLESS_USERNAME + PAPERLESS_PASSWORD")
        if self.html_mode not in ("pdf", "text"):
            errs.append("HTML_MODE must be 'pdf' or 'text'")
        if self.after_import not in ("keep", "move", "delete"):
            errs.append("AFTER_IMPORT must be keep, move or delete")
        if self.after_import == "move" and not self.done_dir:
            errs.append("AFTER_IMPORT=move needs DONE_DIR")
        if not self.source_dir.is_dir():
            errs.append(f"SOURCE_DIR {self.source_dir} does not exist")
        if errs:
            for x in errs:
                log.error(x)
            sys.exit(2)


# --------------------------------------------------------------------- detection

PAPERLESS_TEXT_MIMES = {"text/plain", "text/csv"}
EXTRA_TEXT_MIMES = {
    "application/json", "application/xml", "application/xhtml+xml",
    "application/javascript", "application/x-ndjson", "application/rtf",
    "application/x-subrip", "application/yaml",
}
HTML_EXTS = {".html", ".htm", ".xhtml", ".shtml", ".mht"}
_HTML_SNIFF = re.compile(rb"<\s*(!doctype\s+html|html[\s>]|head[\s>]|body[\s>]|p[\s>]|div[\s>]|br\s*/?>)", re.I)


def classify(path: Path, import_pdf: bool = True) -> str | None:
    """Return 'html', 'text', 'pdf', or None (not an importable file)."""
    try:
        mime = magic.from_file(str(path), mime=True) or ""
    except Exception as exc:  # unreadable
        log.debug("magic failed on %s: %s", path, exc)
        return None
    if mime == "inode/x-empty":
        return None
    if mime == "application/pdf":
        return "pdf" if import_pdf else None
    is_text = mime.startswith("text/") or mime in EXTRA_TEXT_MIMES
    if not is_text:
        return None
    if mime in ("text/html", "application/xhtml+xml"):
        return "html"
    # Catch HTML that libmagic calls text/plain or text/xml.
    with path.open("rb") as fh:
        head = fh.read(4096)
    if path.suffix.lower() in HTML_EXTS or _HTML_SNIFF.search(head):
        return "html"
    return "text"


def decode(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        best = from_bytes(raw).best()
        if best is not None:
            return str(best)
        return raw.decode("latin-1")


# -------------------------------------------------------------------- conversion

def html_to_text(markup: str) -> tuple[str, str | None]:
    soup = BeautifulSoup(markup, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else None
    for tag in soup(["script", "style", "noscript", "template", "head"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    text = soup.get_text("\n")
    lines = [ln.strip() for ln in text.splitlines()]
    out, blank = [], False
    for ln in lines:
        if ln:
            out.append(ln)
            blank = False
        elif not blank:
            out.append("")
            blank = True
    return "\n".join(out).strip() + "\n", (title or None)


def render_pdf(markup: str, title: str | None = None) -> bytes:
    """Render HTML to a searchable PDF. Only inline data: URIs are fetched, so a
    document never makes network requests or reads other local files."""
    from weasyprint import HTML  # imported lazily; heavy
    from weasyprint.urls import URLFetcher
    fetcher = URLFetcher(allowed_protocols={"data"}, timeout=5)
    return HTML(string=markup, url_fetcher=fetcher).write_pdf()


def text_to_pdf(text: str, title: str | None) -> bytes:
    markup = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{htmlmod.escape(title or '')}</title>"
        "<style>body{font-family:'DejaVu Sans Mono',monospace;font-size:10pt}"
        "pre{white-space:pre-wrap;word-wrap:break-word}</style></head><body><pre>"
        f"{htmlmod.escape(text)}</pre></body></html>"
    )
    return render_pdf(markup, title)


@dataclass
class Prepared:
    filename: str
    data: bytes
    mime: str
    text: str           # plain text used for story-code extraction
    title: str
    method: str         # how it was converted (for logs/state)


def pdf_text(data: bytes, pages: int) -> str:
    """Text of the first few pages of a PDF ('' if it has no text layer)."""
    import io
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        out = []
        for page in reader.pages[:max(pages, 1)]:
            out.append(page.extract_text() or "")
        return "\n".join(out)
    except Exception as exc:
        log.debug("could not read PDF text: %s", exc)
        return ""


def pdf_title(data: bytes) -> str | None:
    import io
    from pypdf import PdfReader
    try:
        meta = PdfReader(io.BytesIO(data)).metadata
        t = (meta.title or "").strip() if meta else ""
        return t or None
    except Exception:
        return None


def prepare(path: Path, kind: str, cfg: Config) -> Prepared:
    raw = path.read_bytes()
    if kind == "pdf":
        # paperless accepts PDFs as-is; only read the text for story codes.
        title = pdf_title(raw) or path.stem
        return Prepared(path.stem + ".pdf", raw, "application/pdf",
                        pdf_text(raw, cfg.pdf_header_pages), title, "pdf")
    text = decode(raw)
    stem = path.stem
    if kind == "html":
        plain, html_title = html_to_text(text)
        title = html_title or stem
        if cfg.html_mode == "pdf":
            try:
                pdf = render_pdf(text, title)
                return Prepared(f"{stem}.pdf", pdf, "application/pdf", plain, title, "html->pdf")
            except Exception as exc:
                log.warning("PDF render failed for %s (%s); falling back to text", path, exc)
        return _as_txt(stem, plain, title, "html->txt")
    # plain / other text types
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if magic.from_file(str(path), mime=True) == "text/csv" or path.suffix.lower() == ".csv":
        data = text.encode("utf-8")
        if magic.from_buffer(data, mime=True) in PAPERLESS_TEXT_MIMES:
            return Prepared(f"{stem}.csv", data, "text/csv", text, stem, "csv")
    return _as_txt(stem, text, stem, "txt")


def _as_txt(stem: str, text: str, title: str, method: str) -> Prepared:
    data = text.encode("utf-8")
    detected = magic.from_buffer(data, mime=True)
    if detected in PAPERLESS_TEXT_MIMES:
        return Prepared(f"{stem}.txt", data, "text/plain", text, title, method)
    # paperless sniffs the upload with libmagic too; if it would see e.g.
    # text/html or text/x-c it would refuse the file, so render to PDF instead.
    log.debug("%s would be sniffed as %s; rendering to PDF", stem, detected)
    return Prepared(f"{stem}.pdf", text_to_pdf(text, title), "application/pdf", text, title, method + "->pdf")


# ---------------------------------------------------------------- story codes

def _is_code_line(ln: str, cfg: Config) -> list[str]:
    """Return the codes on a line if it looks like a story-code line, else []."""
    if cfg.code_line_regex is not None:
        m = cfg.code_line_regex.search(ln)
        if not m:
            return []
        segment = m.group(1) if m.groups() else ln  # group 1 = text after a label
        cands = cfg.code_regex.findall(segment)
    else:
        cands = cfg.code_regex.findall(ln)
        if not cands:
            return []
        words = re.findall(r"[A-Za-z0-9]+", ln)
        if not cfg.allowlist and words and len(cands) / len(words) < cfg.code_line_min_ratio:
            return []  # mostly ordinary words: prose or a headline, not a code line
    out = []
    for c in cands:
        c = c if isinstance(c, str) else next((g for g in c if g), "")
        key = c.upper()
        if not key or key in cfg.stopwords:
            continue
        if cfg.allowlist and key not in cfg.allowlist:
            continue
        out.append(c)
    return out


def extract_codes(text: str, cfg: Config) -> list[str]:
    """Find story codes in the first HEADER_LINES non-blank lines.

    Codes are read from the first code-like line and any code-like lines that
    directly follow it; the block ends at a blank line or a line of ordinary
    text, so later lines (headline, byline, body) are not mined for codes.
    """
    found: list[str] = []
    seen_nonblank = 0
    in_block = False
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln:
            if in_block:
                break
            continue
        seen_nonblank += 1
        if seen_nonblank > cfg.header_lines:
            break
        codes = _is_code_line(ln, cfg)
        if codes:
            in_block = True
            for c in codes:
                if c.upper() not in (f.upper() for f in found):
                    found.append(c)
        elif in_block:
            break
    return found


def tag_name(code: str, cfg: Config) -> str:
    if cfg.tag_case == "upper":
        code = code.upper()
    elif cfg.tag_case == "lower":
        code = code.lower()
    return f"{cfg.tag_prefix}{code}"


# ------------------------------------------------------------------- paperless

class Paperless:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base = cfg.paperless_url
        self.s = requests.Session()
        self.s.verify = cfg.verify_tls
        self.s.headers["Accept"] = "application/json; version=5"
        if cfg.token:
            self.s.headers["Authorization"] = f"Token {cfg.token}"
        else:
            self.s.auth = (cfg.username, cfg.password)
        self._tags: dict[str, int] | None = None

    def _req(self, method: str, path: str, **kw) -> requests.Response:
        url = path if path.startswith("http") else f"{self.base}{path}"
        for attempt in range(4):
            try:
                r = self.s.request(method, url, timeout=120, **kw)
            except requests.RequestException as exc:
                if attempt == 3:
                    raise RuntimeError(f"{method} {url} failed: {exc.__class__.__name__}") from None
                log.debug("%s %s failed (%s); retrying", method, url, exc)
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 500 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {url} -> {r.status_code}: {r.text[:500]}")
            return r
        raise RuntimeError("unreachable")

    def ping(self) -> None:
        self._req("GET", "/api/tags/?page_size=1")

    def _load_tags(self) -> dict[str, int]:
        if self._tags is None:
            self._tags = {}
            url: str | None = "/api/tags/?page_size=1000"
            while url:
                data = self._req("GET", url).json()
                for t in data.get("results", []):
                    self._tags[t["name"].lower()] = t["id"]
                url = data.get("next")
        return self._tags

    def tag_id(self, name: str) -> int:
        tags = self._load_tags()
        if name.lower() in tags:
            return tags[name.lower()]
        # matching_algorithm 0 = "None": paperless will not auto-assign this tag
        # to other documents; it is only applied where we put it.
        try:
            r = self._req("POST", "/api/tags/", json={"name": name, "matching_algorithm": 0})
            tid = r.json()["id"]
        except RuntimeError:
            self._tags = None  # created concurrently? reload and look again
            tags = self._load_tags()
            if name.lower() not in tags:
                raise
            tid = tags[name.lower()]
        self._load_tags()[name.lower()] = tid
        log.info("created tag %r (id %s)", name, tid)
        return tid

    def upload(self, p: Prepared, tag_ids: list[int]) -> str:
        fields: list[tuple[str, str]] = [("title", p.title[:128])]
        fields += [("tags", str(t)) for t in tag_ids]
        r = self._req("POST", "/api/documents/post_document/",
                      data=fields, files={"document": (p.filename, p.data, p.mime)})
        task = r.json()
        return task if isinstance(task, str) else task.get("task_id", str(task))

    def wait_task(self, task_id: str) -> tuple[str, int | None, str]:
        deadline = time.time() + self.cfg.task_timeout
        delay = 2.0
        while time.time() < deadline:
            data = self._req("GET", f"/api/tasks/?task_id={task_id}").json()
            items = data if isinstance(data, list) else data.get("results", [])
            if items:
                t = items[0]
                status = t.get("status")
                if status == "SUCCESS":
                    doc = t.get("related_document")
                    return "SUCCESS", int(doc) if doc else None, t.get("result") or ""
                if status in ("FAILURE", "REVOKED"):
                    return status, None, t.get("result") or ""
            time.sleep(delay)
            delay = min(delay * 1.5, 15)
        return "TIMEOUT", None, f"task {task_id} not finished after {self.cfg.task_timeout}s"

    def document_content(self, doc_id: int) -> str:
        return self._req("GET", f"/api/documents/{doc_id}/?fields=id,content").json().get("content") or ""

    def find_by_checksum(self, md5: str) -> int | None:
        data = self._req("GET", f"/api/documents/?checksum__iexact={md5}&page_size=1").json()
        res = data.get("results", [])
        return res[0]["id"] if res else None

    def add_tags(self, doc_id: int, tag_ids: list[int]) -> None:
        if not tag_ids:
            return
        self._req("POST", "/api/documents/bulk_edit/", json={
            "documents": [doc_id], "method": "modify_tags",
            "parameters": {"add_tags": tag_ids, "remove_tags": []},
        })


# ----------------------------------------------------------------------- state

class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("""CREATE TABLE IF NOT EXISTS files(
            path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha256 TEXT,
            status TEXT, attempts INTEGER DEFAULT 0, doc_id INTEGER,
            tags TEXT, method TEXT, message TEXT, updated REAL)""")
        self.db.commit()

    def recheck_skipped_pdfs(self) -> None:
        """Files skipped as 'not_text' before PDF import existed: forget the
        PDFs among them so they are picked up on this scan (runs once)."""
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        if self.db.execute("SELECT 1 FROM meta WHERE k='pdf_recheck'").fetchone():
            return
        n = 0
        for (path,) in self.db.execute("SELECT path FROM files WHERE status='not_text'").fetchall():
            if Path(path).is_file() and classify(Path(path)) == "pdf":
                self.db.execute("DELETE FROM files WHERE path=?", (path,))
                n += 1
        self.db.execute("INSERT INTO meta VALUES('pdf_recheck','1')")
        self.db.commit()
        if n:
            log.info("re-queued %d PDF(s) that earlier scans skipped", n)

    def get(self, path: str) -> dict | None:
        cur = self.db.execute("SELECT size,mtime,sha256,status,attempts FROM files WHERE path=?", (path,))
        row = cur.fetchone()
        if not row:
            return None
        return dict(zip(("size", "mtime", "sha256", "status", "attempts"), row))

    def imported_hash(self, sha: str) -> str | None:
        row = self.db.execute(
            "SELECT path FROM files WHERE sha256=? AND status IN ('imported','duplicate') LIMIT 1",
            (sha,)).fetchone()
        return row[0] if row else None

    def put(self, path: str, **kw) -> None:
        kw["updated"] = time.time()
        cols = ["path"] + list(kw)
        vals = [path] + list(kw.values())
        sets = ",".join(f"{c}=excluded.{c}" for c in kw)
        self.db.execute(
            f"INSERT INTO files({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
            f"ON CONFLICT(path) DO UPDATE SET {sets}", vals)
        self.db.commit()


# ------------------------------------------------------------------------ main

FINAL = {"imported", "duplicate", "not_text", "too_large", "empty", "gave_up"}


def iter_files(cfg: Config):
    it = cfg.source_dir.rglob("*") if cfg.recursive else cfg.source_dir.glob("*")
    for p in sorted(it):
        rel = p.relative_to(cfg.source_dir)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if cfg.done_dir and cfg.done_dir in p.parents:
            continue
        if any(p.match(g) for g in cfg.exclude_globs):
            continue
        if p.is_file() and not p.is_symlink():
            yield p


def process(path: Path, cfg: Config, state: State, api: Paperless | None) -> str:
    key = str(path)
    st = path.stat()
    prev = state.get(key)
    if prev and prev["size"] == st.st_size and prev["mtime"] == st.st_mtime:
        if prev["status"] in FINAL:
            return "seen"
        if (prev["attempts"] or 0) >= cfg.max_attempts:
            state.put(key, status="gave_up")
            return "gave_up"
    if time.time() - st.st_mtime < cfg.min_file_age:
        return "too_new"
    if st.st_size == 0:
        state.put(key, size=st.st_size, mtime=st.st_mtime, status="empty")
        return "empty"
    if st.st_size > cfg.max_file_mb * 1024 * 1024:
        state.put(key, size=st.st_size, mtime=st.st_mtime, status="too_large")
        return "too_large"

    kind = classify(path, cfg.import_pdf)
    if kind is None:
        state.put(key, size=st.st_size, mtime=st.st_mtime, status="not_text")
        log.debug("skip (not text): %s", path)
        return "not_text"

    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    other = state.imported_hash(sha)
    if other and other != key:
        state.put(key, size=st.st_size, mtime=st.st_mtime, sha256=sha, status="duplicate",
                  message=f"same content as {other}")
        log.info("skip (same content already imported from %s): %s", other, path)
        return "duplicate"

    prep = prepare(path, kind, cfg)
    if kind != "pdf" and not prep.text.strip():
        state.put(key, size=st.st_size, mtime=st.st_mtime, sha256=sha, status="empty")
        return "empty"
    codes = extract_codes(prep.text, cfg)
    tags = [tag_name(c, cfg) for c in codes] + cfg.extra_tags

    if cfg.dry_run or api is None:
        log.info("[dry-run] %s -> %s (%s) title=%r tags=%s",
                 path, prep.filename, prep.method, prep.title, tags)
        return "dry_run"

    attempts = (prev["attempts"] if prev else 0) + 1
    try:
        tag_ids = [api.tag_id(t) for t in tags]
        task = api.upload(prep, tag_ids)
        log.info("uploaded %s as %s (%s) tags=%s task=%s", path, prep.filename, prep.method, tags, task)
        status, doc_id, msg = ("QUEUED", None, "") if not cfg.wait_for_task else api.wait_task(task)
    except Exception as exc:
        log.error("failed %s: %s", path, exc)
        state.put(key, size=st.st_size, mtime=st.st_mtime, sha256=sha, status="error",
                  attempts=attempts, message=str(exc)[:1000])
        return "error"

    common = dict(size=st.st_size, mtime=st.st_mtime, sha256=sha, attempts=attempts,
                  tags=json.dumps(tags), method=prep.method)
    if status in ("SUCCESS", "QUEUED"):
        if kind == "pdf" and not codes and doc_id:
            # Scanned PDF (no text layer) or codes not found locally: use the
            # text paperless extracted/OCR'd and tag the document afterwards.
            try:
                ocr_codes = extract_codes(api.document_content(doc_id), cfg)
                if ocr_codes:
                    new = [tag_name(c, cfg) for c in ocr_codes]
                    api.add_tags(doc_id, [api.tag_id(t) for t in new])
                    tags = new + tags
                    common["tags"] = json.dumps(tags)
                    log.info("tagged %s from paperless OCR text: %s", path, new)
            except Exception as exc:
                log.warning("could not read paperless content for document %s: %s", doc_id, exc)
        state.put(key, status="imported", doc_id=doc_id, message=msg[:1000], **common)
        log.info("imported %s -> document %s", path, doc_id if doc_id else "(queued)")
        after_import(path, cfg)
        return "imported"
    if "duplicate" in msg.lower():
        doc_id = api.find_by_checksum(hashlib.md5(prep.data).hexdigest())
        if doc_id:
            api.add_tags(doc_id, tag_ids)
        state.put(key, status="duplicate", doc_id=doc_id, message=msg[:1000], **common)
        log.info("duplicate in paperless: %s (document %s, tags ensured)", path, doc_id)
        after_import(path, cfg)
        return "duplicate"
    state.put(key, status="error", message=f"{status}: {msg}"[:1000], **common)
    log.error("paperless rejected %s: %s %s", path, status, msg)
    return "error"


def after_import(path: Path, cfg: Config) -> None:
    try:
        if cfg.after_import == "delete":
            path.unlink()
        elif cfg.after_import == "move" and cfg.done_dir:
            dest = cfg.done_dir / path.relative_to(cfg.source_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), dest)
    except OSError as exc:
        log.warning("could not %s %s: %s", cfg.after_import, path, exc)


def scan(cfg: Config, state: State, api: Paperless | None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for p in iter_files(cfg):
        try:
            r = process(p, cfg, state, api)
        except Exception as exc:  # never let one file stop the scan
            log.exception("unexpected error on %s: %s", p, exc)
            r = "error"
        counts[r] = counts.get(r, 0) + 1
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="scan once and exit (overrides SCAN_INTERVAL)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be imported; upload nothing")
    ap.add_argument("--test-codes", nargs="+", metavar="FILE",
                    help="print detected type, conversion and story codes for files, then exit")
    args = ap.parse_args()

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("weasyprint", "fontTools", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)
    cfg = Config.from_env()

    if args.test_codes:
        for f in args.test_codes:
            p = Path(f)
            kind = classify(p, cfg.import_pdf)
            if kind is None:
                print(f"{p}: not a text or PDF file (skipped)")
                continue
            prep = prepare(p, kind, cfg)
            codes = extract_codes(prep.text, cfg)
            print(f"{p}: {kind} -> {prep.filename} [{prep.method}] title={prep.title!r}")
            print(f"    story codes: {codes}")
            print(f"    tags: {[tag_name(c, cfg) for c in codes] + cfg.extra_tags}")
        return

    cfg.dry_run = cfg.dry_run or args.dry_run
    cfg.validate(need_api=not cfg.dry_run)
    state = State(cfg.state_dir / "state.db")
    if cfg.import_pdf:
        state.recheck_skipped_pdfs()
    api = None if cfg.dry_run else Paperless(cfg)
    if api:
        delay = 5
        while True:
            try:
                api.ping()
                break
            except Exception as exc:
                if args.once:
                    log.error("cannot reach paperless at %s: %s", cfg.paperless_url, exc)
                    sys.exit(1)
                log.warning("paperless not reachable yet (%s); retrying in %ss", exc, delay)
                time.sleep(delay)
                delay = min(delay * 2, 300)
        log.info("connected to %s", cfg.paperless_url)

    once = args.once or cfg.scan_interval <= 0
    while True:
        counts = scan(cfg, state, api)
        log.info("scan complete: %s", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "nothing found")
        if once:
            break
        time.sleep(cfg.scan_interval)


if __name__ == "__main__":
    main()
