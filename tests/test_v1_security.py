"""Regression tests for the critical v1 security and data-loss fixes."""

import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

import server


def _response(status=200, text="", headers=None, chunks=(), payload=None):
    resp = MagicMock(status_code=status, text=text, headers=headers or {})
    resp.iter_content.return_value = chunks
    resp.json.return_value = payload
    return resp


@pytest.fixture(autouse=True)
def private_temp(tmp_path_factory, monkeypatch):
    """Keep index copies, and their cleanup, out of the real temp folder."""
    folder = tmp_path_factory.mktemp("private-tmp")
    monkeypatch.setenv("TMPDIR", str(folder))
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setattr(server, "_index_copy_dir", None)
    monkeypatch.setattr(server, "_index_copy", None)
    return folder


# ── SQL tools and the file system ────────────────────────────────────────


@pytest.fixture
def datasets(tmp_path, monkeypatch):
    root = tmp_path / "datasets"
    root.mkdir()
    (root / "ok.csv").write_text("a\n1\n")
    (tmp_path / "outside.csv").write_text("a\nprivate-value\n")
    monkeypatch.setattr(server, "DUCKDB_DATASETS_DIR", str(root))
    return tmp_path


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT content FROM read_text('{outside}')",
        "SELECT * FROM glob('{parent}/*')",
        "SELECT * FROM read_csv(['{outside}'])",
        "SELECT * FROM '{outside}'",
        "SELECT * FROM read_text('{root}/../outside.csv')",
    ],
)
def test_dataset_query_cannot_read_outside_the_datasets_folder(datasets, sql):
    outside = datasets / "outside.csv"
    query = sql.format(outside=outside, parent=datasets, root=datasets / "datasets")
    out = server.dataset_query(query)
    assert "error" in json.loads(out)
    assert "private-value" not in out


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('ok.csv')",
        "SELECT * FROM read_csv_auto('{root}/ok.csv')",
        "SELECT * FROM '{root}/ok.csv'",
    ],
)
def test_dataset_query_still_reads_datasets(datasets, sql):
    out = json.loads(server.dataset_query(sql.format(root=(datasets / "datasets").resolve())))
    assert out["rows"] == [{"a": 1}]


def test_listed_datasets_can_be_queried_through_a_symlinked_folder(datasets, monkeypatch):
    link = datasets / "link"
    link.symlink_to(datasets / "datasets", target_is_directory=True)
    monkeypatch.setattr(server, "DUCKDB_DATASETS_DIR", str(link))
    files = json.loads(server.list_datasets())["files"]
    path = next(f["path"] for f in files if f["ext"] == ".csv")
    out = json.loads(server.dataset_query(f"SELECT * FROM read_csv_auto('{path}')"))
    assert out["rows"] == [{"a": 1}]


@pytest.fixture
def paper_db(datasets, monkeypatch):
    chunk = {"page_start": 1, "page_end": 1, "chunk_index": 0, "heading": ""}
    for name in ("index.db", "other.db"):
        index = server.PaperIndex(str(datasets / name))
        index.upsert_paper(
            {"arxiv_id": "1", "title": f"title in {name}"},
            [{**chunk, "content": "text\x00é"}],
            "paper.pdf",
            1,
            "hash",
        )
    monkeypatch.setattr(server, "DEFAULT_DB_PATH", str(datasets / "index.db"))
    return datasets


@pytest.mark.parametrize("lost", ["copy", "folder"])
def test_analytics_sql_rebuilds_a_copy_the_system_deleted(paper_db, lost):
    sql = "SELECT count(*) AS n FROM papers_db.papers"
    assert json.loads(server.analytics_sql(sql))["rows"] == [{"n": 1}]
    copy = server._index_copy[1]
    copy.unlink()
    if lost == "folder":
        copy.parent.rmdir()
    assert json.loads(server.analytics_sql(sql))["rows"] == [{"n": 1}]


def test_analytics_sql_still_reads_the_paper_index(paper_db):
    out = json.loads(
        server.analytics_sql(
            "SELECT p.title, p.total_pages, c.content FROM papers_db.papers p "
            "JOIN papers_db.chunks c USING (arxiv_id) WHERE p.title ILIKE '%index%'"
        )
    )
    assert out["rows"] == [{"title": "title in index.db", "total_pages": 1, "content": "text\x00é"}]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('{dir}/outside.csv')",
        "SELECT content FROM read_text('{dir}/outside.csv')",
    ],
)
def test_analytics_sql_cannot_read_other_files(paper_db, sql):
    out = server.analytics_sql(sql.format(dir=paper_db))
    assert "error" in json.loads(out)
    assert "private-value" not in out


@pytest.mark.parametrize("tool", ["analytics_sql", "dataset_query"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM sqlite_scan('{dir}/other.db', 'papers')",
        "SELECT * FROM query('SELECT * FROM sqlite_scan(''{dir}/other.db'', ''papers'')')",
    ],
)
def test_sql_tools_cannot_open_another_database(paper_db, tool, sql):
    out = getattr(server, tool)(sql.format(dir=paper_db))
    assert "error" in json.loads(out)
    assert "title in other.db" not in out


def _count_conversions(monkeypatch):
    calls = []
    real = server._copy_paper_index

    def counted(con, db_path):
        calls.append(db_path)
        real(con, db_path)

    monkeypatch.setattr(server, "_copy_paper_index", counted)
    return calls


def _titles():
    out = json.loads(server.analytics_sql("SELECT title FROM papers_db.papers ORDER BY arxiv_id"))
    return [row["title"] for row in out["rows"]]


def test_analytics_sql_converts_the_index_only_when_it_changes(paper_db, monkeypatch):
    calls = _count_conversions(monkeypatch)
    writer = server.PaperIndex(server.DEFAULT_DB_PATH)
    assert _titles() == _titles() == ["title in index.db"]
    assert len(calls) == 1
    writer.upsert_paper({"arxiv_id": "2", "title": "new"}, [], "new.pdf", 1, "hash2")
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: _titles(), range(16)))
    assert results == [["title in index.db", "new"]] * 16
    assert len(calls) == 2
    assert len(list(Path(server._index_copy_dir.name).iterdir())) == 1


def test_the_index_copy_is_removed_at_exit(paper_db):
    script = (
        "import sys, server; server.DEFAULT_DB_PATH = sys.argv[1]; "
        "server.analytics_sql('SELECT * FROM papers_db.papers'); print(server._index_copy[1])"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, server.DEFAULT_DB_PATH],
        cwd=Path(server.__file__).parent,
        capture_output=True,
        text=True,
        check=True,
    )
    copy = Path(done.stdout.strip().splitlines()[-1])
    assert copy.suffix == ".duckdb"
    assert not copy.parent.exists()


def test_a_missing_paper_index_is_named_in_the_error(tmp_path, monkeypatch):
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(server, "DEFAULT_DB_PATH", str(missing))
    error = json.loads(server.analytics_sql("SELECT COUNT(*) FROM papers_db.papers"))["error"]
    assert f"No paper index at {missing}" in error
    assert "ARXIV_DB_PATH" in error
    assert not missing.exists()


def test_a_killed_servers_index_copy_is_removed_by_the_next(paper_db, private_temp):
    script = (
        "import sys, time, server; server.DEFAULT_DB_PATH = sys.argv[1]; "
        "server.analytics_sql('SELECT 1'); print(server._index_copy[1], flush=True); "
        "time.sleep(600)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, server.DEFAULT_DB_PATH],
        cwd=Path(server.__file__).parent,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            # Importing the server can print warnings first.
            line = next(line for line in child.stdout if line.strip().endswith(".duckdb"))
            left_behind = Path(line.strip()).parent
        finally:
            child.kill()
    assert left_behind.parent == private_temp
    assert left_behind.is_dir()

    dead = f"research-mcp-index-{child.pid}-"
    target = private_temp / "not-ours"
    target.mkdir()
    (private_temp / f"{dead}linklink").symlink_to(target)
    (private_temp / f"{dead}filefile").write_text("")
    kept = [
        target,
        private_temp / f"{dead}linklink",
        private_temp / f"{dead}filefile",
        private_temp / f"research-mcp-index-{os.getpid()}-livelive",
        private_temp / f"{dead}longer-name",
        private_temp / f"research-mcp-{child.pid}-abcdefgh",
    ]
    for folder in kept[3:]:
        folder.mkdir()

    assert "error" not in json.loads(server.analytics_sql("SELECT 1"))
    assert not left_behind.exists()
    assert [path for path in kept if not path.exists()] == []


def test_another_users_folder_is_left_alone(private_temp, monkeypatch):
    with subprocess.Popen([sys.executable, "-c", ""]) as child:
        pass
    folder = private_temp / f"research-mcp-index-{child.pid}-abcdefgh"
    folder.mkdir()
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    server._remove_dead_index_copies()
    assert folder.is_dir()


# ── fetch_cloud_doc_page ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080\\.docs.aws.amazon.com/",
        "https://127.0.0.1:8080\\.docs.aws.amazon.com/",
        "http://docs.aws.amazon.com/IAM/",
        "https://user@docs.aws.amazon.com/",
        "https://docs.aws.amazon.com/a b",
    ],
)
@patch("server.requests.get")
def test_fetch_cloud_doc_page_rejects_url(mock_get, url):
    assert "error" in json.loads(server.fetch_cloud_doc_page(url))
    mock_get.assert_not_called()


@patch("server.requests.get")
def test_fetch_cloud_doc_page_does_not_follow_a_redirect_off_the_list(mock_get):
    mock_get.return_value = _response(302, headers={"Location": "http://192.168.0.1/x"})
    out = json.loads(server.fetch_cloud_doc_page("https://docs.aws.amazon.com/a"))
    assert out["error"].startswith("Redirect target must be https and on one of: ")
    assert out["redirect_url"] == "http://192.168.0.1/x"
    assert mock_get.call_count == 1
    assert mock_get.call_args.kwargs["allow_redirects"] is False


@patch("server.requests.get")
def test_fetch_cloud_doc_page_follows_a_redirect_on_the_list(mock_get):
    mock_get.side_effect = [
        _response(301, headers={"Location": "/b"}),
        _response(200, text="<p>Body</p>"),
    ]
    out = json.loads(server.fetch_cloud_doc_page("https://docs.aws.amazon.com/a"))
    assert out["text"] == "Body"
    assert mock_get.call_args.args[0] == "https://docs.aws.amazon.com/b"


@pytest.mark.parametrize("headers", [{}, {"Location": ""}])
@patch("server.requests.get")
def test_fetch_cloud_doc_page_names_a_redirect_without_a_target(mock_get, headers):
    mock_get.return_value = _response(302, headers=headers)
    out = json.loads(server.fetch_cloud_doc_page("https://docs.aws.amazon.com/a"))
    assert out["error"] == "HTTP 302 with no Location header"
    assert mock_get.call_count == 1


@patch("server.requests.get")
def test_fetch_cloud_doc_page_stops_a_redirect_loop(mock_get):
    mock_get.return_value = _response(302, headers={"Location": "/a"})
    out = json.loads(server.fetch_cloud_doc_page("https://docs.aws.amazon.com/a"))
    assert out["error"] == "Too many redirects"
    assert mock_get.call_count == 6


# ── API keys in error text ───────────────────────────────────────────────

FAKE_KEY = "fake key/+value"


def _refused(url, params=None, **kwargs):
    """Fail the way requests does, naming the full URL in the message."""
    prepared = requests.Request("GET", url, params=params).prepare()
    raise requests.ConnectionError(f"Max retries exceeded with url: {prepared.url}")


def test_search_gcp_docs_error_has_no_key(monkeypatch):
    monkeypatch.setattr(server, "GOOGLE_DEVKNOWLEDGE_API_KEY", FAKE_KEY)
    with patch("server.requests.get", side_effect=_refused) as mock_get:
        out = server.search_gcp_docs("iam")
    assert "fake" not in out
    assert mock_get.call_args.kwargs["headers"] == {"X-goog-api-key": FAKE_KEY}


@pytest.mark.parametrize("key", ["fake-key\n", "fake\n-key"])
def test_a_key_refused_as_a_header_is_not_in_the_error(monkeypatch, key):
    def refuse(url, headers=None, **kwargs):
        value = headers["X-goog-api-key"].encode()
        raise ValueError(f"Invalid header value {value!r}")

    monkeypatch.setattr(server, "GOOGLE_DEVKNOWLEDGE_API_KEY", key)
    with patch("server.requests.get", side_effect=refuse):
        out = json.loads(server.search_gcp_docs("iam"))
    assert "Invalid header value" in out["error"]
    assert "fake" not in out["error"]


def test_keys_are_read_without_a_trailing_newline():
    names = (
        "GOOGLE_DEVKNOWLEDGE_API_KEY",
        "SERPAPI_API_KEY",
        "BRAVE_SEARCH_API_KEY",
        "CORE_API_KEY",
        "GITHUB_TOKEN",
    )
    code = f"import server; print([getattr(server, n) for n in {names}])"
    run = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(server.__file__).parent,
        env={**os.environ, **dict.fromkeys(names, "fake-key\n")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.splitlines()[-1] == str(["fake-key"] * len(names))


@pytest.mark.parametrize(
    ("provider", "variable"),
    [("serpapi", "SERPAPI_API_KEY"), ("google", "GOOGLE_DEVKNOWLEDGE_API_KEY")],
)
def test_search_iam_docs_error_has_no_key(monkeypatch, provider, variable):
    monkeypatch.setattr(server, "IAM_DOCS_SEARCH_PROVIDER", provider)
    monkeypatch.setattr(server, "GOOGLE_PSE_CX", "cx")
    monkeypatch.setattr(server, variable, FAKE_KEY)
    with patch("server.requests.get", side_effect=_refused):
        out = server.search_iam_docs("oauth")
    assert "error" in json.loads(out)
    assert "fake" not in out


def _rejected(body):
    """An HTTP error reply whose body echoes what was sent."""
    resp = _response(400, text=body)
    resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    return resp


# The second body puts the key across the point where the text is cut off.
@pytest.mark.parametrize("padding", [0, 495])
def test_search_gcp_docs_http_error_has_no_key(monkeypatch, padding):
    monkeypatch.setattr(server, "GOOGLE_DEVKNOWLEDGE_API_KEY", FAKE_KEY)
    with patch("server.requests.get", return_value=_rejected("x" * padding + FAKE_KEY)):
        out = json.loads(server.search_gcp_docs("iam"))
    assert "HTTP 400" in out["error"]
    assert "fake" not in out["body"]


@pytest.mark.parametrize("padding", [0, 195])
def test_search_iam_docs_http_error_has_no_key(monkeypatch, padding):
    monkeypatch.setattr(server, "IAM_DOCS_SEARCH_PROVIDER", "serpapi")
    monkeypatch.setattr(server, "SERPAPI_API_KEY", FAKE_KEY)
    with patch("server.requests.get", return_value=_rejected("x" * padding + FAKE_KEY)):
        out = json.loads(server.search_iam_docs("oauth"))
    assert "HTTP 400" in out["details"]
    assert "fake" not in out["details"]


# ── CORE key and PDF downloads ───────────────────────────────────────────


def _download_core(tmp_path, monkeypatch, url, chunks=(b"%PDF-1.7\n",)):
    monkeypatch.setattr(server, "CORE_API_KEY", "fake-core-key")
    monkeypatch.setattr(server, "_core_rate_limit", lambda: None)
    record = _response(payload={"id": 1, "downloadUrl": url})
    with patch("server.requests.get", side_effect=[record, _response(chunks=chunks)]) as get:
        out = json.loads(
            server.download_core_paper("1", auto_index=False, download_dir=str(tmp_path))
        )
    return out, get.call_args.kwargs["headers"]


@pytest.mark.parametrize(
    "url",
    [
        "http://repository.example.edu/p.pdf",
        "https://repository.example.edu/p.pdf",
        "http://core.ac.uk/download/1.pdf",
        "https://core.ac.uk.example.edu/p.pdf",
        "https://repository.example.edu\\@core.ac.uk/p.pdf",
    ],
)
def test_core_key_is_not_sent_elsewhere(tmp_path, monkeypatch, url):
    _, headers = _download_core(tmp_path, monkeypatch, url)
    assert "Authorization" not in headers


def test_core_key_is_still_sent_to_core(tmp_path, monkeypatch):
    out, headers = _download_core(tmp_path, monkeypatch, "https://core.ac.uk/download/1.pdf")
    assert out["status"] == "downloaded"
    assert headers["Authorization"] == "Bearer fake-core-key"


def _dropped():
    yield b"%PDF-1.7\n"
    raise requests.ConnectionError("connection lost")


@pytest.mark.parametrize("chunks", [(), (b"<html>Landing page</html>",), _dropped()])
def test_bad_download_keeps_the_earlier_pdf(tmp_path, monkeypatch, chunks):
    earlier = tmp_path / "core_1.pdf"
    earlier.write_bytes(b"%PDF-earlier")
    out, _ = _download_core(tmp_path, monkeypatch, "https://core.ac.uk/1.pdf", chunks)
    assert "error" in out
    assert earlier.read_bytes() == b"%PDF-earlier"
    assert list(tmp_path.iterdir()) == [earlier]


def test_download_paper_keeps_the_earlier_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_rate_limit", lambda: None)
    earlier = tmp_path / "2301.12345.pdf"
    earlier.write_bytes(b"%PDF-earlier")
    feed = _response(text='<feed xmlns="http://www.w3.org/2005/Atom"></feed>')
    with patch("server.requests.get", side_effect=[feed, _response(chunks=())]):
        with pytest.raises(ValueError):
            server.download_paper("2301.12345", auto_index=False, download_dir=str(tmp_path))
    assert earlier.read_bytes() == b"%PDF-earlier"


def test_download_by_doi_keeps_the_earlier_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "UNPAYWALL_EMAIL", "someone@real.invalid")
    monkeypatch.setattr(server, "_ss_rate_limit", lambda: None)
    earlier = tmp_path / "doi_10.1_x.pdf"
    earlier.write_bytes(b"%PDF-earlier")

    def fake_get(url, **kwargs):
        if url.startswith(server.UNPAYWALL_API_BASE):
            return _response(payload={"best_oa_location": {"url": "https://pub.invalid/x"}})
        if url == "https://pub.invalid/x":
            return _response(chunks=(b"<html>Landing page</html>",))
        return _response(404)

    with patch("server.requests.get", side_effect=fake_get):
        out = json.loads(
            server.download_paper_by_doi("10.1/x", auto_index=False, download_dir=str(tmp_path))
        )
    assert "error" in out
    assert earlier.read_bytes() == b"%PDF-earlier"


# ── fetch_github_readme ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "repo",
    [
        "owner/private/contents/config.yml?x=",
        "../user/repos?visibility=private&x=",
        "owner/..",
        "owner/name?ref=x",
        "owner/name\n",
    ],
)
@patch("server.requests.get")
def test_fetch_github_readme_rejects_other_api_paths(mock_get, repo):
    assert "error" in json.loads(server.fetch_github_readme(repo))
    mock_get.assert_not_called()


@patch("server.requests.get")
def test_fetch_github_readme_still_accepts_a_repo_name(mock_get):
    mock_get.return_value = _response(text="Readme")
    assert json.loads(server.fetch_github_readme("pytorch/vision.v2_x-y"))["text"] == "Readme"
