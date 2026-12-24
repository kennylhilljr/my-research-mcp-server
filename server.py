#!/usr/bin/env python3
"""
My Research MCP Server — Multi-Source Academic Search
=====================================================
An MCP server that lets you:
  - Search arXiv, Semantic Scholar, OpenAlex, CORE, Crossref,
    Harvard DASH, MIT DSpace, Cornell eCommons, Penn ScholarlyCommons
  - Download paper PDFs from any source (arXiv, DOI via Unpaywall, CORE)
  - Extract & index full text from every PDF (SQLite FTS5 + BM25)
  - Query across the full content of your entire local paper library
  - Search cloud vendor docs (AWS, GCP, Microsoft Learn)
  - Search & index IAM/identity documentation (26 OSS projects)
  - Search GitHub repos and code for implementations
  - Run SQL analytics over the paper index via DuckDB
  - Embed paper chunks and run semantic vector search (fastembed + HNSW)

Dependencies:  pip install mcp requests pymupdf duckdb google-auth fastembed
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus, urljoin

import fitz  # PyMuPDF
import requests
from mcp.server.fastmcp import FastMCP
from urllib3.util import parse_url

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
ARXIV_API_BASE = "http://export.arxiv.org/api/query"
PDF_BASE_URL = "https://arxiv.org/pdf"
ABS_BASE_URL = "https://arxiv.org/abs"

DEFAULT_DOWNLOAD_DIR = os.environ.get("ARXIV_DOWNLOAD_DIR", os.path.expanduser("~/arxiv-papers"))
DEFAULT_DB_PATH = os.environ.get(
    "ARXIV_DB_PATH", os.path.join(DEFAULT_DOWNLOAD_DIR, "arxiv_index.db")
)
CHUNK_SIZE = int(os.environ.get("ARXIV_CHUNK_SIZE", "1500"))       # chars per chunk
CHUNK_OVERLAP = int(os.environ.get("ARXIV_CHUNK_OVERLAP", "200"))  # overlap between chunks
RATE_LIMIT_SECONDS = 3

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "opensearch": "http://a9.com/-/spec/opensearch/1.1/",
    "arxiv": "http://arxiv.org/schemas/atom",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("arxiv-mcp")


def _safe_json_loads(raw, default=None):
    """Parse JSON with a fallback for corrupt or missing data."""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else []


# ═══════════════════════════════════════════════════════════════════════════
# DATABASE LAYER
# ═══════════════════════════════════════════════════════════════════════════

class PaperIndex:
    """SQLite + FTS5 index for extracted PDF text."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self):
        cur = self.conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS papers (
                arxiv_id      TEXT PRIMARY KEY,
                title         TEXT,
                authors       TEXT,   -- JSON array
                abstract      TEXT,
                categories    TEXT,   -- JSON array
                published     TEXT,
                pdf_path      TEXT,
                total_pages   INTEGER,
                indexed_at    TEXT,
                content_hash  TEXT    -- detect re-indexing needs
            );

            CREATE TABLE IF NOT EXISTS chunks (
                chunk_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                arxiv_id      TEXT NOT NULL,
                page_start    INTEGER,
                page_end      INTEGER,
                chunk_index   INTEGER,
                heading       TEXT,
                content       TEXT NOT NULL,
                FOREIGN KEY (arxiv_id) REFERENCES papers(arxiv_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_chunks_arxiv ON chunks(arxiv_id);
        """)
        # FTS5 virtual table — created separately so we can handle "already exists"
        try:
            cur.execute("""
                CREATE VIRTUAL TABLE chunks_fts USING fts5(
                    content, heading, arxiv_id,
                    content='chunks',
                    content_rowid='chunk_id',
                    tokenize='porter unicode61'
                );
            """)
            # Triggers to keep FTS in sync
            cur.executescript("""
                CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
                    INSERT INTO chunks_fts(rowid, content, heading, arxiv_id)
                    VALUES (new.chunk_id, new.content, new.heading, new.arxiv_id);
                END;

                CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, content, heading, arxiv_id)
                    VALUES ('delete', old.chunk_id, old.content, old.heading, old.arxiv_id);
                END;

                CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, content, heading, arxiv_id)
                    VALUES ('delete', old.chunk_id, old.content, old.heading, old.arxiv_id);
                    INSERT INTO chunks_fts(rowid, content, heading, arxiv_id)
                    VALUES (new.chunk_id, new.content, new.heading, new.arxiv_id);
                END;
            """)
        except sqlite3.OperationalError:
            pass  # already exists
        self.conn.commit()

    # ── Indexing ──────────────────────────────────────────────────────────

    def is_indexed(self, arxiv_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM papers WHERE arxiv_id = ?", (arxiv_id,)
        ).fetchone()
        return row is not None

    def needs_reindex(self, arxiv_id: str, content_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT content_hash FROM papers WHERE arxiv_id = ?", (arxiv_id,)
        ).fetchone()
        if row is None:
            return True
        return row["content_hash"] != content_hash

    def upsert_paper(self, meta: dict, chunks: list, pdf_path: str,
                     total_pages: int, content_hash: str):
        arxiv_id = meta["arxiv_id"]
        cur = self.conn.cursor()

        # Remove old data
        cur.execute("DELETE FROM chunks WHERE arxiv_id = ?", (arxiv_id,))
        cur.execute("DELETE FROM papers WHERE arxiv_id = ?", (arxiv_id,))

        # Insert paper record
        cur.execute("""
            INSERT INTO papers (arxiv_id, title, authors, abstract, categories,
                                published, pdf_path, total_pages, indexed_at, content_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            arxiv_id,
            meta.get("title", ""),
            json.dumps(meta.get("authors", [])),
            meta.get("summary", ""),
            json.dumps(meta.get("categories", [])),
            meta.get("published", ""),
            pdf_path,
            total_pages,
            datetime.now(timezone.utc).isoformat(),
            content_hash,
        ))

        # Insert chunks (FTS triggers handle the rest)
        for i, chunk in enumerate(chunks):
            cur.execute("""
                INSERT INTO chunks (arxiv_id, page_start, page_end, chunk_index,
                                    heading, content)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                arxiv_id,
                chunk.get("page_start"),
                chunk.get("page_end"),
                i,
                chunk.get("heading", ""),
                chunk["content"],
            ))

        self.conn.commit()
        logger.info(f"Indexed {arxiv_id}: {len(chunks)} chunks from {total_pages} pages")

    def remove_paper(self, arxiv_id: str):
        cur = self.conn.cursor()
        cur.execute("DELETE FROM chunks WHERE arxiv_id = ?", (arxiv_id,))
        cur.execute("DELETE FROM papers WHERE arxiv_id = ?", (arxiv_id,))
        self.conn.commit()

    # ── Querying ─────────────────────────────────────────────────────────

    # FTS5 column index of `content` in chunks_fts (content, heading, arxiv_id).
    FTS_CONTENT_COLUMN = 0

    def search(self, query: str, limit: int = 20, arxiv_ids: list = None) -> list:
        """Full-text search across all indexed paper content."""
        fts_query = self.to_fts_query(query)
        if not fts_query:
            return []
        try:
            return self._search_fts(fts_query, limit, arxiv_ids)
        except sqlite3.OperationalError as exc:
            # User-supplied FTS5 syntax (operators, NEAR, parentheses) can still
            # be malformed; retry once treating every token as a literal.
            literal = self.to_fts_query(query, literal=True)
            if not literal or literal == fts_query:
                raise
            logger.warning(
                f"FTS5 query {fts_query!r} failed ({exc}); retrying as literal {literal!r}"
            )
            return self._search_fts(literal, limit, arxiv_ids)

    def _search_fts(self, fts_query: str, limit: int, arxiv_ids: list = None) -> list:
        snippet_sql = (
            f"snippet(chunks_fts, {self.FTS_CONTENT_COLUMN}, '[', ']', '...', 32) AS snippet"
        )

        if arxiv_ids:
            placeholders = ",".join("?" for _ in arxiv_ids)
            sql = f"""
                SELECT c.chunk_id, c.arxiv_id, c.page_start, c.page_end,
                       c.heading, c.content, c.chunk_index,
                       p.title, p.authors,
                       {snippet_sql},
                       rank
                FROM chunks_fts
                JOIN chunks c ON c.chunk_id = chunks_fts.rowid
                JOIN papers p ON p.arxiv_id = c.arxiv_id
                WHERE chunks_fts MATCH ?
                  AND c.arxiv_id IN ({placeholders})
                ORDER BY rank
                LIMIT ?
            """
            params = [fts_query] + arxiv_ids + [limit]
        else:
            sql = f"""
                SELECT c.chunk_id, c.arxiv_id, c.page_start, c.page_end,
                       c.heading, c.content, c.chunk_index,
                       p.title, p.authors,
                       {snippet_sql},
                       rank
                FROM chunks_fts
                JOIN chunks c ON c.chunk_id = chunks_fts.rowid
                JOIN papers p ON p.arxiv_id = c.arxiv_id
                WHERE chunks_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """
            params = [fts_query, limit]

        rows = self.conn.execute(sql, params).fetchall()
        results = []
        for row in rows:
            results.append({
                "arxiv_id": row["arxiv_id"],
                "title": row["title"],
                "authors": _safe_json_loads(row["authors"]),
                "page_start": row["page_start"],
                "page_end": row["page_end"],
                "heading": row["heading"],
                "snippet": row["snippet"] or (row["content"] or "")[:200],
                "content": row["content"],
                "chunk_index": row["chunk_index"],
                "relevance_rank": row["rank"],
            })
        return results

    def get_paper_text(self, arxiv_id: str, page_start: int = None,
                       page_end: int = None) -> dict:
        """Get full or partial text of an indexed paper."""
        paper = self.conn.execute(
            "SELECT * FROM papers WHERE arxiv_id = ?", (arxiv_id,)
        ).fetchone()
        if not paper:
            return {"error": f"Paper {arxiv_id} not found in index."}

        if page_start is not None or page_end is not None:
            sql = "SELECT * FROM chunks WHERE arxiv_id = ?"
            params = [arxiv_id]
            if page_start is not None:
                sql += " AND page_end >= ?"
                params.append(page_start)
            if page_end is not None:
                sql += " AND page_start <= ?"
                params.append(page_end)
            sql += " ORDER BY chunk_index"
            chunks = self.conn.execute(sql, params).fetchall()
        else:
            chunks = self.conn.execute(
                "SELECT * FROM chunks WHERE arxiv_id = ? ORDER BY chunk_index",
                (arxiv_id,)
            ).fetchall()

        return {
            "arxiv_id": arxiv_id,
            "title": paper["title"],
            "authors": _safe_json_loads(paper["authors"]),
            "abstract": paper["abstract"],
            "total_pages": paper["total_pages"],
            "indexed_at": paper["indexed_at"],
            "chunks": [
                {
                    "page_start": c["page_start"],
                    "page_end": c["page_end"],
                    "heading": c["heading"],
                    "content": c["content"],
                }
                for c in chunks
            ],
        }

    def list_papers(self) -> list:
        rows = self.conn.execute("""
            SELECT p.arxiv_id, p.title, p.authors, p.categories, p.published,
                   p.total_pages, p.indexed_at, p.pdf_path,
                   COUNT(c.chunk_id) as chunk_count
            FROM papers p
            LEFT JOIN chunks c ON c.arxiv_id = p.arxiv_id
            GROUP BY p.arxiv_id
            ORDER BY p.indexed_at DESC
        """).fetchall()
        return [
            {
                "arxiv_id": r["arxiv_id"],
                "title": r["title"],
                "authors": _safe_json_loads(r["authors"]),
                "categories": _safe_json_loads(r["categories"]),
                "published": r["published"],
                "total_pages": r["total_pages"],
                "chunk_count": r["chunk_count"],
                "indexed_at": r["indexed_at"],
                "pdf_path": r["pdf_path"],
            }
            for r in rows
        ]

    def get_stats(self) -> dict:
        paper_count = self.conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        chunk_count = self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        total_pages = self.conn.execute(
            "SELECT COALESCE(SUM(total_pages), 0) FROM papers"
        ).fetchone()[0]
        return {
            "total_papers": paper_count,
            "total_chunks": chunk_count,
            "total_pages": total_pages,
            "db_path": self.db_path,
        }

    # FTS5 keywords are case-sensitive and only recognised in upper case.
    _FTS_KEYWORDS = frozenset({"AND", "OR", "NOT", "NEAR"})
    _FTS_OPERATOR_RE = re.compile(r"(?:^|\s)(?:AND|OR|NOT)(?=\s|$)|\bNEAR\s*\(")
    _FTS_BAREWORD_RE = re.compile(r"[A-Za-z0-9_]+")
    _FTS_PHRASE = r'"[^"]*(?:""[^"]*)*"\*?'
    _FTS_NATURAL_TOKEN_RE = re.compile(_FTS_PHRASE + r"|\S+")
    _FTS_OPERATOR_TOKEN_RE = re.compile(_FTS_PHRASE + r'|NEAR\(|[(),]|[^\s(),]+')

    @staticmethod
    def _fts_quote(text: str) -> str:
        """Render text as an FTS5 string literal, doubling embedded quotes."""
        return '"' + text.replace('"', '""') + '"'

    @classmethod
    def _fts_term(cls, token: str) -> str:
        """Render one user token as a safe FTS5 term ("" if nothing searchable)."""
        if len(token) >= 2 and token[0] == '"':
            phrase = token[:-1] if token.endswith("*") else token
            if len(phrase) >= 2 and phrase.endswith('"'):
                # Balanced, already-quoted phrase (optionally with prefix *).
                return token if phrase[1:-1].strip() else ""
        prefix = token.endswith("*")
        stem = token.rstrip("*")
        if not stem:
            return ""
        if cls._FTS_BAREWORD_RE.fullmatch(stem) and stem not in cls._FTS_KEYWORDS:
            term = stem
        else:
            term = cls._fts_quote(stem)
        return term + "*" if prefix else term

    @classmethod
    def to_fts_query(cls, query: str, literal: bool = False) -> str:
        """Convert a user query into a syntactically safe FTS5 MATCH expression.

        Bare tokens become FTS5 string literals when they contain anything other
        than ASCII letters/digits/underscore, so ``self-respect``, ``Q:A``,
        ``don't`` and ``O"Brien`` cannot be misread as column filters or
        syntax. Quoted phrases and trailing ``*`` prefixes are kept. Queries that
        use upper-case AND/OR/NOT or NEAR( keep their operator structure; only
        the operand tokens are quoted. ``literal=True`` ignores operator syntax
        and quotes every token (used as a fallback after a syntax error).
        """
        q = (query or "").strip()
        if not q:
            return ""
        if literal:
            terms = [cls._fts_quote(t) for t in q.split()]
            return " AND ".join(t for t in terms if t != '""')
        if cls._FTS_OPERATOR_RE.search(q):
            parts = []
            for tok in cls._FTS_OPERATOR_TOKEN_RE.findall(q):
                if tok in cls._FTS_KEYWORDS or tok in ("NEAR(", "(", ")", ","):
                    parts.append(tok)
                else:
                    term = cls._fts_term(tok)
                    if term:
                        parts.append(term)
            # Re-join without padding inside NEAR(...) / parentheses.
            out = " ".join(parts)
            return re.sub(r"\(\s+", "(", re.sub(r"\s+([),])", r"\1", out))
        terms = [cls._fts_term(t) for t in cls._FTS_NATURAL_TOKEN_RE.findall(q)]
        return " AND ".join(t for t in terms if t)


# ═══════════════════════════════════════════════════════════════════════════
# PDF TEXT EXTRACTION & CHUNKING
# ═══════════════════════════════════════════════════════════════════════════

def extract_text_from_pdf(pdf_path: str) -> list:
    """Extract text page-by-page from a PDF using PyMuPDF."""
    pages = []
    with fitz.open(pdf_path) as doc:
        for i, page in enumerate(doc):
            text = page.get_text("text")
            if text.strip():
                pages.append({"page": i + 1, "text": text})
    return pages


def detect_heading(line: str) -> str:
    """Heuristic: detect section headings in academic papers."""
    line = line.strip()
    if not line or len(line) > 120:
        return None
    # Numbered sections: "1. Introduction", "3.2 Methods", "A. Appendix"
    if re.match(r'^([A-Z]\.?\d*|[0-9]+\.?\d*\.?\d*)\s+[A-Z]', line):
        return line
    # ALL-CAPS headings
    if line.isupper() and 3 < len(line) < 80:
        return line
    # Common section titles
    common = ["abstract", "introduction", "related work", "background",
              "methods", "methodology", "approach", "model", "architecture",
              "experiments", "results", "evaluation", "discussion",
              "conclusion", "conclusions", "future work", "references",
              "acknowledgments", "acknowledgements", "appendix"]
    if line.lower().rstrip(".:") in common:
        return line
    return None


def chunk_pages(pages: list, chunk_size: int = CHUNK_SIZE,
                overlap: int = CHUNK_OVERLAP) -> list:
    """Split extracted page texts into overlapping chunks with heading detection."""
    chunks = []
    current_text = ""
    current_page_start = pages[0]["page"] if pages else 1
    current_page_end = current_page_start
    current_heading = ""

    for page_data in pages:
        page_num = page_data["page"]
        lines = page_data["text"].split("\n")

        for line in lines:
            heading = detect_heading(line)
            if heading:
                current_heading = heading

            current_text += line + "\n"
            current_page_end = page_num

            if len(current_text) >= chunk_size:
                chunks.append({
                    "content": current_text.strip(),
                    "page_start": current_page_start,
                    "page_end": current_page_end,
                    "heading": current_heading,
                })
                if overlap > 0 and len(current_text) > overlap:
                    current_text = current_text[-overlap:]
                else:
                    current_text = ""
                current_page_start = current_page_end

    if current_text.strip():
        chunks.append({
            "content": current_text.strip(),
            "page_start": current_page_start,
            "page_end": current_page_end,
            "heading": current_heading,
        })

    return chunks


def compute_content_hash(pdf_path: str) -> str:
    h = hashlib.sha256()
    with open(pdf_path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()[:16]


# ═══════════════════════════════════════════════════════════════════════════
# ARXIV API HELPERS
# ═══════════════════════════════════════════════════════════════════════════

def _make_rate_limiter(delay):
    """Create a rate-limiter closure that enforces *delay* seconds between calls."""
    state = {"last": 0.0}
    def _limit():
        elapsed = time.time() - state["last"]
        if elapsed < delay:
            time.sleep(delay - elapsed)
        state["last"] = time.time()
    return _limit

_rate_limit = _make_rate_limiter(RATE_LIMIT_SECONDS)  # arXiv (3s)


def _parse_entry(entry: ET.Element) -> dict:
    def _text(tag, ns="atom"):
        el = entry.find(f"{ns}:{tag}", NS) if ns else entry.find(tag)
        return el.text.strip() if el is not None and el.text else ""

    authors = []
    for a in entry.findall("atom:author", NS):
        n = a.find("atom:name", NS)
        if n is not None and n.text:
            authors.append(n.text.strip())

    categories = [c.get("term", "") for c in entry.findall("atom:category", NS) if c.get("term")]

    pdf_link, abs_link = "", ""
    for link in entry.findall("atom:link", NS):
        if link.get("title") == "pdf" or link.get("type") == "application/pdf":
            pdf_link = link.get("href", "")
        elif link.get("rel") == "alternate":
            abs_link = link.get("href", "")

    raw_id = _text("id")
    arxiv_id = raw_id.replace("http://arxiv.org/abs/", "").replace("https://arxiv.org/abs/", "")

    comment_el = entry.find("arxiv:comment", NS)
    journal_el = entry.find("arxiv:journal_ref", NS)
    pc_el = entry.find("arxiv:primary_category", NS)
    doi_el = entry.find("arxiv:doi", NS)

    return {
        "arxiv_id": arxiv_id,
        "title": " ".join(_text("title").split()),
        "authors": authors,
        "summary": " ".join(_text("summary").split()),
        "published": _text("published"),
        "updated": _text("updated"),
        "categories": categories,
        "primary_category": pc_el.get("term", "") if pc_el is not None else "",
        "comment": comment_el.text.strip() if comment_el is not None and comment_el.text else "",
        "journal_ref": (
            journal_el.text.strip() if journal_el is not None and journal_el.text else ""
        ),
        "doi": doi_el.text.strip() if doi_el is not None and doi_el.text else "",
        "pdf_url": pdf_link or f"{PDF_BASE_URL}/{arxiv_id}",
        "abs_url": abs_link or f"{ABS_BASE_URL}/{arxiv_id}",
    }


def _parse_feed(xml_text: str) -> dict:
    root = ET.fromstring(xml_text)
    tr = root.find("opensearch:totalResults", NS)
    si = root.find("opensearch:startIndex", NS)
    ipp = root.find("opensearch:itemsPerPage", NS)
    return {
        "total_results": int(tr.text) if tr is not None and tr.text else 0,
        "start_index": int(si.text) if si is not None and si.text else 0,
        "items_per_page": int(ipp.text) if ipp is not None and ipp.text else 0,
        "entries": [_parse_entry(e) for e in root.findall("atom:entry", NS)],
    }


# ═══════════════════════════════════════════════════════════════════════════
# MCP SERVER & TOOLS
# ═══════════════════════════════════════════════════════════════════════════

mcp = FastMCP("my-research")

_index = None

def _get_index() -> PaperIndex:
    global _index
    if _index is None:
        _index = PaperIndex(DEFAULT_DB_PATH)
    return _index


def _get_download_dir(custom: str = None) -> Path:
    d = Path(custom) if custom else Path(DEFAULT_DOWNLOAD_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _clamp(val, lo=1, hi=100):
    """Clamp an integer value to [lo, hi]."""
    return max(lo, min(hi, int(val)))


def _save_pdf(resp, filepath: Path) -> None:
    """Write a PDF response beside *filepath*, then move it into place.

    A dropped connection, an empty reply or a web page leaves an earlier copy as it was.
    """
    partial = filepath.with_name(f".{filepath.name}.{uuid.uuid4().hex}.part")
    try:
        with open(partial, "xb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        with open(partial, "rb") as f:
            if b"%PDF-" not in f.read(1024):
                raise ValueError("response is not a PDF")
        os.replace(partial, filepath)
    finally:
        partial.unlink(missing_ok=True)


def _is_https_on(url: str, hosts: tuple) -> bool:
    """True for an https URL on one of *hosts* or a subdomain of one.

    Parses with urllib3, as requests does, so both see the same host.
    """
    if "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parsed = parse_url(url)
    except ValueError:
        return False
    host = (parsed.host or "").lower()
    return (
        parsed.scheme == "https"
        and parsed.auth is None
        and any(host == h or host.endswith("." + h) for h in hosts)
    )


def _redact(text: str) -> str:
    """Remove search API keys from text that goes back to the client."""
    for secret in (GOOGLE_DEVKNOWLEDGE_API_KEY, BRAVE_SEARCH_API_KEY, SERPAPI_API_KEY):
        secret = (secret or "").strip()
        if secret:
            # As sent, in a URL, and as Python quotes it in a header error.
            for form in (secret, quote_plus(secret), repr(secret)[1:-1]):
                text = text.replace(form, "[redacted]")
    return text


def _index_downloaded_pdf(filepath, paper_meta, result, id_label):
    """Extract text from a downloaded PDF and index it. Mutates *result* in place."""
    try:
        idx = _get_index()
        pages = extract_text_from_pdf(str(filepath))
        chunks = chunk_pages(pages)
        content_hash = compute_content_hash(str(filepath))
        idx.upsert_paper(paper_meta, chunks, str(filepath), len(pages), content_hash)
        result["indexed"] = True
        result["total_pages"] = len(pages)
        result["total_chunks"] = len(chunks)
    except Exception as e:
        result["index_error"] = str(e)
        result["status"] = "downloaded_but_indexing_failed"
        logger.error(f"Indexing failed for {id_label}: {e}")


# ── arXiv API Tools ──────────────────────────────────────────────────────

@mcp.tool()
def search_arxiv(
    query: str,
    max_results: int = 10,
    start: int = 0,
    sort_by: str = "relevance",
    sort_order: str = "descending",
    category: str = None,
) -> str:
    """
    Search the arXiv API for papers matching a query (metadata search).

    This searches arXiv's online catalog. To search the full text of papers
    you've already downloaded and indexed, use query_papers instead.

    Args:
        query: arXiv query syntax. Field prefixes: ti: au: abs: cat: all:
               Boolean: AND, OR, ANDNOT. Example: "ti:transformer AND cat:cs.CL"
        max_results: 1-100 results to return (default 10).
        start: Paging offset (default 0).
        sort_by: "relevance", "lastUpdatedDate", or "submittedDate".
        sort_order: "descending" or "ascending".
        category: Optional category filter appended as AND (e.g. "cs.AI").

    Returns:
        JSON with total_results and entries list.
    """
    max_results = _clamp(max_results, 1, 100)

    search_query = f"({query}) AND cat:{category}" if category else query
    params = {
        "search_query": search_query,
        "start": start,
        "max_results": max_results,
        "sortBy": sort_by,
        "sortOrder": sort_order,
    }

    _rate_limit()
    logger.info(f"arXiv API search: {params}")
    resp = requests.get(ARXIV_API_BASE, params=params, timeout=30)
    resp.raise_for_status()
    return json.dumps(_parse_feed(resp.text), indent=2)


@mcp.tool()
def get_paper_metadata(arxiv_id: str) -> str:
    """
    Fetch metadata for one or more papers by arXiv ID from the arXiv API.

    Args:
        arxiv_id: Comma-separated IDs, e.g. "2301.12345" or "2301.12345,2302.67890".
    """
    id_list = ",".join(i.strip() for i in arxiv_id.split(",") if i.strip())
    params = {"id_list": id_list, "max_results": len(id_list.split(","))}
    _rate_limit()
    resp = requests.get(ARXIV_API_BASE, params=params, timeout=30)
    resp.raise_for_status()
    return json.dumps(_parse_feed(resp.text), indent=2)


# ── Download & Indexing Tools ────────────────────────────────────────────

@mcp.tool()
def download_paper(
    arxiv_id: str,
    auto_index: bool = True,
    download_dir: str = None,
) -> str:
    """
    Download a paper's PDF and automatically index its full text for search.

    Args:
        arxiv_id: arXiv paper ID (e.g. "2301.12345" or "2301.12345v2").
        auto_index: If True (default), immediately extract and index the text.
        download_dir: Custom download directory. Default: ~/arxiv-papers.

    Returns:
        JSON with file path, size, and indexing status.
    """
    target_dir = _get_download_dir(download_dir)
    clean_id = arxiv_id.strip().replace("/", "_")
    filepath = target_dir / f"{clean_id}.pdf"

    # Fetch metadata
    _rate_limit()
    meta_resp = requests.get(ARXIV_API_BASE,
                             params={"id_list": arxiv_id.strip(), "max_results": 1},
                             timeout=30)
    meta_resp.raise_for_status()
    meta = _parse_feed(meta_resp.text)
    paper_meta = meta["entries"][0] if meta["entries"] else {}

    # Download PDF
    pdf_url = f"{PDF_BASE_URL}/{arxiv_id.strip()}"
    _rate_limit()
    logger.info(f"Downloading {pdf_url}")
    pdf_resp = requests.get(pdf_url, timeout=120, stream=True)
    pdf_resp.raise_for_status()

    _save_pdf(pdf_resp, filepath)

    file_size = filepath.stat().st_size
    result = {
        "status": "downloaded",
        "file_path": str(filepath),
        "file_size_bytes": file_size,
        "file_size_mb": round(file_size / (1024 * 1024), 2),
        "arxiv_id": arxiv_id.strip(),
        "title": paper_meta.get("title", ""),
        "authors": paper_meta.get("authors", []),
        "pdf_url": pdf_url,
        "indexed": False,
    }

    if auto_index:
        _index_downloaded_pdf(filepath, paper_meta, result, arxiv_id)

    return json.dumps(result, indent=2)


@mcp.tool()
def index_paper(arxiv_id: str, pdf_path: str = None,
                download_dir: str = None) -> str:
    """
    Extract text from a downloaded PDF and index it for full-text search.

    Use this to manually index a paper, or re-index after updates.

    Args:
        arxiv_id: The arXiv ID of the paper.
        pdf_path: Explicit path to the PDF. If not given, looks in download_dir.
        download_dir: Where to look for the PDF. Default: ~/arxiv-papers.
    """
    idx = _get_index()

    if not pdf_path:
        target_dir = _get_download_dir(download_dir)
        clean_id = arxiv_id.strip().replace("/", "_")
        pdf_path = str(target_dir / f"{clean_id}.pdf")

    if not Path(pdf_path).exists():
        return json.dumps({"error": f"PDF not found at {pdf_path}. Download it first."})

    content_hash = compute_content_hash(pdf_path)
    if not idx.needs_reindex(arxiv_id, content_hash):
        return json.dumps({"status": "already_indexed", "arxiv_id": arxiv_id,
                           "message": "PDF content unchanged, skipping."})

    try:
        _rate_limit()
        meta_resp = requests.get(ARXIV_API_BASE,
                                 params={"id_list": arxiv_id.strip(), "max_results": 1},
                                 timeout=30)
        meta_resp.raise_for_status()
        meta = _parse_feed(meta_resp.text)
        paper_meta = meta["entries"][0] if meta["entries"] else {"arxiv_id": arxiv_id}
    except Exception as e:
        logger.debug("arXiv metadata fetch skipped for %s: %s", arxiv_id, e)
        paper_meta = {"arxiv_id": arxiv_id}

    pages = extract_text_from_pdf(pdf_path)
    chunks = chunk_pages(pages)
    idx.upsert_paper(paper_meta, chunks, pdf_path, len(pages), content_hash)

    return json.dumps({
        "status": "indexed",
        "arxiv_id": arxiv_id,
        "total_pages": len(pages),
        "total_chunks": len(chunks),
    })


@mcp.tool()
def index_all_papers(download_dir: str = None) -> str:
    """
    Scan the download directory and index all unindexed or changed PDFs.

    Args:
        download_dir: Directory to scan. Default: ~/arxiv-papers.

    Returns:
        Summary of how many papers were indexed, skipped, or errored.
    """
    target_dir = _get_download_dir(download_dir)
    idx = _get_index()

    indexed, skipped, errors = 0, 0, 0
    details = []

    for pdf_file in sorted(target_dir.glob("*.pdf")):
        arxiv_id = pdf_file.stem.replace("_", "/")
        try:
            content_hash = compute_content_hash(str(pdf_file))
            if not idx.needs_reindex(arxiv_id, content_hash):
                skipped += 1
                continue

            try:
                _rate_limit()
                meta_resp = requests.get(ARXIV_API_BASE,
                                         params={"id_list": arxiv_id, "max_results": 1},
                                         timeout=30)
                meta_resp.raise_for_status()
                meta = _parse_feed(meta_resp.text)
                paper_meta = meta["entries"][0] if meta["entries"] else {"arxiv_id": arxiv_id}
            except Exception as e:
                logger.debug("arXiv metadata fetch skipped for %s: %s", arxiv_id, e)
                paper_meta = {"arxiv_id": arxiv_id}

            pages = extract_text_from_pdf(str(pdf_file))
            chunks = chunk_pages(pages)
            idx.upsert_paper(paper_meta, chunks, str(pdf_file), len(pages), content_hash)
            indexed += 1
            details.append({"arxiv_id": arxiv_id, "status": "indexed",
                            "pages": len(pages), "chunks": len(chunks)})
        except Exception as e:
            errors += 1
            details.append({"arxiv_id": arxiv_id, "status": "error", "error": str(e)})
            logger.error(f"Error indexing {arxiv_id}: {e}")

    return json.dumps({
        "indexed": indexed,
        "skipped": skipped,
        "errors": errors,
        "total_scanned": indexed + skipped + errors,
        "details": details,
    }, indent=2)


# ── Full-Text Query Tools ───────────────────────────────────────────────

@mcp.tool()
def query_papers(
    query: str,
    max_results: int = 20,
    paper_ids: str = None,
) -> str:
    """
    Full-text search across the content of all indexed arXiv PDFs.

    This is the primary tool for finding specific information INSIDE papers —
    equations, methods, results, definitions, theorems, etc.

    Args:
        query: Search terms. Supports:
               - Natural language: "gradient descent convergence proof"
               - Boolean: "attention AND mechanism"
               - Phrases: '"self-supervised learning"'
               - Prefix: "transform*" matches transformer, transformation, etc.
               - FTS5 operators: NEAR(term1 term2, 10), NOT, OR
        max_results: Max chunks to return (default 20).
        paper_ids: Optional comma-separated arXiv IDs to restrict search to
                   specific papers. Leave empty to search all indexed papers.

    Returns:
        JSON with matching text chunks, their paper title, page numbers,
        section headings, and BM25 relevance ranking. Each result has a short
        `snippet` (matched terms wrapped in [brackets]) plus the full chunk
        `content`.
    """
    idx = _get_index()
    arxiv_ids = None
    if paper_ids:
        arxiv_ids = [i.strip() for i in paper_ids.split(",") if i.strip()]

    results = idx.search(query, limit=max_results, arxiv_ids=arxiv_ids)

    return json.dumps({
        "query": query,
        "results_count": len(results),
        "results": results,
    }, indent=2)


@mcp.tool()
def get_paper_text(
    arxiv_id: str,
    page_start: int = None,
    page_end: int = None,
) -> str:
    """
    Retrieve the full extracted text of an indexed paper, or a specific page range.

    Args:
        arxiv_id: The arXiv paper ID.
        page_start: Optional start page (1-based). Omit for full text.
        page_end: Optional end page (inclusive). Omit for full text.

    Returns:
        JSON with paper metadata and ordered text chunks.
    """
    idx = _get_index()
    result = idx.get_paper_text(arxiv_id, page_start, page_end)
    return json.dumps(result, indent=2)


@mcp.tool()
def list_indexed_papers() -> str:
    """
    List all papers in the full-text search index.

    Returns each paper's arXiv ID, title, authors, page/chunk counts, and index date.
    """
    idx = _get_index()
    papers = idx.list_papers()
    stats = idx.get_stats()
    return json.dumps({"stats": stats, "papers": papers}, indent=2)


@mcp.tool()
def remove_paper(arxiv_id: str) -> str:
    """
    Remove a paper from the full-text index (does not delete the PDF file).

    Args:
        arxiv_id: arXiv paper ID to remove.
    """
    idx = _get_index()
    if not idx.is_indexed(arxiv_id):
        return json.dumps({"error": f"{arxiv_id} is not in the index."})
    idx.remove_paper(arxiv_id)
    return json.dumps({"status": "removed", "arxiv_id": arxiv_id})


@mcp.tool()
def index_stats() -> str:
    """Get statistics: total papers, chunks, pages indexed, and database path."""
    idx = _get_index()
    return json.dumps(idx.get_stats(), indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# SEMANTIC SCHOLAR TOOLS
# ═══════════════════════════════════════════════════════════════════════════

SEMANTIC_SCHOLAR_API_BASE = "https://api.semanticscholar.org/graph/v1"
SS_FIELDS = "title,abstract,authors,year,externalIds,url,openAccessPdf,citationCount,fieldsOfStudy"
_ss_rate_limit = _make_rate_limiter(1.0)  # Semantic Scholar


def _ss_request(url: str, params: dict, max_retries: int = 3) -> requests.Response:
    """Make a Semantic Scholar API request with retry on 429."""
    for attempt in range(max_retries):
        _ss_rate_limit()
        resp = requests.get(url, params=params, timeout=30)
        if resp.status_code == 429:
            wait = min(2 ** (attempt + 1), 30)
            logger.warning(f"Semantic Scholar 429, retrying in {wait}s (attempt {attempt + 1})")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp
    resp.raise_for_status()  # raise the last 429
    return resp


@mcp.tool()
def search_semantic_scholar(
    query: str,
    max_results: int = 10,
    year: str = None,
    fields_of_study: str = None,
) -> str:
    """
    Search Semantic Scholar for papers across all major academic sources
    (arXiv, PubMed, ACM, IEEE, Springer, etc.).

    This is a cross-repository search that covers far more sources than arXiv alone.

    Args:
        query: Search terms matched against paper title and abstract.
               Supports + (require), - (exclude), | (OR), and "quotes" for phrases.
               Example: "policy as code" +LLM -robotics
        max_results: 1-100 results to return (default 10).
        year: Optional year filter. Examples: "2024", "2020-2024", "2020-", "-2023".
        fields_of_study: Optional comma-separated fields. Examples:
                         "Computer Science", "Computer Science,Linguistics".

    Returns:
        JSON with total results and paper entries including title, abstract,
        authors, year, citation count, external IDs (arXiv, DOI, etc.),
        and open-access PDF links when available.
    """
    max_results = _clamp(max_results, 1, 100)

    params = {
        "query": query,
        "limit": max_results,
        "fields": SS_FIELDS,
    }
    if year:
        params["year"] = year
    if fields_of_study:
        params["fieldsOfStudy"] = fields_of_study

    logger.info(f"Semantic Scholar search: {params}")
    resp = _ss_request(
        f"{SEMANTIC_SCHOLAR_API_BASE}/paper/search/bulk",
        params,
    )
    resp.raise_for_status()
    data = resp.json()

    entries = []
    for paper in data.get("data", []):
        authors = [a.get("name", "") for a in paper.get("authors", [])]
        ext_ids = paper.get("externalIds") or {}
        pdf_info = paper.get("openAccessPdf") or {}
        entries.append({
            "paper_id": paper.get("paperId", ""),
            "title": paper.get("title", ""),
            "authors": authors,
            "year": paper.get("year"),
            "abstract": paper.get("abstract", ""),
            "citation_count": paper.get("citationCount", 0),
            "fields_of_study": paper.get("fieldsOfStudy") or [],
            "arxiv_id": ext_ids.get("ArXiv", ""),
            "doi": ext_ids.get("DOI", ""),
            "corpus_id": ext_ids.get("CorpusId", ""),
            "url": paper.get("url", ""),
            "open_access_pdf": pdf_info.get("url", ""),
        })

    return json.dumps({
        "total_results": data.get("total", 0),
        "results_count": len(entries),
        "entries": entries,
    }, indent=2)


@mcp.tool()
def get_semantic_scholar_paper(paper_id: str) -> str:
    """
    Get detailed metadata for a paper from Semantic Scholar.

    Args:
        paper_id: Semantic Scholar paper ID, arXiv ID (prefix with "ArXiv:"),
                  DOI (prefix with "DOI:"), or Corpus ID (prefix with "CorpusId:").
                  Examples: "ArXiv:2509.07006", "DOI:10.1145/1234",
                  "649def34f8be52c8b66281af98ae884c09aef38b"
    """
    resp = _ss_request(
        f"{SEMANTIC_SCHOLAR_API_BASE}/paper/{paper_id}",
        {"fields": SS_FIELDS + ",references,citations"},
    )
    resp.raise_for_status()
    paper = resp.json()

    authors = [a.get("name", "") for a in paper.get("authors", [])]
    ext_ids = paper.get("externalIds") or {}
    pdf_info = paper.get("openAccessPdf") or {}

    refs = []
    for r in (paper.get("references") or [])[:20]:
        refs.append({
            "paper_id": r.get("paperId", ""),
            "title": r.get("title", ""),
        })

    cites = []
    for c in (paper.get("citations") or [])[:20]:
        cites.append({
            "paper_id": c.get("paperId", ""),
            "title": c.get("title", ""),
        })

    return json.dumps({
        "paper_id": paper.get("paperId", ""),
        "title": paper.get("title", ""),
        "authors": authors,
        "year": paper.get("year"),
        "abstract": paper.get("abstract", ""),
        "citation_count": paper.get("citationCount", 0),
        "fields_of_study": paper.get("fieldsOfStudy") or [],
        "arxiv_id": ext_ids.get("ArXiv", ""),
        "doi": ext_ids.get("DOI", ""),
        "corpus_id": ext_ids.get("CorpusId", ""),
        "url": paper.get("url", ""),
        "open_access_pdf": pdf_info.get("url", ""),
        "references": refs,
        "citations": cites,
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# DSPACE 8 GENERIC HELPERS (MIT, Harvard, Cornell, Penn)
# ═══════════════════════════════════════════════════════════════════════════

DSPACE8_REPOS = {
    "mit": {
        "name": "DSpace@MIT",
        "api_base": "https://dspace.mit.edu/server/api",
        "web_base": "https://dspace.mit.edu",
        "description": "150,000+ works: theses, articles, technical reports, "
                       "working papers by MIT researchers",
    },
    "harvard": {
        "name": "Harvard DASH",
        "api_base": "https://dash.harvard.edu/server/api",
        "web_base": "https://dash.harvard.edu",
        "description": (
            "58,000+ works: articles, working papers, theses, case studies "
            "by Harvard researchers"
        ),
    },
    "cornell": {
        "name": "Cornell eCommons",
        "api_base": "https://ecommons.cornell.edu/server/api",
        "web_base": "https://ecommons.cornell.edu",
        "description": "24,000+ works: CS, engineering, policy research by Cornell researchers",
    },
    "penn": {
        "name": "Penn ScholarlyCommons",
        "api_base": "https://repository.upenn.edu/server/api",
        "web_base": "https://repository.upenn.edu",
        "description": "43,000+ works: articles, theses, datasets by UPenn researchers",
    },
}

# item_type presets -> dc.type terms. Matching is done with a Solr clause on
# the tokenized dc.type field inside the discovery "query" parameter, e.g.
#   (narcissism) AND dc.type:(article OR thesis OR "working paper")
# Why not f.itemtype=<value>,equals: Harvard DASH has no "itemtype" discovery
# filter (returns HTTP 400), and repeated f.itemtype values are ANDed, so an
# "articles OR theses" filter cannot be expressed that way. dc.type tokens
# also match each repository's vocabulary ("Journal Article", "Thesis or
# Dissertation", "Dissertation/Thesis", ...). Items whose dc.type is "Other"
# (and Person/profile entities, which have no dc.type) are excluded by every
# preset except "any".
DSPACE8_ITEM_TYPES = {
    "scholarly": [
        "article", "thesis", "dissertation", "working paper", "report",
        "preprint", "book chapter", "book", "conference paper", "proceedings",
    ],
    "article": ["article"],
    "thesis": ["thesis", "dissertation"],
    "report": ["report", "working paper"],
    "book": ["book", "book chapter"],
    "dataset": ["dataset"],
    "any": None,
}

# search_field -> Solr field used to scope the discovery query.
DSPACE8_SEARCH_FIELDS = {
    "all": None,
    "title": "dc.title",
    "abstract": "dc.description.abstract",
    "author": "dc.contributor.author",
    "subject": "dc.subject",
}

_DSPACE8_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _dspace8_type_clause(item_type: str) -> str:
    """Map an item_type value to a Solr dc.type clause ("" = no filter).

    Presets come from DSPACE8_ITEM_TYPES. Any other non-empty value is treated
    as a literal dc.type phrase (e.g. "Technical Report").
    """
    key = (item_type or "any").strip()
    if key.lower() in DSPACE8_ITEM_TYPES:
        terms = DSPACE8_ITEM_TYPES[key.lower()]
    else:
        terms = [key]
    if not terms:
        return ""
    parts = []
    for term in terms:
        term = term.replace("\\", " ").replace('"', " ").strip()
        if term:
            parts.append(f'"{term}"' if " " in term else term)
    if not parts:
        return ""
    return "dc.type:(" + " OR ".join(parts) + ")"


def _dspace8_build_query(query: str, search_field: str = "all",
                         item_type: str = "scholarly") -> str:
    """Build the discovery "query" string for a DSpace 8 search.

    Raises ValueError for an unknown search_field.
    """
    field_key = (search_field or "all").strip().lower()
    if field_key not in DSPACE8_SEARCH_FIELDS:
        raise ValueError(
            "search_field must be one of: " + ", ".join(DSPACE8_SEARCH_FIELDS)
        )
    query = (query or "").strip()
    solr_field = DSPACE8_SEARCH_FIELDS[field_key]
    if query and solr_field:
        base = f"{solr_field}:({query})"
    else:
        base = query
    type_clause = _dspace8_type_clause(item_type)
    if base and type_clause:
        return f"({base}) AND {type_clause}"
    return base or type_clause


def _dspace8_http_error(repo: dict, exc: Exception, **context) -> dict:
    """Build the standard JSON error dict for a failed DSpace 8 request."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None:
        message = f"{repo['name']} request failed: HTTP {status}"
    else:
        message = f"{repo['name']} request failed: {exc}"
    err = {"error": message, "status_code": status, "source": repo["name"]}
    err.update(context)
    if status in (401, 403):
        err["hint"] = ("Item is private, withdrawn, or the identifier is not a "
                       "valid item UUID in this repository.")
    elif status == 404:
        err["hint"] = "No item with this UUID exists in this repository."
    elif status == 429:
        retry_after = (getattr(response, "headers", None) or {}).get("Retry-After")
        err["hint"] = "Rate limited by the repository; retry later."
        if retry_after:
            err["retry_after"] = retry_after
    return err


def _dspace8_parse_item(item: dict, web_base: str) -> dict:
    """Parse a DSpace 8 item into a clean dict."""
    metadata = item.get("metadata", {})

    def _first(key):
        vals = metadata.get(key, [])
        return vals[0].get("value", "") if vals else ""

    def _all(key):
        return [v.get("value", "") for v in metadata.get(key, [])]

    return {
        "uuid": item.get("uuid", ""),
        "title": _first("dc.title") or item.get("name", ""),
        "authors": _all("dc.contributor.author"),
        "abstract": _first("dc.description.abstract"),
        "date_issued": _first("dc.date.issued"),
        "type": _first("dc.type"),
        "department": _first("dc.contributor.department")
                      or _first("dc.contributor.other"),
        "handle_url": f"{web_base}/handle/{item.get('handle', '')}",
        "publisher": _first("dc.publisher"),
        "journal": _first("dc.relation.journal")
                   or _first("dc.source"),
        "doi": _first("dc.identifier.doi")
               or _first("dc.relation.isversionof"),
        "subjects": _all("dc.subject"),
    }


def _dspace8_search(repo_key: str, query: str, max_results: int,
                    item_type: str = "scholarly",
                    search_field: str = "all") -> dict:
    """Search a DSpace 8 repository via /discover/search/objects.

    Returns the result dict, or a dict with an "error" key on bad input or a
    failed HTTP request.
    """
    repo = DSPACE8_REPOS[repo_key]
    api_base = repo["api_base"]

    try:
        solr_query = _dspace8_build_query(query, search_field, item_type)
    except ValueError as e:
        return {"error": str(e), "source": repo["name"], "query": query}

    params = {"dsoType": "ITEM", "size": max_results}
    if solr_query:
        params["query"] = solr_query

    logger.info(f"{repo['name']} search: {solr_query!r}")
    try:
        resp = requests.get(
            f"{api_base}/discover/search/objects",
            params=params,
            headers={"Accept": "application/json"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return _dspace8_http_error(repo, e, query=query)

    sr = data.get("_embedded", {}).get("searchResult", {})
    page = sr.get("page", {})
    total = page.get("totalElements", 0)

    entries = []
    for obj in sr.get("_embedded", {}).get("objects", []):
        item = obj.get("_embedded", {}).get("indexableObject", {})
        entries.append(_dspace8_parse_item(item, repo["web_base"]))

    return {
        "total_results": total,
        "results_count": len(entries),
        "source": repo["name"],
        "query": query,
        "search_field": search_field,
        "item_type": item_type,
        "entries": entries,
    }


def _dspace8_get_item(repo_key: str, uuid: str) -> dict:
    """Get full metadata + bitstreams for a DSpace 8 item.

    Returns a dict with "error", "status_code" and "uuid" keys when the UUID is
    malformed or the item request fails (e.g. 401 private / 404 missing).
    """
    repo = DSPACE8_REPOS[repo_key]
    api_base = repo["api_base"]

    uuid = (uuid or "").strip()
    if not _DSPACE8_UUID_RE.match(uuid):
        return {
            "error": f"Invalid item UUID for {repo['name']}: {uuid!r}",
            "status_code": None,
            "source": repo["name"],
            "uuid": uuid,
        }

    try:
        resp = requests.get(
            f"{api_base}/core/items/{uuid}",
            headers={"Accept": "application/json"},
            timeout=30,
        )
        resp.raise_for_status()
        item = resp.json()
    except requests.RequestException as e:
        return _dspace8_http_error(repo, e, uuid=uuid)

    bitstreams = []
    try:
        bs_resp = requests.get(
            f"{api_base}/core/items/{uuid}/bundles",
            headers={"Accept": "application/json"},
            timeout=30,
        )
        bs_resp.raise_for_status()
        bundles = bs_resp.json().get("_embedded", {}).get("bundles", [])
        for bundle in bundles:
            if bundle.get("name") == "ORIGINAL":
                bs_list_resp = requests.get(
                    f"{api_base}/core/bundles/{bundle['uuid']}/bitstreams",
                    params={"embed": "format"},
                    headers={"Accept": "application/json"},
                    timeout=30,
                )
                bs_list_resp.raise_for_status()
                for b in bs_list_resp.json().get("_embedded", {}).get("bitstreams", []):
                    # DSpace 8 keeps the type on the embedded format record;
                    # older items may still carry dc.format.mimetype.
                    fmt = (b.get("_embedded") or {}).get("format") or {}
                    meta_mime = (b.get("metadata") or {}).get("dc.format.mimetype") or [{}]
                    bitstreams.append({
                        "name": b.get("name", ""),
                        "size_bytes": b.get("sizeBytes", 0),
                        "mime_type": fmt.get("mimetype") or meta_mime[0].get("value", ""),
                        "format": fmt.get("shortDescription", ""),
                        "retrieve_link": f"{api_base}/core/bitstreams/{b['uuid']}/content",
                    })
    except Exception as e:
        logger.debug("Bitstream fetch skipped: %s", e)

    result = _dspace8_parse_item(item, repo["web_base"])
    result["bitstreams"] = bitstreams
    return result


# ── DSpace@MIT ──────────────────────────────────────────────────────────

@mcp.tool()
def search_mit_dspace(
    query: str,
    max_results: int = 10,
    search_field: str = "all",
    item_type: str = "scholarly",
) -> str:
    """
    Search MIT's DSpace institutional repository for technical reports,
    theses, white papers, and peer-reviewed articles by MIT researchers.
    150,000+ works across all departments (DSpace 8 discovery API).

    Args:
        query: Search terms (Solr/Lucene syntax such as AND, OR, quotes is passed through).
        max_results: 1-100 results to return (default 10).
        search_field: Where to search. Options:
                      "all" (default) — all indexed metadata and full text.
                      "title" — dc.title only.
                      "abstract" — dc.description.abstract only.
                      "author" — dc.contributor.author only.
                      "subject" — dc.subject only.
        item_type: Filter on the item's dc.type (default "scholarly").
                   "scholarly" — articles, theses, working papers, reports,
                   preprints, books, book chapters, conference papers;
                   excludes "Other" items. "article", "thesis", "report",
                   "book", "dataset" — that type only. "any" — no filter.
                   Any other value is matched as a literal dc.type phrase.

    Returns:
        JSON with matching items including uuid, title, authors, abstract,
        department, date, handle URL, and document type. On failure, JSON
        with "error" and "status_code".
    """
    max_results = _clamp(max_results, 1, 100)
    return json.dumps(
        _dspace8_search("mit", query, max_results, item_type=item_type,
                        search_field=search_field),
        indent=2,
    )


@mcp.tool()
def get_mit_dspace_item(uuid: str) -> str:
    """
    Get full metadata and downloadable files for an item in MIT's DSpace
    repository.

    Args:
        uuid: The UUID of the item (from search_mit_dspace results).

    Returns:
        JSON with metadata and bitstreams (file name, size, MIME type,
        download link). On failure, JSON with "error", "status_code", "uuid".
    """
    return json.dumps(_dspace8_get_item("mit", uuid), indent=2)


# ── Harvard DASH ────────────────────────────────────────────────────────

@mcp.tool()
def search_harvard_dash(query: str, max_results: int = 10,
                        item_type: str = "scholarly") -> str:
    """
    Search Harvard's DASH open-access repository for scholarly works.
    58,000+ works: articles, working papers, theses, case studies.

    Args:
        query: Search terms (matched against title, abstract, metadata).
        max_results: 1-100 results to return (default 10).
        item_type: Filter on the item's dc.type (default "scholarly").
                   "scholarly" — articles, theses, working papers, reports,
                   preprints, books, book chapters, conference papers;
                   excludes "Other" items (e.g. film-archive calendars) and
                   person profiles. "article", "thesis", "report", "book",
                   "dataset" — that type only. "any" — no filter.
                   Any other value is matched as a literal dc.type phrase.
    """
    max_results = _clamp(max_results, 1, 100)
    return json.dumps(
        _dspace8_search("harvard", query, max_results, item_type=item_type),
        indent=2,
    )


@mcp.tool()
def get_harvard_dash_item(uuid: str) -> str:
    """
    Get full metadata and downloadable files for a Harvard DASH item.

    Args:
        uuid: The UUID of the item (from search results).
    """
    return json.dumps(_dspace8_get_item("harvard", uuid), indent=2)


# ── Cornell eCommons ────────────────────────────────────────────────────

@mcp.tool()
def search_cornell_ecommons(query: str, max_results: int = 10,
                            item_type: str = "scholarly") -> str:
    """
    Search Cornell's eCommons repository for scholarly works.
    24,000+ works: strong in CS, engineering, and policy research.
    Includes theses, articles, technical reports, and datasets.

    Args:
        query: Search terms (matched against title, abstract, metadata).
        max_results: 1-100 results to return (default 10).
        item_type: Filter on the item's dc.type (default "scholarly").
                   "scholarly" — articles, theses, working papers, reports,
                   preprints, books, book chapters, conference papers;
                   excludes "Other" items. "article", "thesis", "report",
                   "book", "dataset" — that type only. "any" — no filter.
                   Any other value is matched as a literal dc.type phrase.
    """
    max_results = _clamp(max_results, 1, 100)
    return json.dumps(
        _dspace8_search("cornell", query, max_results, item_type=item_type),
        indent=2,
    )


@mcp.tool()
def get_cornell_ecommons_item(uuid: str) -> str:
    """
    Get full metadata and downloadable files for a Cornell eCommons item.

    Args:
        uuid: The UUID of the item (from search results).
    """
    return json.dumps(_dspace8_get_item("cornell", uuid), indent=2)


# ── Penn ScholarlyCommons ──────────────────────────────────────────────

@mcp.tool()
def search_penn_scholarly(query: str, max_results: int = 10,
                          item_type: str = "scholarly") -> str:
    """
    Search UPenn's ScholarlyCommons repository for scholarly works.
    43,000+ works: articles, theses, datasets, conference papers.
    Strong in AI ethics, governance, and policy research.

    Args:
        query: Search terms (matched against title, abstract, metadata).
        max_results: 1-100 results to return (default 10).
        item_type: Filter on the item's dc.type (default "scholarly").
                   "scholarly" — articles, theses, working papers, reports,
                   preprints, books, book chapters, conference papers;
                   excludes "Other" items. "article", "thesis", "report",
                   "book", "dataset" — that type only. "any" — no filter.
                   Any other value is matched as a literal dc.type phrase.
    """
    max_results = _clamp(max_results, 1, 100)
    return json.dumps(
        _dspace8_search("penn", query, max_results, item_type=item_type),
        indent=2,
    )


@mcp.tool()
def get_penn_scholarly_item(uuid: str) -> str:
    """
    Get full metadata and downloadable files for a Penn ScholarlyCommons item.

    Args:
        uuid: The UUID of the item (from search results).
    """
    return json.dumps(_dspace8_get_item("penn", uuid), indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# DOI TOOLS (Crossref, DataCite, Unpaywall, Content Negotiation)
# ═══════════════════════════════════════════════════════════════════════════

CROSSREF_API_BASE = "https://api.crossref.org/works"
DATACITE_API_BASE = "https://api.datacite.org/dois"
UNPAYWALL_API_BASE = "https://api.unpaywall.org/v2"
UNPAYWALL_EMAIL = os.environ.get("UNPAYWALL_EMAIL", "research-mcp@example.com")

_DOI_PREFIXES = ["https://doi.org/", "http://doi.org/", "doi:"]


def _clean_doi(doi: str) -> str:
    """Strip common URL/scheme prefixes from a DOI string."""
    doi = doi.strip()
    for prefix in _DOI_PREFIXES:
        if doi.lower().startswith(prefix.lower()):
            doi = doi[len(prefix):]
    return doi


def _parse_crossref(item: dict) -> dict:
    """Parse a Crossref work item into a clean dict."""
    authors = []
    for a in item.get("author", []):
        name = f"{a.get('given', '')} {a.get('family', '')}".strip()
        if name:
            authors.append(name)

    container = item.get("container-title", [])
    journal = container[0] if container else ""

    published_parts = item.get("published-print", item.get("published-online", {}))
    date_parts = published_parts.get("date-parts", [[]])[0]
    date_str = "-".join(str(d) for d in date_parts) if date_parts else ""

    abstract = item.get("abstract", "")
    # Crossref abstracts sometimes contain JATS XML tags
    if abstract:
        abstract = re.sub(r"<[^>]+>", "", abstract).strip()

    return {
        "doi": item.get("DOI", ""),
        "title": item.get("title", [""])[0] if item.get("title") else "",
        "authors": authors,
        "abstract": abstract,
        "journal": journal,
        "publisher": item.get("publisher", ""),
        "type": item.get("type", ""),
        "published": date_str,
        "url": item.get("URL", ""),
        "citation_count": item.get("is-referenced-by-count", 0),
        "references_count": item.get("references-count", 0),
        "issn": item.get("ISSN", []),
        "subject": item.get("subject", []),
        "license": [
            lic.get("URL", "") for lic in item.get("license", [])
        ],
    }


@mcp.tool()
def resolve_doi(doi: str) -> str:
    """
    Resolve a DOI to get full metadata from Crossref (articles) or DataCite (datasets).

    Retrieves title, authors, abstract, journal, publisher, citation count,
    license, and more.

    Args:
        doi: A DOI string, e.g. "10.1145/3649835" or "10.1038/s41586-020-2649-2".
             Can include "https://doi.org/" prefix — it will be stripped.

    Returns:
        JSON with full metadata from Crossref or DataCite.
    """
    doi = _clean_doi(doi)

    # Try Crossref first (covers most scholarly articles)
    try:
        resp = requests.get(
            f"{CROSSREF_API_BASE}/{doi}",
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json()
            item = data.get("message", {})
            result = _parse_crossref(item)
            result["source"] = "crossref"
            return json.dumps(result, indent=2)
    except Exception as e:
        logger.warning(f"Crossref lookup failed for {doi}: {e}")

    # Fallback to DataCite (datasets, software, etc.)
    try:
        resp = requests.get(
            f"{DATACITE_API_BASE}/{doi}",
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json().get("data", {})
            attrs = data.get("attributes", {})
            creators = [
                c.get("name", "") or f"{c.get('givenName', '')} {c.get('familyName', '')}".strip()
                for c in attrs.get("creators", [])
            ]
            return json.dumps({
                "doi": doi,
                "title": attrs.get("titles", [{}])[0].get("title", ""),
                "authors": creators,
                "abstract": (attrs.get("descriptions", [{}])[0].get("description", "")
                             if attrs.get("descriptions") else ""),
                "publisher": attrs.get("publisher", ""),
                "type": attrs.get("types", {}).get("resourceTypeGeneral", ""),
                "published": str(attrs.get("publicationYear", "")),
                "url": attrs.get("url", ""),
                "source": "datacite",
            }, indent=2)
    except Exception as e:
        logger.warning(f"DataCite lookup failed for {doi}: {e}")

    return json.dumps({"error": f"Could not resolve DOI: {doi}", "doi": doi})


@mcp.tool()
def search_crossref(
    query: str,
    max_results: int = 10,
    filter_type: str = None,
    sort: str = "relevance",
) -> str:
    """
    Search Crossref for scholarly works by query across all publishers
    (ACM, IEEE, Springer, Elsevier, Wiley, etc.).

    Crossref indexes 150M+ works. Use this to find papers by title/author/topic
    when you have a DOI or want to search beyond arXiv.

    Args:
        query: Search terms matched against titles, authors, abstracts, and full text.
        max_results: 1-100 results to return (default 10).
        filter_type: Optional type filter. Examples: "journal-article", "proceedings-article",
                     "book-chapter", "dissertation". Leave empty for all types.
        sort: Sort order. Options: "relevance" (default), "published", "is-referenced-by-count".

    Returns:
        JSON with total results and entries including title, authors, journal,
        DOI, citation count, and publication date.
    """
    max_results = _clamp(max_results, 1, 100)

    params = {
        "query": query,
        "rows": max_results,
        "sort": sort,
        "order": "desc" if sort != "relevance" else None,
    }
    if filter_type:
        params["filter"] = f"type:{filter_type}"

    # Remove None values
    params = {k: v for k, v in params.items() if v is not None}

    logger.info(f"Crossref search: {params}")
    resp = requests.get(
        CROSSREF_API_BASE,
        params=params,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json().get("message", {})

    entries = [_parse_crossref(item) for item in data.get("items", [])]

    return json.dumps({
        "total_results": data.get("total-results", 0),
        "results_count": len(entries),
        "query": query,
        "entries": entries,
    }, indent=2)


@mcp.tool()
def get_doi_citation(
    doi: str,
    style: str = "apa",
    format: str = "text",
) -> str:
    """
    Get a formatted citation for a DOI using content negotiation.

    Args:
        doi: The DOI string, e.g. "10.1145/3649835".
        style: Citation style. Options: "apa", "chicago-author-date", "ieee",
               "harvard-cite-them-right", "modern-language-association".
               Default: "apa".
        format: Output format. Options:
                "text" — plain text citation (default).
                "bibtex" — BibTeX entry.
                "citeproc" — structured JSON (CSL-JSON).

    Returns:
        The formatted citation string or JSON.
    """
    doi = _clean_doi(doi)

    mime_map = {
        "text": f"text/x-bibliography; style={style}",
        "bibtex": "application/x-bibtex",
        "citeproc": "application/citeproc+json",
    }
    accept = mime_map.get(format, f"text/x-bibliography; style={style}")

    resp = requests.get(
        f"https://doi.org/{doi}",
        headers={"Accept": accept},
        timeout=30,
        allow_redirects=True,
    )
    resp.raise_for_status()

    # doi.org content negotiation often omits the charset, so requests falls
    # back to ISO-8859-1 and mangles en-dashes / accented names. CSL output
    # is always UTF-8.
    resp.encoding = "utf-8"

    if format == "citeproc":
        return json.dumps(json.loads(resp.text), indent=2, ensure_ascii=False)
    return resp.text.strip()


@mcp.tool()
def download_paper_by_doi(
    doi: str,
    auto_index: bool = True,
    download_dir: str = None,
) -> str:
    """
    Find and download the open-access PDF for a paper given its DOI,
    then index it for full-text search.

    Uses multiple sources to find free/legal PDFs:
      1. Unpaywall (if UNPAYWALL_EMAIL env var is set to your real email)
      2. Semantic Scholar open-access PDF links
      3. Crossref license check (some CC-licensed works have direct links)

    Args:
        doi: The DOI of the paper, e.g. "10.1145/3649835".
        auto_index: If True (default), extract and index the text after download.
        download_dir: Custom download directory. Default: ~/arxiv-papers.

    Returns:
        JSON with file path, metadata, and indexing status.
        If no open-access PDF exists, returns an error with the DOI metadata.
    """
    doi = _clean_doi(doi)

    # Step 1: Get metadata from Crossref
    metadata = {
        "doi": doi,
        "title": "",
        "authors": [],
        "abstract": "",
        "journal": "",
        "publisher": "",
        "type": "",
        "published": "",
        "url": "",
        "citation_count": 0,
        "references_count": 0,
        "issn": [],
        "subject": [],
        "license": [],
    }
    try:
        cr_resp = requests.get(
            f"{CROSSREF_API_BASE}/{doi}",
            headers={"Accept": "application/json"},
            timeout=30,
        )
        if cr_resp.status_code == 200:
            metadata.update(_parse_crossref(cr_resp.json().get("message", {})))
    except Exception as e:
        logger.debug("Crossref metadata fetch skipped: %s", e)

    # Step 2: Find open-access PDF via multiple sources
    pdf_url = None
    oa_status = "unknown"
    pdf_source = ""

    # Source A: Unpaywall (requires real email in UNPAYWALL_EMAIL env var)
    if UNPAYWALL_EMAIL and "example.com" not in UNPAYWALL_EMAIL:
        try:
            up_resp = requests.get(
                f"{UNPAYWALL_API_BASE}/{doi}",
                params={"email": UNPAYWALL_EMAIL},
                timeout=30,
            )
            if up_resp.status_code == 200:
                up_data = up_resp.json()
                oa_status = up_data.get("oa_status", "closed")
                best_loc = up_data.get("best_oa_location")
                if best_loc:
                    pdf_url = best_loc.get("url_for_pdf") or best_loc.get("url")
                    pdf_source = "unpaywall"
                if not pdf_url:
                    for loc in up_data.get("oa_locations", []):
                        url = loc.get("url_for_pdf") or loc.get("url")
                        if url:
                            pdf_url = url
                            pdf_source = "unpaywall"
                            break
        except Exception as e:
            logger.warning(f"Unpaywall lookup failed for {doi}: {e}")

    # Source B: Semantic Scholar openAccessPdf
    if not pdf_url:
        try:
            _ss_rate_limit()
            ss_resp = requests.get(
                f"{SEMANTIC_SCHOLAR_API_BASE}/paper/DOI:{doi}",
                params={"fields": "openAccessPdf,externalIds,title,authors"},
                timeout=30,
            )
            if ss_resp.status_code == 200:
                ss_data = ss_resp.json()
                oa_pdf = ss_data.get("openAccessPdf") or {}
                if oa_pdf.get("url"):
                    pdf_url = oa_pdf["url"]
                    pdf_source = "semantic_scholar"
                # Also check if there's an arXiv version we can grab
                ext_ids = ss_data.get("externalIds") or {}
                arxiv_id = ext_ids.get("ArXiv", "")
                if not pdf_url and arxiv_id:
                    pdf_url = f"https://arxiv.org/pdf/{arxiv_id}"
                    pdf_source = "arxiv_via_semantic_scholar"
        except Exception as e:
            logger.warning(f"Semantic Scholar lookup failed for {doi}: {e}")

    if not pdf_url:
        return json.dumps({
            "error": "No open-access PDF found for this DOI.",
            "doi": doi,
            "oa_status": oa_status,
            "metadata": metadata,
            "suggestion": "This paper may require institutional access. "
                          "Set UNPAYWALL_EMAIL env var to your real email for better OA coverage, "
                          "or check if an arXiv preprint exists via search_semantic_scholar.",
        }, indent=2)

    # Step 3: Download the PDF
    target_dir = _get_download_dir(download_dir)
    clean_doi = doi.replace("/", "_").replace(":", "_")
    filepath = target_dir / f"doi_{clean_doi}.pdf"

    try:
        logger.info(f"Downloading PDF for DOI {doi} from {pdf_url}")
        pdf_resp = requests.get(pdf_url, timeout=120, stream=True, headers={
            "User-Agent": "research-mcp/1.0 (mailto:{})".format(UNPAYWALL_EMAIL),
        })
        pdf_resp.raise_for_status()

        _save_pdf(pdf_resp, filepath)
    except Exception as e:
        return json.dumps({
            "error": f"PDF download failed: {e}",
            "doi": doi,
            "pdf_url": pdf_url,
            "metadata": metadata,
        }, indent=2)

    file_size = filepath.stat().st_size
    result = {
        "status": "downloaded",
        "file_path": str(filepath),
        "file_size_bytes": file_size,
        "file_size_mb": round(file_size / (1024 * 1024), 2),
        "doi": doi,
        "title": metadata.get("title", ""),
        "authors": metadata.get("authors", []),
        "oa_status": oa_status,
        "pdf_url": pdf_url,
        "pdf_source": pdf_source,
        "indexed": False,
    }

    if auto_index:
        paper_meta = {
            "arxiv_id": f"doi:{doi}",
            "title": result["title"],
            "authors": result["authors"],
            "summary": metadata.get("abstract", ""),
            "categories": metadata.get("subject", []),
            "published": metadata.get("published", ""),
        }
        _index_downloaded_pdf(filepath, paper_meta, result, f"DOI {doi}")

    return json.dumps(result, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# OPENALEX TOOLS
# ═══════════════════════════════════════════════════════════════════════════
# OpenAlex (https://openalex.org) — Free, CC0 catalog of 250M+ scholarly works.
# Polite pool: include email in User-Agent or `mailto` param for higher rate limits.

OPENALEX_API_BASE = "https://api.openalex.org"
OPENALEX_EMAIL = os.environ.get("OPENALEX_EMAIL", "")


def _openalex_params(extra: dict = None) -> dict:
    params = dict(extra or {})
    if OPENALEX_EMAIL:
        params["mailto"] = OPENALEX_EMAIL
    return params


def _parse_openalex_work(work: dict) -> dict:
    """Parse an OpenAlex work into a clean dict."""
    authors = []
    institutions = []
    # OpenAlex returns explicit nulls for many nested fields (e.g.
    # "source": null), so always use `(x.get(k) or {})` instead of
    # `x.get(k, {})` — the default only applies when the key is missing.
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        a = authorship.get("author") or {}
        if a.get("display_name"):
            authors.append(a["display_name"])
        for inst in authorship.get("institutions") or []:
            name = (inst or {}).get("display_name")
            if name and name not in institutions:
                institutions.append(name)

    # Concepts (deprecated but still useful) and topics
    concepts = [
        c["display_name"] for c in (work.get("concepts") or [])[:5]
        if c and c.get("display_name")
    ]
    topics = [
        t["display_name"] for t in (work.get("topics") or [])[:5]
        if t and t.get("display_name")
    ]

    # Best OA location for PDF
    oa_location = work.get("best_oa_location") or {}
    pdf_url = oa_location.get("pdf_url") or ""

    # Build a clean ID (strip URL prefix)
    work_id = (work.get("id") or "").replace("https://openalex.org/", "")

    primary_location = work.get("primary_location") or {}
    source = primary_location.get("source") or {}
    open_access = work.get("open_access") or {}

    return {
        "openalex_id": work_id,
        "doi": (work.get("doi") or "").replace("https://doi.org/", ""),
        "title": (
            work.get("title")
            or work.get("display_name")
            or (f"[Unknown Work {work_id}]" if work_id else "")
        ),
        "authors": authors,
        "institutions": institutions,
        "year": work.get("publication_year"),
        "publication_date": work.get("publication_date") or "",
        "abstract": _openalex_abstract(work.get("abstract_inverted_index")),
        "type": work.get("type") or "",
        "venue": source.get("display_name") or "",
        "citation_count": work.get("cited_by_count") or 0,
        "concepts": concepts,
        "topics": topics,
        "is_oa": bool(open_access.get("is_oa")),
        "oa_status": open_access.get("oa_status") or "",
        "pdf_url": pdf_url,
        "url": primary_location.get("landing_page_url") or "",
    }


def _openalex_abstract(inverted_index: dict) -> str:
    """Reconstruct abstract from OpenAlex's inverted index format."""
    if not inverted_index:
        return ""
    word_positions = []
    for word, positions in inverted_index.items():
        for pos in positions or []:
            word_positions.append((pos, word))
    word_positions.sort()
    return " ".join(w for _, w in word_positions)


@mcp.tool()
def search_openalex(
    query: str,
    max_results: int = 10,
    year_from: int = None,
    year_to: int = None,
    concept: str = None,
    institution: str = None,
    open_access_only: bool = False,
    sort: str = "relevance_score:desc",
) -> str:
    """
    Search OpenAlex — a free, CC0 catalog of 250M+ scholarly works covering
    all disciplines. Better than Semantic Scholar for institution affiliations,
    funder data, concept/topic taxonomies, and citation networks.

    Args:
        query: Search terms (matched against title, abstract, full text).
        max_results: 1-200 results to return (default 10).
        year_from: Optional earliest publication year (e.g. 2020).
        year_to: Optional latest publication year (e.g. 2025).
        concept: Optional concept name filter (e.g. "Computer security",
                 "Access control", "Machine learning").
        institution: Optional institution name (e.g. "Stanford University").
        open_access_only: If True, only return open-access works.
        sort: Sort order. Options:
              "relevance_score:desc" (default), "cited_by_count:desc",
              "publication_date:desc", "publication_date:asc".

    Returns:
        JSON with total results and entries including title, authors,
        institutions, year, abstract, citation count, concepts/topics,
        and PDF URL when available.
    """
    max_results = _clamp(max_results, 1, 200)

    # Build filter string
    filters = []
    if year_from:
        filters.append(f"from_publication_date:{year_from}-01-01")
    if year_to:
        filters.append(f"to_publication_date:{year_to}-12-31")
    if open_access_only:
        filters.append("is_oa:true")
    if concept:
        filters.append(f"concepts.display_name.search:{concept}")
    if institution:
        filters.append(f"institutions.display_name.search:{institution}")

    params = _openalex_params({
        "search": query,
        "per-page": max_results,
        "sort": sort,
    })
    if filters:
        params["filter"] = ",".join(filters)

    logger.info(f"OpenAlex search: {params}")
    resp = requests.get(
        f"{OPENALEX_API_BASE}/works",
        params=params,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()

    entries = [_parse_openalex_work(w) for w in data.get("results", [])]

    return json.dumps({
        "total_results": data.get("meta", {}).get("count", 0),
        "results_count": len(entries),
        "query": query,
        "entries": entries,
    }, indent=2)


@mcp.tool()
def get_openalex_work(work_id: str) -> str:
    """
    Get full metadata for an OpenAlex work, including references and
    related works.

    Args:
        work_id: OpenAlex work ID (e.g. "W2741809807"), DOI (prefix with
                 "doi:"), or full OpenAlex URL.

    Returns:
        JSON with full metadata, abstract, references, and related works.
    """
    work_id = work_id.strip()
    work_id = work_id.replace("https://openalex.org/", "")
    if work_id.lower().startswith("doi:"):
        work_id = "doi:" + work_id[4:].replace("https://doi.org/", "")

    resp = requests.get(
        f"{OPENALEX_API_BASE}/works/{work_id}",
        params=_openalex_params(),
        headers={"Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    work = resp.json()

    result = _parse_openalex_work(work)

    # Add references and related works (just IDs and titles)
    refs = []
    for ref_id in [r for r in (work.get("referenced_works") or []) if r][:30]:
        refs.append(ref_id.replace("https://openalex.org/", ""))
    result["referenced_works"] = refs

    related = []
    for rel_id in [r for r in (work.get("related_works") or []) if r][:20]:
        related.append(rel_id.replace("https://openalex.org/", ""))
    result["related_works"] = related

    return json.dumps(result, indent=2)


@mcp.tool()
def search_openalex_authors(query: str, max_results: int = 10) -> str:
    """
    Search OpenAlex for authors by name. Useful for disambiguating authors
    and finding all of their works.

    Args:
        query: Author name (e.g. "Scott Stoller").
        max_results: 1-50 results (default 10).

    Returns:
        JSON with author entries including ID, name, affiliations,
        works count, and citation count.
    """
    max_results = _clamp(max_results, 1, 50)

    params = _openalex_params({
        "search": query,
        "per-page": max_results,
    })

    resp = requests.get(
        f"{OPENALEX_API_BASE}/authors",
        params=params,
        headers={"Accept": "application/json"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()

    entries = []
    for a in data.get("results") or []:
        last_inst = (a.get("last_known_institution") or {}).get("display_name") or ""
        entries.append({
            "author_id": (a.get("id") or "").replace("https://openalex.org/", ""),
            "name": a.get("display_name") or "",
            "orcid": a.get("orcid") or "",
            "last_known_institution": last_inst,
            "works_count": a.get("works_count", 0),
            "cited_by_count": a.get("cited_by_count", 0),
            "h_index": (a.get("summary_stats") or {}).get("h_index", 0),
        })

    return json.dumps({
        "total_results": data.get("meta", {}).get("count", 0),
        "results_count": len(entries),
        "entries": entries,
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# OSF AND PSYARXIV TOOLS (via SHARE, the OSF search index)
# ═══════════════════════════════════════════════════════════════════════════
#
# OSF (https://osf.io) hosts preprint servers such as PsyArXiv, study
# registrations (preregistered research, often still in progress), and
# project pages. OSF's own v2 API only filters exact fields such as title, so
# search runs through SHARE (https://share.osf.io), the index behind the OSF
# search page. No API key is required.

SHARE_SEARCH_URL = "https://share.osf.io/api/v3/index-card-search"
PSYARXIV_PUBLISHER = "https://osf.io/preprints/psyarxiv"
OSF_SORTS = {"relevance": None, "newest": "-dateCreated"}
OSF_RESOURCE_TYPES = {
    "preprint": "Preprint",
    "registration": "Registration",
    "project": "Project",
    "any": "Preprint,Registration,Project",
}


def _share_values(meta: dict, key: str) -> list:
    """Return the @value strings of a SHARE metadata property."""
    return [
        v["@value"]
        for v in (meta.get(key) or [])
        if isinstance(v, dict) and "@value" in v
    ]


def _parse_share_card(meta: dict) -> dict:
    """Flatten a SHARE index-card resourceMetadata record."""
    osf_url = meta.get("@id") or ""
    guid = osf_url.rstrip("/").rsplit("/", 1)[-1] if osf_url else ""
    candidates = _share_values(meta, "identifier") + [
        s.get("@id", "") for s in (meta.get("sameAs") or []) if isinstance(s, dict)
    ]
    doi = next((c.split("doi.org/", 1)[1] for c in candidates if "doi.org/" in c), "")
    authors = []
    for creator in meta.get("creator") or []:
        names = _share_values(creator, "name")
        if names:
            authors.append(names[0])
    licenses = [n for r in (meta.get("rights") or []) for n in _share_values(r, "name")]
    types = [t.get("@id", "") for t in (meta.get("resourceType") or []) if isinstance(t, dict)]
    publishers = [n for p in (meta.get("publisher") or []) for n in _share_values(p, "name")]
    is_preprint = "Preprint" in types
    return {
        "id": guid,
        "resource_type": types[0] if types else "",
        "title": next(iter(_share_values(meta, "title")), ""),
        "authors": authors,
        "date_created": next(iter(_share_values(meta, "dateCreated")), ""),
        "abstract": next(iter(_share_values(meta, "description")), ""),
        "keywords": _share_values(meta, "keyword"),
        "publisher": publishers[0] if publishers else "",
        "doi": doi,
        "url": osf_url,
        "download_url": f"https://osf.io/{guid}/download" if guid and is_preprint else "",
        "license": licenses[0] if licenses else "",
    }


OSF_MIN_YEAR = 1900


def _share_year_filter(year_from: int = None, year_to: int = None) -> tuple:
    """Validate a year range and build SHARE dateCreated filter params.

    SHARE's [after]/[before] operators take a year and are exclusive of that
    whole year, so an inclusive year_from..year_to range maps to
    [after]=year_from-1 and [before]=year_to+1.

    Returns (params, error); error is None when the range is valid.
    """
    max_year = datetime.now(timezone.utc).year + 1
    for name, year in (("year_from", year_from), ("year_to", year_to)):
        if year is None:
            continue
        if isinstance(year, bool) or not isinstance(year, int):
            return {}, f"{name} must be an integer year"
        if not OSF_MIN_YEAR <= year <= max_year:
            return {}, f"{name} must be between {OSF_MIN_YEAR} and {max_year}"
    if year_from is not None and year_to is not None and year_from > year_to:
        return {}, "year_from must be less than or equal to year_to"

    params = {}
    if year_from is not None:
        params["cardSearchFilter[dateCreated][after]"] = str(year_from - 1)
    if year_to is not None:
        params["cardSearchFilter[dateCreated][before]"] = str(year_to + 1)
    return params, None


def _share_search(query: str, max_results: int, sort: str, resource_type: str,
                  publisher: str = None, date_filter: dict = None) -> dict:
    """Run a SHARE index-card search and return parsed entries in ranked order."""
    params = {"cardSearchText": query, "page[size]": _clamp(max_results, 1, 100)}
    params["cardSearchFilter[resourceType]"] = OSF_RESOURCE_TYPES[resource_type]
    if publisher:
        params["cardSearchFilter[publisher]"] = publisher
    if date_filter:
        params.update(date_filter)
    if OSF_SORTS[sort]:
        params["sort"] = OSF_SORTS[sort]

    resp = requests.get(
        SHARE_SEARCH_URL,
        params=params,
        headers={"Accept": "application/vnd.api+json"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()

    included = data.get("included", [])
    cards = {
        i["id"]: i.get("attributes", {}).get("resourceMetadata", {})
        for i in included
        if i.get("type") == "index-card"
    }
    results = {i["id"]: i for i in included if i.get("type") == "search-result"}
    page = data.get("data", {}).get("relationships", {}).get("searchResultPage", {})

    entries = []
    for ref in page.get("data", []):
        card_ref = results.get(ref.get("id"), {}).get("relationships", {}).get("indexCard", {})
        meta = cards.get(card_ref.get("data", {}).get("id"))
        if meta:
            entries.append(_parse_share_card(meta))
    total = data.get("data", {}).get("attributes", {}).get("totalResultCount", 0)
    return {"total_results": total, "results_count": len(entries), "entries": entries}


@mcp.tool()
def search_osf(
    query: str,
    resource_type: str = "preprint",
    provider: str = None,
    max_results: int = 10,
    sort: str = "relevance",
    year_from: int = None,
    year_to: int = None,
) -> str:
    """
    Search OSF: preprints from every OSF preprint server, study registrations
    (preregistered research, often still in progress), and project pages.
    Matches titles, descriptions, and keywords through the SHARE index.

    Args:
        query: Search terms (e.g. "romance scam victims").
        resource_type: "preprint" (default), "registration", "project", or
                       "any" (all three; excludes bare files and user pages).
        provider: Optional preprint server slug to restrict results
                  (e.g. "psyarxiv", "socarxiv").
        max_results: 1-100 results to return (default 10).
        sort: "relevance" (default) or "newest".
        year_from: Optional earliest year the record was created on OSF
                   (inclusive, e.g. 2020).
        year_to: Optional latest year the record was created on OSF
                 (inclusive, e.g. 2025).

    Returns:
        JSON with total results and entries including resource type, title,
        authors, date, abstract, keywords, publisher, DOI, OSF URL, PDF
        download URL for preprints, and license.
    """
    if resource_type not in OSF_RESOURCE_TYPES:
        return json.dumps({
            "error": f"resource_type must be one of: {', '.join(OSF_RESOURCE_TYPES)}",
        }, indent=2)
    if sort not in OSF_SORTS:
        return json.dumps({"error": f"sort must be one of: {', '.join(OSF_SORTS)}"}, indent=2)
    date_filter, error = _share_year_filter(year_from, year_to)
    if error:
        return json.dumps({"error": error}, indent=2)

    publisher = f"https://osf.io/preprints/{provider.strip().lower()}" if provider else None
    logger.info(f"OSF search ({resource_type}, {provider or 'all'}): {query}")
    result = _share_search(query, max_results, sort, resource_type, publisher, date_filter)
    return json.dumps({"query": query, "source": "OSF (via SHARE)", **result}, indent=2)


@mcp.tool()
def search_psyarxiv(
    query: str,
    max_results: int = 10,
    sort: str = "relevance",
    year_from: int = None,
    year_to: int = None,
) -> str:
    """
    Search PsyArXiv, the main preprint server for psychology and behavioral
    science. Matches titles, abstracts, and keywords through the SHARE index.
    For other OSF preprint servers or study registrations, use search_osf.

    Args:
        query: Search terms (e.g. "gaslighting intimate relationships").
        max_results: 1-100 results to return (default 10).
        sort: "relevance" (default) or "newest".
        year_from: Optional earliest year the preprint was posted (inclusive,
                   e.g. 2024).
        year_to: Optional latest year the preprint was posted (inclusive).

    Returns:
        JSON with total results and entries including title, authors, date,
        abstract, keywords, DOI, OSF URL, PDF download URL, and license.
    """
    if sort not in OSF_SORTS:
        return json.dumps({"error": f"sort must be one of: {', '.join(OSF_SORTS)}"}, indent=2)
    date_filter, error = _share_year_filter(year_from, year_to)
    if error:
        return json.dumps({"error": error}, indent=2)

    logger.info(f"PsyArXiv search: {query}")
    result = _share_search(
        query, max_results, sort, "preprint", PSYARXIV_PUBLISHER, date_filter
    )
    return json.dumps({"query": query, "source": "PsyArXiv (via SHARE)", **result}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# CORE TOOLS
# ═══════════════════════════════════════════════════════════════════════════
# CORE (https://core.ac.uk) — Largest aggregator of OA papers (200M+ works
# across 11,000+ repositories). Best source for technical reports, working
# papers, and grey literature. Requires a free API key from
# https://core.ac.uk/services/api

CORE_API_BASE = "https://api.core.ac.uk/v3"
CORE_API_KEY = os.environ.get("CORE_API_KEY", "").strip()
_core_rate_limit = _make_rate_limiter(6.5)  # CORE (~10 req/min free tier)


def _core_headers() -> dict:
    h = {"Accept": "application/json"}
    if CORE_API_KEY:
        h["Authorization"] = f"Bearer {CORE_API_KEY}"
    return h


def _parse_core_work(work: dict) -> dict:
    """Parse a CORE work into a clean dict."""
    authors = []
    for a in work.get("authors", []) or []:
        name = a.get("name", "") if isinstance(a, dict) else str(a)
        if name:
            authors.append(name)

    # Find best PDF link
    download_url = work.get("downloadUrl", "")
    fulltext_urls = []
    for link in work.get("links", []) or []:
        if isinstance(link, dict) and link.get("type") == "download":
            fulltext_urls.append(link.get("url", ""))

    # Repository info
    repo = (work.get("dataProviders") or [{}])[0] if work.get("dataProviders") else {}
    repo_name = repo.get("name", "") if isinstance(repo, dict) else ""

    return {
        "core_id": str(work.get("id", "")),
        "doi": work.get("doi", ""),
        "title": work.get("title", ""),
        "authors": authors,
        "abstract": work.get("abstract", ""),
        "year": work.get("yearPublished"),
        "publication_date": work.get("publishedDate", ""),
        "type": work.get("documentType", ""),
        "publisher": work.get("publisher", ""),
        "repository": repo_name,
        "language": (work.get("language") or {}).get("name", "") if work.get("language") else "",
        "download_url": download_url,
        "fulltext_urls": fulltext_urls,
        "url": work.get("sourceFulltextUrls", [""])[0] if work.get("sourceFulltextUrls") else "",
    }


@mcp.tool()
def search_core(
    query: str,
    max_results: int = 10,
    year_from: int = None,
    year_to: int = None,
    document_type: str = None,
) -> str:
    """
    Search CORE — the world's largest aggregator of open access research,
    with 200M+ works from 11,000+ repositories. Best source for technical
    reports, working papers, theses, and grey literature that aren't on
    arXiv or in traditional journals.

    Requires CORE_API_KEY environment variable. Get a free key at
    https://core.ac.uk/services/api

    Args:
        query: Search terms. CORE supports field-specific syntax:
               'title:"policy mining"', 'authors:"Stoller"', etc.
        max_results: 1-100 results (default 10).
        year_from: Optional earliest publication year.
        year_to: Optional latest publication year.
        document_type: Optional filter. Examples: "research", "thesis",
                       "report", "preprint", "conference", "book".

    Returns:
        JSON with works including title, authors, abstract, repository,
        and direct PDF download URL.
    """
    if not CORE_API_KEY:
        return json.dumps({
            "error": "CORE_API_KEY not set. Get a free key at "
                     "https://core.ac.uk/services/api and set the env var.",
        })

    max_results = _clamp(max_results, 1, 100)

    # Build query with filters
    q_parts = [query]
    if year_from:
        q_parts.append(f"yearPublished>={year_from}")
    if year_to:
        q_parts.append(f"yearPublished<={year_to}")
    if document_type:
        q_parts.append(f'documentType:"{document_type}"')
    full_query = " AND ".join(q_parts)

    params = {
        "q": full_query,
        "limit": max_results,
    }

    _core_rate_limit()
    logger.info(f"CORE search: {full_query}")
    resp = requests.get(
        f"{CORE_API_BASE}/search/works",
        params=params,
        headers=_core_headers(),
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()

    entries = [_parse_core_work(w) for w in data.get("results", [])]

    return json.dumps({
        "total_results": data.get("totalHits", 0),
        "results_count": len(entries),
        "query": full_query,
        "entries": entries,
    }, indent=2)


@mcp.tool()
def get_core_work(core_id: str) -> str:
    """
    Get full metadata for a CORE work by its ID.

    Args:
        core_id: The CORE work ID (numeric, from search results).
    """
    if not CORE_API_KEY:
        return json.dumps({"error": "CORE_API_KEY not set."})

    _core_rate_limit()
    resp = requests.get(
        f"{CORE_API_BASE}/works/{core_id}",
        headers=_core_headers(),
        timeout=30,
    )
    resp.raise_for_status()
    return json.dumps(_parse_core_work(resp.json()), indent=2)


@mcp.tool()
def download_core_paper(
    core_id: str,
    auto_index: bool = True,
    download_dir: str = None,
) -> str:
    """
    Download a paper's PDF from CORE and index it for full-text search.

    CORE provides direct PDF access for many works that have Cloudflare
    or paywall issues elsewhere — useful as a fallback.

    Args:
        core_id: The CORE work ID.
        auto_index: If True (default), index after download.
        download_dir: Custom download directory.
    """
    if not CORE_API_KEY:
        return json.dumps({"error": "CORE_API_KEY not set."})

    # Get metadata
    _core_rate_limit()
    meta_resp = requests.get(
        f"{CORE_API_BASE}/works/{core_id}",
        headers=_core_headers(),
        timeout=30,
    )
    meta_resp.raise_for_status()
    work = meta_resp.json()
    metadata = _parse_core_work(work)

    pdf_url = metadata.get("download_url") or (
        metadata["fulltext_urls"][0] if metadata.get("fulltext_urls") else ""
    )

    if not pdf_url:
        return json.dumps({
            "error": "No PDF download URL available for this CORE work.",
            "core_id": core_id,
            "metadata": metadata,
        }, indent=2)

    # Download
    target_dir = _get_download_dir(download_dir)
    filepath = target_dir / f"core_{core_id}.pdf"

    try:
        logger.info(f"Downloading CORE paper {core_id} from {pdf_url}")
        # The download URL comes from the CORE record; the key is only for CORE.
        headers = _core_headers()
        if not _is_https_on(pdf_url, ("core.ac.uk",)):
            headers.pop("Authorization", None)
        pdf_resp = requests.get(
            pdf_url,
            timeout=120,
            stream=True,
            headers=headers,
        )
        pdf_resp.raise_for_status()
        _save_pdf(pdf_resp, filepath)
    except Exception as e:
        return json.dumps({
            "error": f"PDF download failed: {e}",
            "core_id": core_id,
            "pdf_url": pdf_url,
        }, indent=2)

    file_size = filepath.stat().st_size
    result = {
        "status": "downloaded",
        "file_path": str(filepath),
        "file_size_bytes": file_size,
        "file_size_mb": round(file_size / (1024 * 1024), 2),
        "core_id": core_id,
        "title": metadata.get("title", ""),
        "authors": metadata.get("authors", []),
        "indexed": False,
    }

    if auto_index:
        paper_meta = {
            "arxiv_id": f"core:{core_id}",
            "title": metadata.get("title", ""),
            "authors": metadata.get("authors", []),
            "summary": metadata.get("abstract", ""),
            "categories": [],
            "published": metadata.get("publication_date", ""),
        }
        _index_downloaded_pdf(filepath, paper_meta, result, f"CORE {core_id}")

    return json.dumps(result, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# CLOUD VENDOR DOCUMENTATION (AWS, Google Cloud, Microsoft Learn)
# ═══════════════════════════════════════════════════════════════════════════
#
# Live search over AWS, GCP, and Microsoft Learn documentation sites.
# These tools return JSON snippets + canonical URLs; they do not download or
# index pages into the FTS5 store (docs change too frequently for local
# indexing to pay off).
#
#   AWS            — public unauthenticated search proxy used by the AWS docs
#                    site (same endpoint awslabs/mcp calls).
#   Google Cloud   — Developer Knowledge API (developerknowledge.googleapis.com).
#                    Requires GOOGLE_DEVKNOWLEDGE_API_KEY (enable the API in a
#                    Google Cloud project and create an API key, ideally
#                    restricted to this single API).
#   Microsoft Learn — public site-search endpoint learn.microsoft.com/api/search
#                     used by the learn.microsoft.com search bar itself.

AWS_DOCS_SEARCH_URL = "https://proxy.search.docs.aws.com/search"
AWS_DOCS_USER_AGENT = "my-research-mcp-server/2.0 (+docs-search)"

GOOGLE_DEVKNOWLEDGE_API_KEY = os.environ.get("GOOGLE_DEVKNOWLEDGE_API_KEY", "").strip()
GOOGLE_DEVKNOWLEDGE_BASE = "https://developerknowledge.googleapis.com/v1alpha"

MS_LEARN_SEARCH_URL = "https://learn.microsoft.com/api/search"


@mcp.tool()
def search_aws_docs(query: str, max_results: int = 10) -> str:
    """
    Search the official AWS documentation (docs.aws.amazon.com).

    Uses the public search proxy that powers the AWS docs site. No auth.
    Returns titles, URLs, and snippets — fetch the page separately to read.

    Args:
        query: Search terms.
        max_results: 1-50 results to return (default 10).
    """
    max_results = _clamp(max_results, 1, 50)
    session_id = str(uuid.uuid4())
    body = {
        "textQuery": {"input": query},
        "contextAttributes": [{"key": "domain", "value": "docs.aws.amazon.com"}],
        "acceptSuggestionBody": "RawText",
        "locales": ["en_us"],
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": AWS_DOCS_USER_AGENT,
        "X-MCP-Session-Id": session_id,
    }
    try:
        resp = requests.post(
            f"{AWS_DOCS_SEARCH_URL}?session={session_id}",
            json=body,
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        return json.dumps({"error": f"AWS docs search failed: {e}"}, indent=2)

    suggestions = data.get("suggestions") or data.get("results") or []
    items = []
    for s in suggestions[:max_results]:
        body_ = s.get("textExcerptSuggestion") or s.get("suggestion") or {}
        items.append({
            "title": body_.get("title") or s.get("title", ""),
            "url": body_.get("link") or body_.get("url") or s.get("url", ""),
            "snippet": body_.get("summary") or body_.get("excerpt") or s.get("snippet", ""),
            "context": body_.get("context", ""),
        })
    return json.dumps({
        "source": "aws_docs",
        "query": query,
        "count": len(items),
        "results": items,
    }, indent=2)


@mcp.tool()
def search_gcp_docs(query: str, max_results: int = 10) -> str:
    """
    Search Google Cloud documentation via the Developer Knowledge API.

    Requires GOOGLE_DEVKNOWLEDGE_API_KEY env var. Filters results to
    docs.cloud.google.com by default.

    Args:
        query: Raw natural-language query.
        max_results: 1-20 results (default 10; API max is 20).
    """
    if not GOOGLE_DEVKNOWLEDGE_API_KEY:
        return json.dumps({
            "error": "GOOGLE_DEVKNOWLEDGE_API_KEY not set.",
            "hint": "Enable the Developer Knowledge API in a Google Cloud "
                    "project, create an API key restricted to that API, and "
                    "export GOOGLE_DEVKNOWLEDGE_API_KEY.",
        }, indent=2)

    max_results = _clamp(max_results, 1, 20)
    params = {
        "query": query,
        "pageSize": max_results,
        "filter": 'dataSource = "cloud.google.com"',
    }
    try:
        resp = requests.get(
            f"{GOOGLE_DEVKNOWLEDGE_BASE}/documents:searchDocumentChunks",
            params=params,
            headers={"X-goog-api-key": GOOGLE_DEVKNOWLEDGE_API_KEY},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.HTTPError:
        return json.dumps({
            "error": f"GCP docs search failed: HTTP {resp.status_code}",
            "body": _redact(resp.text)[:500],
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": _redact(f"GCP docs search failed: {e}")}, indent=2)

    items = []
    for r in data.get("results", []):
        doc = r.get("document") or {}
        items.append({
            "title": doc.get("title", ""),
            "url": doc.get("uri") or r.get("parent", ""),
            "snippet": r.get("content", "")[:500],
            "chunk_id": r.get("id", ""),
        })
    return json.dumps({
        "source": "gcp_docs",
        "query": query,
        "count": len(items),
        "results": items,
        "next_page_token": data.get("nextPageToken", ""),
    }, indent=2)


@mcp.tool()
def search_microsoft_docs(query: str, max_results: int = 10) -> str:
    """
    Search Microsoft Learn documentation (learn.microsoft.com).

    Uses the public site-search endpoint that powers the learn.microsoft.com
    search bar. No auth. Includes docs, training, and reference content.

    Args:
        query: Search terms.
        max_results: 1-50 results to return (default 10).
    """
    max_results = _clamp(max_results, 1, 50)
    params = {
        "search": query,
        "locale": "en-us",
        "$top": max_results,
        "expandScope": "true",
        "partnerId": "LearnSite",
    }
    try:
        resp = requests.get(MS_LEARN_SEARCH_URL, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        return json.dumps({"error": f"Microsoft Learn search failed: {e}"}, indent=2)

    items = []
    for r in data.get("results", [])[:max_results]:
        items.append({
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": (r.get("description") or r.get("summary") or "")[:500],
            "content_type": r.get("contentType") or r.get("type", ""),
            "last_updated": r.get("lastUpdatedDate", ""),
        })
    return json.dumps({
        "source": "microsoft_learn",
        "query": query,
        "count": len(items),
        "results": items,
    }, indent=2)


@mcp.tool()
def fetch_cloud_doc_page(url: str, max_chars: int = 20000) -> str:
    """
    Fetch a documentation page from AWS, GCP, or Microsoft Learn and return
    plain text (HTML tags stripped). Use after search_* tools to read a hit.

    Args:
        url: Full URL on docs.aws.amazon.com, cloud.google.com, or
             learn.microsoft.com.
        max_chars: Truncate body at this many chars (default 20000).
    """
    allowed = (
        "docs.aws.amazon.com",
        "cloud.google.com",
        "learn.microsoft.com",
    )
    if not _is_https_on(url, allowed):
        return json.dumps({
            "error": f"URL must be https and on one of: {', '.join(allowed)}",
            "url": url,
        }, indent=2)

    try:
        target = url
        # Follow redirects by hand so each one is checked before it is requested.
        for _ in range(6):
            resp = requests.get(
                target,
                headers={"User-Agent": AWS_DOCS_USER_AGENT},
                timeout=30,
                allow_redirects=False,
            )
            if resp.status_code not in (301, 302, 303, 307, 308):
                break
            location = resp.headers.get("Location")
            if not location:
                return json.dumps({
                    "error": f"HTTP {resp.status_code} with no Location header",
                    "url": url,
                }, indent=2)
            target = urljoin(target, location)
            if not _is_https_on(target, allowed):
                return json.dumps({
                    "error": f"Redirect target must be https and on one of: {', '.join(allowed)}",
                    "url": url,
                    "redirect_url": target,
                }, indent=2)
        else:
            return json.dumps({"error": "Too many redirects", "url": url}, indent=2)
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        return json.dumps({"error": f"Fetch failed: {e}", "url": url}, indent=2)

    text = re.sub(r"<script\b[^<]*(?:(?!</script>)<[^<]*)*</script>", " ", html, flags=re.I)
    text = re.sub(r"<style\b[^<]*(?:(?!</style>)<[^<]*)*</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]

    return json.dumps({
        "url": url,
        "char_count": len(text),
        "truncated": truncated,
        "text": text,
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# IAM DOCUMENTATION (Path A: Google PSE — Path C: local FTS crawler)
# ═══════════════════════════════════════════════════════════════════════════
#
# Path A — `search_iam_docs`: live search across ~23 OSS IAM doc sites via a
# Google Programmable Search Engine (PSE). Requires GOOGLE_PSE_CX (the search
# engine ID, not secret) and a Google API key with the Custom Search JSON API
# enabled (GOOGLE_DEVKNOWLEDGE_API_KEY is reused).
#
# Path C — `index_iam_project`, `search_iam_index`, `list_iam_indexed`:
# sitemap-driven crawler that stores extracted HTML text in the existing
# SQLite+FTS5 store (piggybacks on the papers/chunks tables with synthetic
# IDs prefixed 'iam:<project>:').

# Corpus for the PSE (Path A) — keep in sync with the PSE's site list.
IAM_DOCS_DOMAINS = [
    # Identity providers / auth servers
    "keycloak.org", "ory.sh", "supertokens.com", "authelia.com",
    "goauthentik.io", "zitadel.com", "logto.io", "casdoor.org",
    "authgear.com", "kanidm.github.io", "freeipa.org", "syncope.apache.org",
    # Authorization engines
    "openpolicyagent.org", "cerbos.dev", "authzed.com", "casbin.org",
    "permify.co", "topaz.sh", "warrant.dev",
    # Zero-trust / access proxies / secrets
    "pomerium.com", "developer.hashicorp.com", "infisical.com",
    # Standards & explainers
    "webauthn.guide", "jwt.io", "datatracker.ietf.org", "zanzibar.academy",
]

# Tier-1 crawl targets for Path C. Projects use one of two URL-discovery
# strategies depending on what the site exposes:
#   - "sitemap": fetch sitemap.xml and filter by path_filters (substrings).
#   - "seed_urls": start from a fixed list; optional follow_links does a
#                  single-level link extraction from the seed pages.
IAM_PROJECTS = {
    "keycloak": {
        "title": "Keycloak",
        "sitemap": "https://www.keycloak.org/sitemap.xml",
        "path_filters": ["/docs/", "/securing-apps/", "/guides/"],
    },
    "ory": {
        "title": "Ory (Kratos, Hydra, Keto, Oathkeeper)",
        "sitemap": "https://www.ory.sh/sitemap.xml",
        "path_filters": ["/docs/"],
    },
    "opa": {
        "title": "Open Policy Agent",
        "sitemap": "https://www.openpolicyagent.org/sitemap.xml",
        "path_filters": ["openpolicyagent.org/docs/"],
    },
    "vault": {
        "title": "HashiCorp Vault",
        "seed_urls": ["https://developer.hashicorp.com/vault/docs"],
        "follow_links": True,
        "path_filters": ["developer.hashicorp.com/vault/docs"],
    },
    "syncope": {
        "title": "Apache Syncope",
        # Reference + getting-started are monolithic HTML pages per version.
        "seed_urls": [
            "https://syncope.apache.org/docs/4.1/reference-guide.html",
            "https://syncope.apache.org/docs/4.1/getting-started.html",
            "https://syncope.apache.org/docs/4.0/reference-guide.html",
            "https://syncope.apache.org/docs/4.0/getting-started.html",
        ],
        "follow_links": False,
    },
    "freeipa": {
        "title": "FreeIPA",
        "seed_urls": ["https://www.freeipa.org/page/Documentation.html"],
        "follow_links": True,
        "path_filters": ["freeipa.org/page/"],
    },
}

GOOGLE_PSE_CX = os.environ.get("GOOGLE_PSE_CX")
CUSTOM_SEARCH_URL = "https://www.googleapis.com/customsearch/v1"
SERPAPI_API_KEY = os.environ.get("SERPAPI_API_KEY", "").strip()
BRAVE_SEARCH_API_KEY = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
IAM_DOCS_SEARCH_PROVIDER = os.environ.get("IAM_DOCS_SEARCH_PROVIDER", "auto").strip().lower()

VERTEX_AI_PROJECT = os.environ.get("VERTEX_AI_PROJECT")
VERTEX_AI_LOCATION = os.environ.get("VERTEX_AI_LOCATION", "global")
VERTEX_AI_IAM_ENGINE_ID = os.environ.get("VERTEX_AI_IAM_ENGINE_ID")
_vertex_ai_creds = None


def _vertex_ai_access_token() -> str:
    """Return a fresh OAuth access token from ADC or service account."""
    global _vertex_ai_creds
    try:
        import google.auth
        from google.auth.transport.requests import Request as _GARequest
    except ImportError as e:
        raise RuntimeError(
            "google-auth not installed. Run: pip install google-auth"
        ) from e
    if _vertex_ai_creds is None:
        _vertex_ai_creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
    if not _vertex_ai_creds.valid:
        _vertex_ai_creds.refresh(_GARequest())
    return _vertex_ai_creds.token


def _search_iam_docs_vertex(query: str, max_results: int) -> dict:
    if not VERTEX_AI_PROJECT or not VERTEX_AI_IAM_ENGINE_ID:
        raise ValueError("VERTEX_AI_PROJECT and VERTEX_AI_IAM_ENGINE_ID must be set")
    token = _vertex_ai_access_token()
    url = (
        f"https://discoveryengine.googleapis.com/v1/projects/{VERTEX_AI_PROJECT}"
        f"/locations/{VERTEX_AI_LOCATION}/collections/default_collection"
        f"/engines/{VERTEX_AI_IAM_ENGINE_ID}/servingConfigs/default_search:search"
    )
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Goog-User-Project": VERTEX_AI_PROJECT,
        },
        json={"query": query, "pageSize": max_results},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


# Brave rejects a `q` longer than 400 characters with HTTP 422 (too_long).
# The full IAM_DOCS_DOMAINS site: chain is roughly 640 characters, so the
# site list has to be split into batches that each fit inside the cap.
BRAVE_MAX_QUERY_CHARS = 380
BRAVE_MAX_BATCHES = 3


def _rank_iam_domains(query: str) -> list[str]:
    """Order the corpus so domains the query names explicitly come first."""
    terms = {t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) > 2}
    if not terms:
        return list(IAM_DOCS_DOMAINS)

    def score(domain: str) -> int:
        stem = domain.split(".")[0].lower()
        if stem in terms:
            return 2
        return 1 if any(t in stem or stem in t for t in terms) else 0

    return sorted(IAM_DOCS_DOMAINS, key=lambda d: -score(d))


def _iam_docs_sites_query(query: str, domains: Optional[list[str]] = None) -> str:
    sites = " OR ".join(f"site:{d}" for d in (domains or IAM_DOCS_DOMAINS))
    return f"({query}) ({sites})"


def _iam_domain_batches(query: str, max_chars: int) -> list[list[str]]:
    """Split the ranked corpus into site: batches that each fit under max_chars."""
    batches: list[list[str]] = []
    current: list[str] = []
    for domain in _rank_iam_domains(query):
        candidate = current + [domain]
        if current and len(_iam_docs_sites_query(query, candidate)) > max_chars:
            batches.append(current)
            current = [domain]
        else:
            current = candidate
    if current:
        batches.append(current)
    return batches


def _brave_web_search(q: str, count: int) -> dict:
    resp = requests.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": q, "count": count},
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": BRAVE_SEARCH_API_KEY,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def _search_iam_docs_brave(query: str, max_results: int) -> dict:
    """Query Brave across the corpus, fanning out so no request exceeds the cap.

    Brave caps `q` at 400 characters, which the full site: chain blows past.
    The corpus is relevance-ranked against the query, split into batches that
    fit, and the merged results are de-duplicated by URL.
    """
    if not BRAVE_SEARCH_API_KEY:
        raise ValueError("BRAVE_SEARCH_API_KEY not set")

    batches = _iam_domain_batches(query, BRAVE_MAX_QUERY_CHARS)[:BRAVE_MAX_BATCHES]
    merged: list[dict] = []
    seen: set[str] = set()
    first_error: Exception | None = None

    for i, batch in enumerate(batches):
        if i:
            time.sleep(1.1)  # Brave's free tier allows one request per second.
        try:
            data = _brave_web_search(_iam_docs_sites_query(query, batch), max_results)
        except Exception as e:  # noqa: BLE001 - one bad batch must not sink the rest
            if first_error is None:
                first_error = e
            continue
        for result in data.get("web", {}).get("results", []):
            url = result.get("url", "")
            if url and url not in seen:
                seen.add(url)
                merged.append(result)
        if len(merged) >= max_results:
            break

    if not merged and first_error is not None:
        raise first_error
    return {"web": {"results": merged[:max_results]}}


def _search_iam_docs_serpapi(query: str, max_results: int) -> dict:
    if not SERPAPI_API_KEY:
        raise ValueError("SERPAPI_API_KEY not set")
    resp = requests.get(
        "https://serpapi.com/search.json",
        params={
            "engine": "google",
            "q": _iam_docs_sites_query(query),
            "num": max_results,
            "api_key": SERPAPI_API_KEY,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def _search_iam_docs_google_pse(query: str, max_results: int) -> dict:
    if not GOOGLE_PSE_CX:
        raise ValueError("GOOGLE_PSE_CX not set")
    if not GOOGLE_DEVKNOWLEDGE_API_KEY:
        raise ValueError("GOOGLE_DEVKNOWLEDGE_API_KEY not set")
    resp = requests.get(
        CUSTOM_SEARCH_URL,
        headers={"X-goog-api-key": GOOGLE_DEVKNOWLEDGE_API_KEY},
        params={
            "cx": GOOGLE_PSE_CX,
            "q": query,
            "num": max_results,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


# ── Path A ──────────────────────────────────────────────────────────────

@mcp.tool()
def search_iam_docs(query: str, max_results: int = 10) -> str:
    """
    Live search across ~23 OSS IAM documentation sites via Google
    Programmable Search Engine.

    Covers Keycloak, Ory, SuperTokens, Authelia, authentik, ZITADEL, Logto,
    Casdoor, Authgear, Kanidm, FreeIPA, Apache Syncope, OPA, Cerbos,
    SpiceDB (authzed), Casbin, Permify, Topaz, Warrant, Pomerium,
    HashiCorp Vault, Infisical, and standards/explainers (webauthn.guide,
    jwt.io, IETF datatracker, zanzibar.academy).

    Requires env vars GOOGLE_PSE_CX + GOOGLE_DEVKNOWLEDGE_API_KEY (the key
    must have the Custom Search JSON API enabled).

    Args:
        query: Search terms.
        max_results: 1-10 results per call (Custom Search API max is 10).
    """
    max_results = _clamp(max_results, 1, 10)
    providers: list[str]
    if IAM_DOCS_SEARCH_PROVIDER in {"vertex", "brave", "serpapi", "google"}:
        providers = [IAM_DOCS_SEARCH_PROVIDER]
    else:
        providers = []
        if VERTEX_AI_PROJECT and VERTEX_AI_IAM_ENGINE_ID:
            providers.append("vertex")
        if BRAVE_SEARCH_API_KEY:
            providers.append("brave")
        if SERPAPI_API_KEY:
            providers.append("serpapi")
        providers.append("google")

    last_error: str | None = None
    for p in providers:
        try:
            if p == "vertex":
                data = _search_iam_docs_vertex(query, max_results)
                items = []
                for r in data.get("results", [])[:max_results]:
                    d = r.get("document", {}).get("derivedStructData", {}) or {}
                    snippet = ""
                    snips = d.get("snippets") or []
                    if snips and isinstance(snips, list):
                        snippet = snips[0].get("snippet", "") if isinstance(snips[0], dict) else ""
                    items.append({
                        "title": d.get("title", ""),
                        "url": d.get("link", "") or d.get("formattedUrl", ""),
                        "snippet": snippet,
                        "display_url": d.get("displayLink", ""),
                    })
                return json.dumps({
                    "source": "iam_docs_vertex",
                    "query": query,
                    "count": len(items),
                    "results": items,
                }, indent=2)

            if p == "brave":
                data = _search_iam_docs_brave(query, max_results)
                items = []
                for r in data.get("web", {}).get("results", [])[:max_results]:
                    items.append({
                        "title": r.get("title", ""),
                        "url": r.get("url", ""),
                        "snippet": r.get("description", ""),
                        "display_url": r.get("profile", {}).get("name", ""),
                    })
                return json.dumps({
                    "source": "iam_docs_brave",
                    "query": query,
                    "count": len(items),
                    "results": items,
                }, indent=2)

            if p == "serpapi":
                data = _search_iam_docs_serpapi(query, max_results)
                items = []
                for r in data.get("organic_results", [])[:max_results]:
                    items.append({
                        "title": r.get("title", ""),
                        "url": r.get("link", ""),
                        "snippet": r.get("snippet", ""),
                        "display_url": r.get("displayed_link", ""),
                    })
                return json.dumps({
                    "source": "iam_docs_serpapi",
                    "query": query,
                    "count": len(items),
                    "results": items,
                }, indent=2)

            data = _search_iam_docs_google_pse(query, max_results)
            items = []
            for r in data.get("items", []):
                items.append({
                    "title": r.get("title", ""),
                    "url": r.get("link", ""),
                    "snippet": r.get("snippet", ""),
                    "display_url": r.get("displayLink", ""),
                })
            return json.dumps({
                "source": "iam_docs_pse",
                "query": query,
                "total_results": int(data.get("searchInformation", {}).get("totalResults", "0")),
                "count": len(items),
                "results": items,
            }, indent=2)
        except requests.HTTPError as e:
            status = getattr(e.response, "status_code", None)
            body = getattr(e.response, "text", "")
            last_error = f"{p}: HTTP {status} {_redact(body)[:200]}"
        except Exception as e:
            last_error = f"{p}: {e}"

    return json.dumps({
        "error": "IAM docs search failed",
        "details": _redact(last_error or ""),
        "hint": "Set IAM_DOCS_SEARCH_PROVIDER to one of: brave, serpapi, google, auto. "
                "Also ensure SERPAPI_API_KEY or BRAVE_SEARCH_API_KEY is set "
                "for non-Google providers.",
    }, indent=2)


# ── Path C ──────────────────────────────────────────────────────────────

def _extract_main_text(html: str) -> tuple[str, str]:
    """Return (title, plain_text) from an HTML page, stripping scripts/styles/tags."""
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.I | re.S)
    title = title_match.group(1).strip() if title_match else ""

    body = re.sub(r"<script\b[^<]*(?:(?!</script>)<[^<]*)*</script>", " ", html, flags=re.I)
    body = re.sub(r"<style\b[^<]*(?:(?!</style>)<[^<]*)*</style>", " ", body, flags=re.I)
    body = re.sub(r"<nav\b[^<]*(?:(?!</nav>)<[^<]*)*</nav>", " ", body, flags=re.I)
    body = re.sub(r"<footer\b[^<]*(?:(?!</footer>)<[^<]*)*</footer>", " ", body, flags=re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = re.sub(r"\s+", " ", body).strip()
    return title, body


def _parse_sitemap(xml: str) -> list[str]:
    """Extract <loc> URLs from a sitemap (handles sitemap-index too)."""
    return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)


def _extract_links(html: str, base_url: str) -> list[str]:
    """Pull href URLs out of HTML and resolve relative paths against base_url."""
    from urllib.parse import urljoin
    hrefs = re.findall(r'href\s*=\s*["\']([^"\'#]+)', html, flags=re.I)
    return [urljoin(base_url, h) for h in hrefs]


def _resolve_project_urls(cfg: dict) -> list[str]:
    """Build the candidate URL list for a project based on its config."""
    path_filters = cfg.get("path_filters", [])

    if "sitemap" in cfg:
        try:
            r = requests.get(
                cfg["sitemap"],
                headers={"User-Agent": AWS_DOCS_USER_AGENT},
                timeout=30,
            )
            r.raise_for_status()
        except Exception as e:
            raise RuntimeError(f"Sitemap fetch failed: {e}")

        urls = _parse_sitemap(r.text)
        nested = [u for u in urls if u.endswith(".xml")]
        if nested and len(nested) == len(urls):
            expanded = []
            for nu in nested[:10]:
                try:
                    rr = requests.get(nu, timeout=30)
                    rr.raise_for_status()
                    expanded.extend(_parse_sitemap(rr.text))
                except Exception as e:
                    logger.debug("Nested sitemap fetch skipped for %s: %s", nu, e)
                    continue
            urls = expanded
    elif "seed_urls" in cfg:
        urls = list(cfg["seed_urls"])
        if cfg.get("follow_links"):
            for seed in list(cfg["seed_urls"]):
                try:
                    r = requests.get(
                        seed,
                        headers={"User-Agent": AWS_DOCS_USER_AGENT},
                        timeout=30,
                    )
                    r.raise_for_status()
                    urls.extend(_extract_links(r.text, seed))
                except Exception as e:
                    logger.debug("Seed URL crawl skipped for %s: %s", seed, e)
                    continue
    else:
        raise RuntimeError("Project config has neither 'sitemap' nor 'seed_urls'.")

    if path_filters:
        urls = [u for u in urls if any(f in u for f in path_filters)]

    seen = set()
    return [u for u in urls if not (u in seen or seen.add(u))]


@mcp.tool()
def index_iam_project(project: str, max_pages: int = 100) -> str:
    """
    Crawl one IAM project's docs and index into the local FTS store. Pages
    are stored with IDs like 'iam:<project>:<hash>' so query_papers and
    search_iam_index find them.

    Tier-1 projects: keycloak, ory, opa (sitemap-based);
                     vault, syncope, freeipa (seed-URL based).

    Args:
        project: Project key (see list_iam_indexed for available keys).
        max_pages: Cap on pages fetched per run (default 100). Raise later
                   runs to grow the corpus; already-indexed pages are skipped
                   when their content hash matches.
    """
    if project not in IAM_PROJECTS:
        return json.dumps({
            "error": f"Unknown project '{project}'.",
            "available": sorted(IAM_PROJECTS.keys()),
        }, indent=2)

    cfg = IAM_PROJECTS[project]
    max_pages = _clamp(max_pages, 1, 500)

    try:
        all_urls = _resolve_project_urls(cfg)
    except Exception as e:
        return json.dumps({"error": str(e), "project": project}, indent=2)

    candidates = all_urls[:max_pages]

    idx = _get_index()
    stats = {"fetched": 0, "indexed": 0, "skipped": 0, "failed": 0}
    errors = []

    for url in candidates:
        page_id = f"iam:{project}:{hashlib.sha1(url.encode()).hexdigest()[:16]}"
        try:
            r = requests.get(
                url,
                headers={"User-Agent": AWS_DOCS_USER_AGENT},
                timeout=30,
            )
            r.raise_for_status()
            stats["fetched"] += 1
        except Exception as e:
            stats["failed"] += 1
            errors.append({"url": url, "error": str(e)})
            continue

        title, text = _extract_main_text(r.text)
        if len(text) < 200:
            stats["skipped"] += 1
            continue

        content_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
        if not idx.needs_reindex(page_id, content_hash):
            stats["skipped"] += 1
            continue

        chunks = chunk_pages([{"page": 1, "text": text}])
        meta = {
            "arxiv_id": page_id,
            "title": title or url,
            "authors": [],
            "summary": text[:400],
            "categories": ["iam", project],
            "published": "",
        }
        idx.upsert_paper(meta, chunks, url, 1, content_hash)
        stats["indexed"] += 1
        time.sleep(0.2)  # be polite to the doc host

    return json.dumps({
        "project": project,
        "title": cfg["title"],
        "sitemap_urls_total": len(all_urls),
        "candidate_urls": len(candidates),
        "stats": stats,
        "errors": errors[:5],
    }, indent=2)


@mcp.tool()
def search_iam_index(query: str, project: str = "", max_results: int = 20) -> str:
    """
    Full-text search over locally indexed IAM docs (populated by
    `index_iam_project`).

    Args:
        query: Search terms (supports FTS5 syntax — see query_papers).
        project: Optional project key to restrict results (e.g. 'keycloak').
        max_results: Max chunks to return (default 20).
    """
    idx = _get_index()
    sql_prefix = "iam:%"
    if project:
        if project not in IAM_PROJECTS:
            return json.dumps({
                "error": f"Unknown project '{project}'.",
                "available": sorted(IAM_PROJECTS.keys()),
            }, indent=2)
        sql_prefix = f"iam:{project}:%"

    fts_query = idx.to_fts_query(query)
    rows = idx.conn.execute("""
        SELECT c.arxiv_id, c.heading, c.content, c.chunk_index,
               p.title, p.pdf_path AS url, rank
        FROM chunks_fts
        JOIN chunks c ON c.chunk_id = chunks_fts.rowid
        JOIN papers p ON p.arxiv_id = c.arxiv_id
        WHERE chunks_fts MATCH ? AND c.arxiv_id LIKE ?
        ORDER BY rank
        LIMIT ?
    """, (fts_query, sql_prefix, max_results)).fetchall()

    results = []
    for row in rows:
        page_id = row["arxiv_id"]
        proj = page_id.split(":")[1] if page_id.startswith("iam:") else ""
        results.append({
            "project": proj,
            "title": row["title"],
            "url": row["url"],
            "heading": row["heading"],
            "snippet": row["content"][:500],
            "relevance_rank": row["rank"],
        })
    return json.dumps({
        "query": query,
        "project_filter": project or "all",
        "count": len(results),
        "results": results,
    }, indent=2)


@mcp.tool()
def list_iam_indexed() -> str:
    """
    Show which IAM projects are available for indexing and how many pages
    are currently stored for each.
    """
    idx = _get_index()
    counts = {}
    for row in idx.conn.execute("""
        SELECT arxiv_id FROM papers WHERE arxiv_id LIKE 'iam:%'
    """).fetchall():
        proj = row["arxiv_id"].split(":")[1]
        counts[proj] = counts.get(proj, 0) + 1

    projects = []
    for key, cfg in IAM_PROJECTS.items():
        projects.append({
            "key": key,
            "title": cfg["title"],
            "source": cfg.get("sitemap") or f"seed_urls ({len(cfg.get('seed_urls', []))})",
            "indexed_pages": counts.get(key, 0),
        })
    return json.dumps({
        "total_indexed_pages": sum(counts.values()),
        "projects": projects,
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# GITHUB (narrow, research-focused tools)
# ═══════════════════════════════════════════════════════════════════════════
#
# A small set of GitHub tools aimed at research workflows: finding paper
# implementations, browsing topic-related repos, and reading READMEs. For
# general GitHub work (issues, PRs, actions, writes) use the official
# github/github-mcp-server alongside this one — don't duplicate it here.
#
# Auth: set GITHUB_TOKEN for 5000 req/hr and to enable code search
# (code search *requires* auth). Without a token, repo search still works
# at 60 req/hr.

GITHUB_API_BASE = "https://api.github.com"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()


def _github_headers() -> dict:
    h = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "my-research-mcp-server/2.0",
    }
    if GITHUB_TOKEN:
        h["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return h


@mcp.tool()
def search_github_repos(query: str, max_results: int = 10, sort: str = "stars") -> str:
    """
    Search GitHub repositories — useful for finding reference
    implementations, topic surveys, or tooling related to a paper.

    Args:
        query: GitHub search query (supports qualifiers like
               'topic:diffusion language:python stars:>100').
        max_results: 1-50 results (default 10).
        sort: 'stars', 'forks', 'updated', or 'best-match' (default 'stars').
    """
    max_results = _clamp(max_results, 1, 50)
    params = {"q": query, "per_page": max_results}
    if sort != "best-match":
        params["sort"] = sort
        params["order"] = "desc"
    try:
        resp = requests.get(
            f"{GITHUB_API_BASE}/search/repositories",
            params=params,
            headers=_github_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        return json.dumps({"error": f"GitHub repo search failed: {e}"}, indent=2)

    items = []
    for r in data.get("items", [])[:max_results]:
        items.append({
            "full_name": r.get("full_name", ""),
            "url": r.get("html_url", ""),
            "description": r.get("description", ""),
            "stars": r.get("stargazers_count", 0),
            "forks": r.get("forks_count", 0),
            "language": r.get("language", ""),
            "topics": r.get("topics", []),
            "updated_at": r.get("updated_at", ""),
        })
    return json.dumps({
        "source": "github_repos",
        "query": query,
        "total_count": data.get("total_count", 0),
        "count": len(items),
        "results": items,
    }, indent=2)


@mcp.tool()
def search_github_code(query: str, max_results: int = 10) -> str:
    """
    Search code across public GitHub repositories. Requires GITHUB_TOKEN.

    Useful for finding implementations of a specific algorithm, function
    name, or string from a paper.

    Args:
        query: GitHub code-search query (supports 'repo:', 'language:',
               'filename:', 'path:' qualifiers).
        max_results: 1-30 results (default 10).
    """
    if not GITHUB_TOKEN:
        return json.dumps({
            "error": "GITHUB_TOKEN not set.",
            "hint": "Code search requires auth. Create a fine-grained PAT "
                    "with public-repo read access and export GITHUB_TOKEN.",
        }, indent=2)

    max_results = _clamp(max_results, 1, 30)
    try:
        resp = requests.get(
            f"{GITHUB_API_BASE}/search/code",
            params={"q": query, "per_page": max_results},
            headers=_github_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        return json.dumps({"error": f"GitHub code search failed: {e}"}, indent=2)

    items = []
    for r in data.get("items", [])[:max_results]:
        repo = r.get("repository", {}) or {}
        items.append({
            "repo": repo.get("full_name", ""),
            "path": r.get("path", ""),
            "url": r.get("html_url", ""),
            "score": r.get("score", 0),
        })
    return json.dumps({
        "source": "github_code",
        "query": query,
        "total_count": data.get("total_count", 0),
        "count": len(items),
        "results": items,
    }, indent=2)


@mcp.tool()
def fetch_github_readme(repo: str, max_chars: int = 20000) -> str:
    """
    Fetch a repo's README as plain text.

    Args:
        repo: 'owner/name' (e.g. 'pytorch/pytorch').
        max_chars: Truncate at this many chars (default 20000).
    """
    # Anything else could reach other API paths with the owner's token.
    valid = re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9._-]+", repo)
    if not valid or repo.split("/")[1] in (".", ".."):
        return json.dumps({"error": "repo must be in 'owner/name' form"}, indent=2)

    try:
        resp = requests.get(
            f"{GITHUB_API_BASE}/repos/{repo}/readme",
            headers={**_github_headers(), "Accept": "application/vnd.github.raw"},
            timeout=30,
        )
        resp.raise_for_status()
        text = resp.text
    except Exception as e:
        return json.dumps({"error": f"README fetch failed: {e}", "repo": repo}, indent=2)

    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    return json.dumps({
        "repo": repo,
        "char_count": len(text),
        "truncated": truncated,
        "text": text,
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# DUCKDB TOOLS
# ═══════════════════════════════════════════════════════════════════════════
# Read-only SQL analytics over the existing SQLite papers/chunks DB, plus ad
# hoc SQL over Parquet/CSV/JSON files. Uses DuckDB — a copy of the SQLite
# tables and columnar file readers. Only SELECT/WITH queries are allowed.

DUCKDB_DATASETS_DIR = os.environ.get(
    "DUCKDB_DATASETS_DIR",
    os.path.expanduser("~/research-datasets"),
)
_duckdb_conn = None


def _duckdb() -> "object":
    """Return a shared in-memory DuckDB connection (lazy).

    For the embedding tools' fixed queries only. It is not locked down and has
    the sqlite extension loaded, so caller SQL must use _locked_duckdb().
    """
    global _duckdb_conn
    import duckdb
    if _duckdb_conn is None:
        _duckdb_conn = duckdb.connect(database=":memory:")
        # The embedding tools read chunks from the SQLite papers index.
        try:
            _duckdb_conn.execute("INSTALL sqlite; LOAD sqlite;")
            _duckdb_conn.execute(
                f"ATTACH '{DEFAULT_DB_PATH}' AS papers_db (TYPE sqlite, READ_ONLY);"
            )
        except Exception as e:
            raise RuntimeError(
                f"DuckDB failed to attach SQLite database at {DEFAULT_DB_PATH}: {e}"
            ) from e
    return _duckdb_conn


def _copy_paper_index(con, db_path: str) -> None:
    """Copy the papers and chunks tables into the DuckDB database *con* has open.

    DuckDB's sqlite extension is not used here: its sqlite_scan opens any
    database file, whatever the access settings say. The rows pass through a
    private temporary folder, which DuckDB loads far faster than Python objects.
    """
    source = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        source.execute("BEGIN")  # both tables from the same moment
        # Inside this process's folder, so a later server can remove it after a kill.
        parent = _index_copy_dir.name if _index_copy_dir else None
        with tempfile.TemporaryDirectory(dir=parent) as folder:
            for table in ("papers", "chunks"):
                info = source.execute(f"PRAGMA table_info({table})").fetchall()
                if not info:
                    continue
                types = {
                    row[1]: "BIGINT" if row[2].upper() == "INTEGER" else "VARCHAR"
                    for row in info
                }
                columns = ", ".join(f'"{name}" {kind}' for name, kind in types.items())
                con.execute(f"CREATE TABLE {table} ({columns})")
                path = Path(folder) / f"{table}.ndjson"
                with open(path, "w", encoding="utf-8") as out:
                    for row in source.execute(f"SELECT * FROM {table}"):
                        out.write(json.dumps(dict(zip(types, row))) + "\n")
                if path.stat().st_size:
                    spec = ", ".join(f"'{name}': '{kind}'" for name, kind in types.items())
                    con.execute(
                        f"INSERT INTO {table} BY NAME SELECT * FROM "
                        f"read_json(?, format='newline_delimited', columns={{{spec}}})",
                        [str(path)],
                    )
    finally:
        source.close()


_index_copy_lock = threading.Lock()
_index_copy_dir = None  # private folder, removed at normal exit (see below after a kill)
_index_copy = None  # (signature of the SQLite files, path of the DuckDB copy)


def _index_signature(db_path: str) -> tuple:
    """Changes whenever the SQLite file or its write-ahead log does."""
    signature = [str(Path(db_path).resolve())]
    for name in (db_path, f"{db_path}-wal"):
        try:
            info = os.stat(name)
        except FileNotFoundError:
            info = None
        # An empty log holds nothing, and merely opening the database can create one.
        signature.append(
            (info.st_ino, info.st_size, info.st_mtime_ns) if info and info.st_size else None
        )
    return tuple(signature)


_INDEX_DIR_PREFIX = "research-mcp-index-"


def _remove_dead_index_copies() -> None:
    """Delete index copies left by servers that were killed before they could."""
    if os.name != "posix":  # os.kill(pid, 0) would end the process on Windows
        return
    name = re.compile(re.escape(_INDEX_DIR_PREFIX) + r"([1-9][0-9]{0,6})-[a-z0-9_]{8}")
    for folder in Path(tempfile.gettempdir()).iterdir():
        match = name.fullmatch(folder.name)
        if not match:
            continue
        try:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                continue
            os.kill(int(match[1]), 0)
        except ProcessLookupError:
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def _attach_paper_index(con, db_path: str) -> None:
    """Attach a read-only copy of the paper index to *con* as papers_db.

    The copy is rebuilt only after the index changes.
    """
    import duckdb

    global _index_copy_dir, _index_copy
    if not Path(db_path).exists():
        raise FileNotFoundError(
            f"No paper index at {db_path}; index a paper first or check ARXIV_DB_PATH"
        )
    with _index_copy_lock:
        signature = _index_signature(db_path)
        # The system may delete old temporary files while the server runs.
        if (
            _index_copy is None
            or _index_copy[0] != signature
            or not _index_copy[1].exists()
        ):
            if _index_copy_dir is None or not Path(_index_copy_dir.name).is_dir():
                _remove_dead_index_copies()
                _index_copy_dir = tempfile.TemporaryDirectory(
                    prefix=f"{_INDEX_DIR_PREFIX}{os.getpid()}-"
                )
            path = Path(_index_copy_dir.name) / f"{uuid.uuid4().hex}.duckdb"
            try:
                with duckdb.connect(str(path)) as build:
                    _copy_paper_index(build, db_path)
            except Exception:
                path.unlink(missing_ok=True)
                raise
            old, _index_copy = _index_copy, (signature, path)
            if old:
                old[1].unlink(missing_ok=True)  # open readers keep their handle
        copy = str(_index_copy[1]).replace("'", "''")
        con.execute(f"ATTACH '{copy}' AS papers_db (READ_ONLY)")


def _locked_duckdb(allowed_dirs: list, papers_db: str = ""):
    """A new connection for caller SQL that can read only what it is given.

    DuckDB itself enforces this: files under *allowed_dirs* and, if asked, a
    copy of the paper index. The settings are locked so a query cannot undo them.
    """
    import duckdb
    con = duckdb.connect(database=":memory:")
    try:
        if papers_db:
            _attach_paper_index(con, papers_db)
        dirs = ", ".join("'{}'".format(d.replace("'", "''")) for d in allowed_dirs)
        con.execute(f"SET allowed_directories = [{dirs}]")
        con.execute("SET autoinstall_known_extensions = false")
        con.execute("SET autoload_known_extensions = false")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    except Exception:
        con.close()
        raise
    return con


_READ_ONLY_SQL_RE = re.compile(
    r"^\s*(?:with\b[\s\S]*?select\b|select\b|pragma\b|describe\b|show\b)",
    re.IGNORECASE,
)
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(attach|detach|copy\s+.*\s+to\b|insert|update|delete|drop|create|alter|"
    r"truncate|call|execute|export|load|install|set\s+\w+\s*=)\b",
    re.IGNORECASE,
)


def _ensure_read_only_sql(sql: str) -> Optional[str]:
    """Return an error string if the SQL is not a safe read-only query."""
    if ";" in sql.strip().rstrip(";"):
        return "Only a single SQL statement is allowed."
    if not _READ_ONLY_SQL_RE.match(sql):
        return "Only SELECT/WITH/PRAGMA/DESCRIBE/SHOW queries are allowed."
    if _FORBIDDEN_SQL_RE.search(sql):
        return "Statement contains forbidden keywords (writes/DDL/side-effects)."
    return None


def _duckdb_rows_to_json(cur) -> dict:
    cols = [d[0] for d in cur.description] if cur.description else []
    rows = cur.fetchall()
    return {
        "columns": cols,
        "row_count": len(rows),
        "rows": [dict(zip(cols, r)) for r in rows],
    }


@mcp.tool()
def analytics_sql(sql: str, limit: int = 100) -> str:
    """
    Run read-only SQL analytics over the local papers/chunks SQLite DB via
    DuckDB. Queries read a private copy of its tables, in schema `papers_db`.

    Tables available:
        papers_db.papers   - paper metadata (arxiv_id, title, authors JSON,
                             abstract, categories, published, pdf_path,
                             total_pages, indexed_at, content_hash)
        papers_db.chunks   - chunked text (chunk_id, arxiv_id, page_start,
                             page_end, chunk_index, heading, content)

    Examples:
        SELECT COUNT(*) FROM papers_db.papers
        SELECT SUBSTR(published, 1, 4) AS year, COUNT(*) AS n
          FROM papers_db.papers GROUP BY 1 ORDER BY 1 DESC
        SELECT arxiv_id, title FROM papers_db.papers WHERE title ILIKE '%keycloak%'
        SELECT arxiv_id, COUNT(*) AS chunk_count
          FROM papers_db.chunks GROUP BY arxiv_id
          ORDER BY chunk_count DESC LIMIT 10
        SELECT column_name, data_type FROM duckdb_columns()
          WHERE table_name = 'papers'

    Args:
        sql: A single SELECT/WITH/PRAGMA/DESCRIBE/SHOW query.
        limit: Max rows to return (default 100, hard cap 10000).
    """
    err = _ensure_read_only_sql(sql)
    if err:
        return json.dumps({"error": err}, indent=2)
    limit = _clamp(limit, 1, 10000)
    try:
        with _locked_duckdb([], papers_db=DEFAULT_DB_PATH) as con:
            cur = con.execute(f"SELECT * FROM ({sql.rstrip(';')}) AS _q LIMIT {limit}")
            result = _duckdb_rows_to_json(cur)
        result["limit"] = limit
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"analytics_sql failed: {e}"}, indent=2)


@mcp.tool()
def list_datasets() -> str:
    """
    List data files (Parquet/CSV/JSON/NDJSON) under DUCKDB_DATASETS_DIR so you
    can reference them from `dataset_query`.

    Set DUCKDB_DATASETS_DIR to change the root (default: ~/research-datasets).
    """
    root = Path(DUCKDB_DATASETS_DIR).resolve()  # the paths dataset_query accepts
    if not root.exists():
        return json.dumps({
            "datasets_dir": str(root),
            "exists": False,
            "hint": f"Create {root} and drop Parquet/CSV/JSON files into it.",
            "files": [],
            "file_count": 0,
        }, indent=2)
    exts = {".parquet", ".csv", ".tsv", ".json", ".ndjson", ".jsonl"}
    files = []
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in exts:
            files.append({
                "path": str(p),
                "relative": str(p.relative_to(root)),
                "size_bytes": p.stat().st_size,
                "ext": p.suffix.lower(),
            })
    files.sort(key=lambda x: x["relative"])
    return json.dumps({
        "datasets_dir": str(root),
        "exists": True,
        "file_count": len(files),
        "files": files,
    }, indent=2)


@mcp.tool()
def dataset_query(sql: str, limit: int = 100) -> str:
    """
    Run read-only SQL over Parquet/CSV/JSON/NDJSON files under
    DUCKDB_DATASETS_DIR. Reference files with DuckDB reader functions using
    paths (absolute or relative to DUCKDB_DATASETS_DIR).

    Examples:
        SELECT * FROM read_parquet('arxiv_meta.parquet') LIMIT 10
        SELECT category, COUNT(*) FROM read_csv_auto('openalex.csv') GROUP BY 1
        SELECT * FROM read_json_auto('dump.ndjson')

    For security, only file paths that resolve inside DUCKDB_DATASETS_DIR are
    allowed. Only a single SELECT/WITH/PRAGMA/DESCRIBE/SHOW statement.

    Args:
        sql: A single SELECT/WITH/PRAGMA/DESCRIBE/SHOW query.
        limit: Max rows to return (default 100, hard cap 10000).
    """
    err = _ensure_read_only_sql(sql)
    if err:
        return json.dumps({"error": err}, indent=2)

    root = Path(DUCKDB_DATASETS_DIR).resolve()
    root.mkdir(parents=True, exist_ok=True)

    # Extract file paths from DuckDB reader functions and sandbox them.
    reader_re = re.compile(
        r"(read_parquet|read_csv|read_csv_auto|read_json|read_json_auto|read_ndjson|"
        r"read_ndjson_auto|parquet_scan)\s*\(\s*['\"]([^'\"]+)['\"]",
        re.IGNORECASE,
    )
    safe_sql = sql
    for m in reader_re.finditer(sql):
        raw = m.group(2)
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = (root / raw)
        try:
            resolved = candidate.resolve()
        except Exception as e:
            return json.dumps(
                {"error": f"Cannot resolve path: {raw}", "exception_type": type(e).__name__},
                indent=2,
            )
        if root not in resolved.parents and resolved != root:
            return json.dumps({
                "error": "Path outside DUCKDB_DATASETS_DIR is not allowed",
                "path": str(resolved),
                "datasets_dir": str(root),
            }, indent=2)
        # Rewrite with the resolved absolute path.
        safe_sql = safe_sql.replace(f"'{raw}'", f"'{resolved}'").replace(
            f'"{raw}"', f"'{resolved}'"
        )

    limit = _clamp(limit, 1, 10000)
    try:
        with _locked_duckdb([f"{root}{os.sep}"]) as con:
            cur = con.execute(f"SELECT * FROM ({safe_sql.rstrip(';')}) AS _q LIMIT {limit}")
            result = _duckdb_rows_to_json(cur)
        result["limit"] = limit
        result["datasets_dir"] = str(root)
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"dataset_query failed: {e}", "sql": sql[:200]}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# SEMANTIC SEARCH (DuckDB VSS + fastembed)
# ═══════════════════════════════════════════════════════════════════════════
# Embeds paper chunks with a local ONNX model (fastembed) and stores vectors
# in a persistent DuckDB file with an HNSW index for fast cosine similarity.
# Default model: BAAI/bge-small-en-v1.5 (384-dim, ~100MB on first use).

EMBED_MODEL_NAME = os.environ.get("EMBED_MODEL_NAME", "BAAI/bge-small-en-v1.5")
EMBED_DIM = int(os.environ.get("EMBED_DIM", "384"))
EMBED_DB_PATH = os.environ.get(
    "EMBED_DB_PATH",
    os.path.join(DEFAULT_DOWNLOAD_DIR, "embeddings.duckdb"),
)
_embed_model = None


def _get_embed_model():
    """Lazy-load the fastembed model (downloads on first use)."""
    global _embed_model
    if _embed_model is None:
        try:
            from fastembed import TextEmbedding
        except ImportError as e:
            raise RuntimeError(
                "fastembed not installed. Run: pip install fastembed"
            ) from e
        logger.info(f"Loading embedding model: {EMBED_MODEL_NAME}")
        _embed_model = TextEmbedding(model_name=EMBED_MODEL_NAME)
    return _embed_model


def _embed_texts(texts: list[str]) -> list[list[float]]:
    """Return one 384-dim embedding per input text (as python floats)."""
    model = _get_embed_model()
    return [list(map(float, v)) for v in model.embed(texts)]


def _ensure_embed_schema(con) -> None:
    """Attach persistent embeddings DB + ensure table and HNSW index exist."""
    # Only attach once per connection.
    attached = con.execute(
        "SELECT 1 FROM duckdb_databases() WHERE database_name='emb'"
    ).fetchone()
    if not attached:
        Path(EMBED_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        con.execute(f"ATTACH '{EMBED_DB_PATH}' AS emb;")
    con.execute("INSTALL vss; LOAD vss;")
    con.execute("SET hnsw_enable_experimental_persistence=true;")
    con.execute(f"""
        CREATE TABLE IF NOT EXISTS emb.embeddings (
            chunk_id BIGINT PRIMARY KEY,
            arxiv_id VARCHAR,
            content_hash VARCHAR,
            embedding FLOAT[{EMBED_DIM}]
        );
    """)
    # HNSW index (no-op if it already exists).
    try:
        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_embeddings_hnsw
            ON emb.embeddings USING HNSW (embedding)
            WITH (metric = 'cosine');
        """)
    except Exception as e:
        logger.warning(f"HNSW index create skipped: {e}")


@mcp.tool()
def embedding_stats() -> str:
    """
    Show how many chunks are embedded vs total, and the embedding model in use.
    """
    try:
        con = _duckdb()
        _ensure_embed_schema(con)
        total = con.execute("SELECT COUNT(*) FROM papers_db.chunks").fetchone()[0]
        embedded = con.execute("SELECT COUNT(*) FROM emb.embeddings").fetchone()[0]
        return json.dumps({
            "model": EMBED_MODEL_NAME,
            "dimensions": EMBED_DIM,
            "embeddings_db": EMBED_DB_PATH,
            "total_chunks": total,
            "embedded_chunks": embedded,
            "missing": max(0, total - embedded),
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": f"embedding_stats failed: {e}"}, indent=2)


@mcp.tool()
def embed_chunks(limit: int = 500, batch_size: int = 32) -> str:
    """
    Embed paper chunks that don't yet have embeddings. Run this after
    indexing new papers. Uses the local fastembed ONNX model (no API calls).

    Args:
        limit: Max chunks to embed in this call (default 500, cap 10000).
        batch_size: Model batch size (default 32).
    """
    limit = _clamp(limit, 1, 10000)
    batch_size = _clamp(batch_size, 1, 256)
    try:
        con = _duckdb()
        _ensure_embed_schema(con)
        rows = con.execute(f"""
            SELECT c.chunk_id, c.arxiv_id, c.content
            FROM papers_db.chunks c
            LEFT JOIN emb.embeddings e ON e.chunk_id = c.chunk_id
            WHERE e.chunk_id IS NULL
              AND c.content IS NOT NULL
              AND LENGTH(c.content) > 0
            ORDER BY c.chunk_id
            LIMIT {limit}
        """).fetchall()
        if not rows:
            return json.dumps({
                "status": "up_to_date",
                "embedded_this_call": 0,
            }, indent=2)

        inserted = 0
        for i in range(0, len(rows), batch_size):
            batch = rows[i : i + batch_size]
            texts = [r[2] for r in batch]
            vectors = _embed_texts(texts)
            for (chunk_id, arxiv_id, content), vec in zip(batch, vectors):
                chash = hashlib.sha1(content.encode("utf-8", "ignore")).hexdigest()
                con.execute(
                    "INSERT OR REPLACE INTO emb.embeddings "
                    "(chunk_id, arxiv_id, content_hash, embedding) VALUES (?, ?, ?, ?)",
                    [chunk_id, arxiv_id, chash, vec],
                )
                inserted += 1
        con.execute("CHECKPOINT emb;")
        return json.dumps({
            "status": "ok",
            "embedded_this_call": inserted,
            "model": EMBED_MODEL_NAME,
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": f"embed_chunks failed: {e}"}, indent=2)


@mcp.tool()
def semantic_search(query: str, max_results: int = 10, arxiv_id: str = "") -> str:
    """
    Semantic (vector) search over embedded paper chunks using cosine similarity.

    Requires chunks to have been embedded via `embed_chunks`. Only embedded
    chunks participate in the search — unembedded chunks are skipped.

    Args:
        query: Natural-language query.
        max_results: Max chunks to return (default 10, cap 100).
        arxiv_id: Optional — restrict results to a single paper.
    """
    max_results = _clamp(max_results, 1, 100)
    try:
        con = _duckdb()
        _ensure_embed_schema(con)
        qvec = _embed_texts([query])[0]
        where = ""
        params: list = [qvec]
        if arxiv_id:
            where = "WHERE e.arxiv_id = ?"
            params.append(arxiv_id)
        sql = f"""
            SELECT e.chunk_id, e.arxiv_id, c.heading, c.page_start, c.content,
                   array_cosine_similarity(e.embedding, ?::FLOAT[{EMBED_DIM}]) AS score
            FROM emb.embeddings e
            JOIN papers_db.chunks c ON c.chunk_id = e.chunk_id
            {where}
            ORDER BY score DESC
            LIMIT {max_results}
        """
        cur = con.execute(sql, params)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        results = []
        for r in rows:
            d = dict(zip(cols, r))
            content = d.get("content") or ""
            if len(content) > 600:
                content = content[:600] + "..."
            results.append({
                "chunk_id": d["chunk_id"],
                "arxiv_id": d["arxiv_id"],
                "heading": d.get("heading") or "",
                "page_start": d.get("page_start") or 0,
                "score": round(float(d["score"]), 4),
                "snippet": content,
            })
        return json.dumps({
            "query": query,
            "model": EMBED_MODEL_NAME,
            "count": len(results),
            "results": results,
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": f"semantic_search failed: {e}"}, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# SOURCE ADAPTER TOOLS (Europe PMC, Crossref updates, OpenCitations, ClinicalTrials.gov)
# ═══════════════════════════════════════════════════════════════════════════
#
# Thin MCP wrappers around the bounded, tested adapters in research_mcp/adapters.
# The adapters cap page size (50) and response size, and raise AdapterError on
# HTTP failures; each tool converts failures into the usual {"error": ...} JSON.
# DataCite has an adapter too, but resolve_doi already covers DataCite DOIs.

from research_mcp.adapters.base import AdapterError, BaseAdapter, encode_cursor  # noqa: E402
from research_mcp.adapters.clinical_trials import ClinicalTrialsAdapter  # noqa: E402
from research_mcp.adapters.europe_pmc import EuropePMCAdapter  # noqa: E402
from research_mcp.adapters.opencitations import OpenCitationsAdapter  # noqa: E402
from research_mcp.adapters.retractions import RetractionWatchAdapter  # noqa: E402
from research_mcp.models import SearchRequest  # noqa: E402

ADAPTER_PAGE_MAX = 50
ADAPTER_USER_AGENT = (
    f"my-research-mcp (mailto:{OPENALEX_EMAIL or UNPAYWALL_EMAIL})"
)
OPENCITATIONS_MAX_BYTES = 16 * 1024 * 1024
CHECK_RETRACTIONS_MAX_DOIS = 25
_UPDATE_SEVERITY = {
    "retraction": "retracted",
    "withdrawal": "retracted",
    "removal": "retracted",
    "partial_retraction": "partially_retracted",
    "expression_of_concern": "expression_of_concern",
    "correction": "corrected",
    "erratum": "corrected",
    "corrigendum": "corrected",
}
_STATUS_RANK = [
    "clean", "updated", "corrected", "expression_of_concern", "partially_retracted", "retracted",
]


class _AdapterHTTPClient:
    """requests-backed client for the adapters (adds a polite User-Agent)."""

    def get(self, url, params=None, timeout=20.0):
        return requests.get(
            url,
            params=params or {},
            timeout=timeout,
            headers={"User-Agent": ADAPTER_USER_AGENT, "Accept": "application/json"},
        )


class _OpenAlexSignal(BaseAdapter):
    """Bounded OpenAlex lookup reused for the is_retracted flag."""

    name = "openalex"


def _adapter_date(value) -> str:
    return value.date().isoformat() if value else ""


def _crossref_update_date(update: dict) -> str:
    updated = update.get("updated") or {}
    parts = (updated.get("date-parts") or [[]])[0]
    if parts and all(isinstance(p, int) for p in parts):
        return "-".join(f"{p:02d}" if i else str(p) for i, p in enumerate(parts))
    return str(updated.get("date-time") or "")[:10]


def _crossref_update_entry(update: dict, notice_doi: str, target_doi: str) -> dict:
    kind = str(update.get("type") or "").lower().replace("-", "_").replace(" ", "_")
    return {
        "type": kind or "update",
        "label": update.get("label") or "",
        "date": _crossref_update_date(update),
        "notice_doi": notice_doi,
        "target_doi": target_doi,
        "source": update.get("source") or "",
    }


def _check_one_doi(doi: str, crossref, openalex) -> dict:
    """Collect Crossref update relations and the OpenAlex retraction flag for one DOI."""
    result = {
        "doi": doi,
        "title": "",
        "crossref_type": "",
        "updated_by": [],
        "update_to": [],
        "relations": {},
        "openalex_is_retracted": None,
        "errors": [],
    }
    found = False
    seen = set()

    def add(bucket: str, entry: dict) -> None:
        key = (bucket, entry["type"], entry["notice_doi"].lower(), entry["target_doi"].lower())
        if key not in seen:
            seen.add(key)
            result[bucket].append(entry)

    # 1) The work record itself: updated-by (notices about it), update-to (it is a notice).
    try:
        message = crossref.get_json(f"{crossref.api_url}/{doi}").get("message", {})
        found = True
        result["title"] = (message.get("title") or [""])[0]
        result["crossref_type"] = message.get("type", "")
        for update in message.get("updated-by") or []:
            add("updated_by", _crossref_update_entry(update, update.get("DOI", ""), doi))
        for update in message.get("update-to") or []:
            add("update_to", _crossref_update_entry(update, doi, update.get("DOI", "")))
        result["relations"] = {
            name: [r.get("id", "") for r in rels if isinstance(r, dict)]
            for name, rels in (message.get("relation") or {}).items()
            if any(w in name for w in ("retract", "correct", "concern", "update", "replace"))
        }
    except AdapterError as e:
        result["errors"].append(f"crossref work: {e}")

    # 2) Notices that point at this DOI (catches records lacking updated-by).
    try:
        payload = crossref.get_json(
            crossref.api_url,
            params={"filter": f"updates:{doi}", "rows": 20,
                    "select": "DOI,title,update-to"},
        )
        for item in payload.get("message", {}).get("items", []):
            for update in item.get("update-to") or []:
                if str(update.get("DOI", "")).lower() == doi.lower():
                    add("updated_by", _crossref_update_entry(update, item.get("DOI", ""), doi))
    except AdapterError as e:
        result["errors"].append(f"crossref notices: {e}")

    # 3) OpenAlex is_retracted flag.
    try:
        work = openalex.get_json(
            f"{OPENALEX_API_BASE}/works/doi:{doi}",
            params=_openalex_params({"select": "id,doi,is_retracted"}),
        )
        found = True
        result["openalex_is_retracted"] = bool(work.get("is_retracted"))
    except AdapterError as e:
        result["errors"].append(f"openalex: {e}")

    status = "clean"
    for entry in result["updated_by"]:
        candidate = _UPDATE_SEVERITY.get(entry["type"], "updated")
        if _STATUS_RANK.index(candidate) > _STATUS_RANK.index(status):
            status = candidate
    if result["openalex_is_retracted"]:
        status = "retracted"
    if not found:
        status = "not_found" if all("404" in e for e in result["errors"]) else "error"
    elif status == "clean" and result["update_to"]:
        status = "is_update_notice"
    result["status"] = status
    if not result["errors"]:
        del result["errors"]
    return result


@mcp.tool()
async def search_europe_pmc(
    query: str,
    max_results: int = 10,
    open_access_only: bool = False,
    cursor: str = None,
) -> str:
    """
    Search Europe PMC (PubMed, PMC, preprints and more) for biomedical and life
    science literature, including MeSH subject headings for each record.

    Args:
        query: Europe PMC query (supports fielded syntax, e.g. "gaslighting"
               or 'TITLE:"coercive control" AND PUB_YEAR:[2015 TO 2025]').
        max_results: 1-50 results to return (default 10).
        open_access_only: Restrict to open-access full-text records.
        cursor: next_cursor value from a previous call to fetch the next page.

    Returns:
        JSON with entries including title, authors, publication date, PMID,
        PMCID, DOI, abstract, MeSH headings, and Europe PMC URL, plus a
        next_cursor for paging.
    """
    filters = {"open_access": True} if open_access_only else {}
    logger.info(f"Europe PMC search: {query}")
    try:
        page = await EuropePMCAdapter(_AdapterHTTPClient()).search(SearchRequest(
            query=query, filters=filters, cursor=cursor or None,
            page_size=_clamp(max_results, 1, ADAPTER_PAGE_MAX),
        ))
    except (AdapterError, ValueError) as e:
        return json.dumps({"error": f"Europe PMC search failed: {e}", "query": query}, indent=2)

    entries = [{
        "title": item.title,
        "authors": item.authors,
        "published": _adapter_date(item.published_at),
        "pmid": item.identifiers.get("pmid", ""),
        "pmcid": item.identifiers.get("pmcid", ""),
        "doi": item.identifiers.get("doi", ""),
        "abstract": re.sub(r"<[^>]+>", "", item.abstract_excerpt or "").strip(),
        "mesh_headings": item.extensions.get("europe_pmc", {}).get("mesh_headings", []),
        "url": item.provenance.canonical_url if item.provenance else "",
    } for item in page.items]
    return json.dumps({
        "query": query,
        "source": "Europe PMC",
        "results_count": len(entries),
        "next_cursor": page.next_cursor,
        "entries": entries,
    }, indent=2)


@mcp.tool()
async def check_retractions(dois: list[str]) -> str:
    """
    Check DOIs for retractions, corrections, expressions of concern, and other
    editorial updates. Looks each DOI up in Crossref (updated-by / update-to
    relations, including Retraction Watch data, plus notices that declare an
    update to the DOI) and reads OpenAlex's is_retracted flag.

    Args:
        dois: List of DOIs (1-25), e.g. ["10.1037/a0017838"]. "https://doi.org/"
              and "doi:" prefixes are stripped.

    Returns:
        JSON with one entry per DOI: status ("retracted", "partially_retracted",
        "expression_of_concern", "corrected", "updated", "clean",
        "is_update_notice", "not_found", or "error"), title, updated_by notices
        (type, label, date, notice DOI), update_to targets, related Crossref
        relations, and openalex_is_retracted.
    """
    if isinstance(dois, str):
        dois = [dois]
    cleaned = []
    for raw in dois or []:
        doi = _clean_doi(str(raw))
        if doi and doi not in cleaned:
            cleaned.append(doi)
    if not cleaned:
        return json.dumps({"error": "dois must contain at least one DOI"}, indent=2)
    if len(cleaned) > CHECK_RETRACTIONS_MAX_DOIS:
        return json.dumps({
            "error": f"at most {CHECK_RETRACTIONS_MAX_DOIS} DOIs per call",
            "count": len(cleaned),
        }, indent=2)

    logger.info(f"Retraction check: {len(cleaned)} DOI(s)")
    client = _AdapterHTTPClient()
    crossref = RetractionWatchAdapter(client)
    openalex = _OpenAlexSignal(client)
    results = [_check_one_doi(doi, crossref, openalex) for doi in cleaned]
    flagged = [r["doi"] for r in results
               if r["status"] in _STATUS_RANK[1:]]
    return json.dumps({
        "source": "Crossref + OpenAlex",
        "checked": len(results),
        "flagged": flagged,
        "results": results,
    }, indent=2)


def _opencitations_ids(value: str) -> dict:
    """Split an OpenCitations id string ("omid:br/1 doi:10.x pmid:2") into a dict."""
    ids = {}
    for token in str(value or "").split():
        scheme, _, ident = token.partition(":")
        if ident and scheme not in ids:
            ids[scheme] = ident
    return ids


@mcp.tool()
async def get_citations(
    doi: str, direction: str = "both", max_results: int = 50, page: int = 1
) -> str:
    """
    Get the citation graph for a DOI from OpenCitations (open COCI/Crossref,
    OpenAIRE, and other sources): works that cite it and works it cites.

    Args:
        doi: A DOI, e.g. "10.1037/a0017838" (URL/"doi:" prefixes are stripped).
        direction: "citations" (citing works), "references" (cited works), or
                   "both" (default).
        max_results: 1-50 citation links to return per direction (default 50).
        page: 1-based page number for paging past the first max_results links
              (default 1). Check citations_has_more / references_has_more.

    Returns:
        JSON with total citation/reference counts and, per direction, entries
        with the linked work's DOI, other identifiers (PMID, OpenAlex, OMID),
        citation creation date, timespan, and journal/author self-citation flags.
    """
    doi = _clean_doi(doi)
    if direction not in ("both", "citations", "references"):
        return json.dumps({"error": "direction must be one of: both, citations, references"},
                          indent=2)
    if not doi:
        return json.dumps({"error": "doi must not be empty"}, indent=2)
    if not isinstance(page, int) or page < 1:
        return json.dumps({"error": "page must be a positive integer"}, indent=2)

    logger.info(f"OpenCitations lookup ({direction}, page {page}): {doi}")
    adapter = OpenCitationsAdapter(_AdapterHTTPClient(),
                                   max_response_bytes=OPENCITATIONS_MAX_BYTES)
    page_size = _clamp(max_results, 1, ADAPTER_PAGE_MAX)
    result = {"doi": doi, "source": "OpenCitations", "page": page}
    cursor = encode_cursor(adapter.name, {"page": page}) if page > 1 else None
    wanted = ["citations", "references"] if direction == "both" else [direction]
    try:
        for kind in wanted:
            other = "citing" if kind == "citations" else "cited"
            count = adapter.get_json(
                f"{adapter.api_url}/{'citation' if kind == 'citations' else 'reference'}"
                f"-count/doi:{doi}"
            )
            found = await adapter.search(SearchRequest(
                query=doi, filters={"direction": kind}, page_size=page_size, cursor=cursor,
            ))
            entries = []
            for item in found.items:
                record = item.extensions.get("opencitations", {})
                ids = _opencitations_ids(record.get(other))
                entries.append({
                    "doi": ids.get("doi", ""),
                    "identifiers": ids,
                    "creation": record.get("creation", ""),
                    "timespan": record.get("timespan", ""),
                    "journal_self_citation": record.get("journal_sc") == "yes",
                    "author_self_citation": record.get("author_sc") == "yes",
                    "oci": record.get("oci", ""),
                })
            total = count[0].get("count") if isinstance(count, list) and count else None
            result[f"{kind}_count"] = int(total) if str(total or "").isdigit() else len(entries)
            result[kind] = entries
            result[f"{kind}_has_more"] = found.next_cursor is not None
    except (AdapterError, ValueError) as e:
        return json.dumps({"error": f"OpenCitations lookup failed: {e}", "doi": doi}, indent=2)
    return json.dumps(result, indent=2)


@mcp.tool()
async def search_clinical_trials(
    query: str,
    max_results: int = 10,
    condition: str = None,
    intervention: str = None,
    status: str = None,
    phase: str = None,
    cursor: str = None,
) -> str:
    """
    Search ClinicalTrials.gov registered studies (API v2).

    Args:
        query: Free-text search terms (e.g. "narcissism").
        max_results: 1-50 studies to return (default 10).
        condition: Optional condition/disease filter (e.g. "depression").
        intervention: Optional intervention filter (e.g. "psychotherapy").
        status: Optional overall status filter, comma-separated, e.g.
                "RECRUITING" or "COMPLETED,ACTIVE_NOT_RECRUITING".
        phase: Optional phase filter, e.g. "PHASE2" or "NA".
        cursor: next_cursor value from a previous call to fetch the next page.

    Returns:
        JSON with studies including NCT ID, title, overall status, phases,
        start date, responsible officials, brief summary, linked publications
        (PMID/citation), and ClinicalTrials.gov URL, plus a next_cursor.
    """
    filters = {}
    if condition:
        filters["conditions"] = condition
    if intervention:
        filters["interventions"] = intervention
    if status:
        filters["status"] = status.strip().upper().replace(" ", "_")
    if phase:
        filters["phase"] = phase.strip().upper().replace(" ", "")
    logger.info(f"ClinicalTrials.gov search: {query}")
    try:
        page = await ClinicalTrialsAdapter(_AdapterHTTPClient()).search(SearchRequest(
            query=query, filters=filters, cursor=cursor or None,
            page_size=_clamp(max_results, 1, ADAPTER_PAGE_MAX),
        ))
    except (AdapterError, ValueError) as e:
        return json.dumps({"error": f"ClinicalTrials.gov search failed: {e}", "query": query},
                          indent=2)

    entries = []
    for item in page.items:
        ext = item.extensions.get("clinical_trials", {})
        entries.append({
            "nct_id": item.identifiers.get("nct", ""),
            "title": item.title,
            "overall_status": ext.get("overall_status") or "",
            "phases": ext.get("phases", []),
            "start_date": _adapter_date(item.published_at),
            "officials": item.authors,
            "brief_summary": item.abstract_excerpt or "",
            "publications": [
                {"pmid": p.get("pmid", ""), "type": p.get("type", ""),
                 "citation": p.get("citation", "")}
                for p in ext.get("publications", [])
            ],
            "url": item.provenance.canonical_url if item.provenance else "",
        })
    return json.dumps({
        "query": query,
        "source": "ClinicalTrials.gov",
        "results_count": len(entries),
        "next_cursor": page.next_cursor,
        "entries": entries,
    }, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# Entrypoint
# ═══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="My Research MCP Server")
    parser.add_argument("--transport", choices=["stdio", "sse"], default="stdio")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    if args.transport == "sse":
        mcp.settings.port = args.port
        logger.info(f"Starting My Research MCP server (SSE) on port {args.port}")
        mcp.run(transport="sse")
    else:
        logger.info("Starting My Research MCP server (stdio)")
        mcp.run(transport="stdio")
