from __future__ import annotations

import csv
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from .publishers import detect_publisher
from .util import normalize_doi, normalize_header, normalize_space, redact_text, redact_url, target_pdf_name, utc_now


DOI_HEADERS = ("doi", "di", "digitalobjectidentifier", "文献doi", "数字对象标识符")
TITLE_HEADERS = ("title", "articletitle", "documenttitle", "ti", "题目", "标题", "篇名")
JOURNAL_HEADERS = ("journal", "sourcetitle", "publicationname", "so", "期刊", "来源出版物")
URL_HEADERS = ("url", "articleurl", "sourceurl", "link", "链接", "网址")
ID_HEADERS = ("id", "recordid", "ut", "wosid", "序号", "编号")
FINAL_SEQUENCE_HEADERS = ("最终序号", "finalsequence", "final_sequence", "finalid", "final_id")
DIRECT_PDF_HEADERS = ("directpdfurl", "pdfurl", "pdf_url", "knownpdfurl", "直接pdf链接", "pdf链接")
INPUT_KIND_HEADERS = ("inputkind", "inputtype", "kind", "type", "输入类型")
QUERY_HEADERS = ("query", "searchquery", "topic", "检索式", "主题")
MAX_INPUT_BYTES = 100 * 1024 * 1024
MAX_INPUT_ROWS = 500000
INPUT_KINDS = {"table", "doi", "title", "topic", "pdf_url"}


def _decode_text(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _read_delimited(path: Path) -> List[Dict[str, Any]]:
    text = _decode_text(path)
    lines = text.splitlines()
    if not lines:
        return []
    if path.suffix.lower() in (".txt", ".list") and "\t" not in text and "," not in lines[0]:
        return [{"DOI": line.strip()} for line in text.splitlines() if line.strip()]
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel_tab if path.suffix.lower() == ".tsv" else csv.excel
    reader = csv.DictReader(text.splitlines(), dialect=dialect)
    if not reader.fieldnames:
        return []
    return [dict(row) for row in reader]


def _read_xlsx(path: Path) -> List[Dict[str, Any]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("XLSX input requires openpyxl; use scripts/paper_download_launcher.py for automatic isolated setup") from exc
    workbook = load_workbook(str(path), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        iterator = sheet.iter_rows(values_only=True)
        try:
            headers = [normalize_space(value) for value in next(iterator)]
        except StopIteration:
            return []
        rows = []
        for row_number, values in enumerate(iterator, start=1):
            if row_number > MAX_INPUT_ROWS:
                raise ValueError("Input exceeds the maximum of %s data rows" % MAX_INPUT_ROWS)
            rows.append({headers[index]: value for index, value in enumerate(values) if index < len(headers)})
        return rows
    finally:
        workbook.close()


def read_input_rows(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(str(path))
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("Input file exceeds the %s-byte safety limit" % MAX_INPUT_BYTES)
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        return _read_xlsx(path)
    if path.suffix.lower() in (".csv", ".tsv", ".txt", ".list"):
        rows = _read_delimited(path)
        if len(rows) > MAX_INPUT_ROWS:
            raise ValueError("Input exceeds the maximum of %s data rows" % MAX_INPUT_ROWS)
        return rows
    raise ValueError("Supported input formats: .csv, .tsv, .txt, .list, .xlsx, .xlsm")


def _column_map(row: Mapping[str, Any]) -> Dict[str, str]:
    return {normalize_header(key): key for key in row.keys()}


def _value(row: Mapping[str, Any], candidates: Sequence[str]) -> str:
    columns = _column_map(row)
    for candidate in candidates:
        key = columns.get(normalize_header(candidate))
        if key is not None:
            return normalize_space(row.get(key, ""))
    return ""


def safe_direct_pdf_url(value: object) -> str:
    """Return a persistable public PDF locator or an empty string.

    Signed/query-bearing URLs must not enter the transferable manifest. URL
    fragments are harmless client hints and are discarded. Signed locators
    may still be used transiently from authenticated DOM evidence, but are
    deliberately rejected by this persistent PDF-only intake path.
    """
    raw = normalize_space(value)
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if (
            parts.scheme.lower() not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
        ):
            return ""
        scheme = parts.scheme.lower()
        hostname = (parts.hostname or "").lower()
        if ":" in hostname and not hostname.startswith("["):
            hostname = "[%s]" % hostname
        port = parts.port
        if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
            hostname = "%s:%s" % (hostname, port)
        return redact_url(urlunsplit((scheme, hostname, parts.path or "/", "", "")))
    except ValueError:
        return ""


def direct_pdf_record_key(value: object) -> str:
    normalized = safe_direct_pdf_url(value)
    if not normalized:
        return ""
    return "urlsha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def build_manifest_records(rows: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    accepted: List[Dict[str, str]] = []
    rejected: List[Dict[str, str]] = []
    seen = set()
    seen_direct_urls = set()
    for source_index, raw in enumerate(rows, start=2):
        raw_doi = _value(raw, DOI_HEADERS)
        if not raw_doi and len(raw) == 1:
            only_value = normalize_space(next(iter(raw.values())))
            if only_value.lower().startswith(("http://", "https://")) and not normalize_doi(only_value):
                raw_direct_pdf_url = only_value
            else:
                raw_doi = only_value
                raw_direct_pdf_url = ""
        else:
            raw_direct_pdf_url = _value(raw, DIRECT_PDF_HEADERS)
        doi = normalize_doi(raw_doi)
        if not doi and not raw_direct_pdf_url and raw_doi.lower().startswith(("http://", "https://")):
            raw_direct_pdf_url = raw_doi
            raw_doi = ""
        direct_pdf_url = safe_direct_pdf_url(raw_direct_pdf_url)
        if raw_direct_pdf_url and not direct_pdf_url:
            rejected.append(
                {
                    "source_row": str(source_index),
                    "raw_doi": redact_text(raw_doi or raw_direct_pdf_url),
                    "reason": "unsafe_or_query_bearing_direct_pdf_url",
                }
            )
            if not doi:
                continue
        if not doi and not direct_pdf_url:
            rejected.append({"source_row": str(source_index), "raw_doi": redact_text(raw_doi), "reason": "missing_or_invalid_doi"})
            continue
        record_key = doi or direct_pdf_record_key(direct_pdf_url)
        if record_key in seen:
            rejected.append(
                {
                    "source_row": str(source_index),
                    "raw_doi": redact_text(raw_doi or direct_pdf_url),
                    "reason": "duplicate_doi" if doi else "duplicate_pdf_url",
                }
            )
            continue
        direct_key = direct_pdf_record_key(direct_pdf_url)
        if direct_key and direct_key in seen_direct_urls:
            if doi:
                rejected.append(
                    {
                        "source_row": str(source_index),
                        "raw_doi": redact_text(direct_pdf_url),
                        "reason": "direct_pdf_url_identity_conflict_auxiliary_dropped",
                    }
                )
                direct_pdf_url = ""
            else:
                rejected.append(
                    {
                        "source_row": str(source_index),
                        "raw_doi": redact_text(direct_pdf_url),
                        "reason": "duplicate_pdf_url",
                    }
                )
                continue
        seen.add(record_key)
        if direct_pdf_url:
            seen_direct_urls.add(direct_pdf_record_key(direct_pdf_url))
        title = _value(raw, TITLE_HEADERS)
        journal = _value(raw, JOURNAL_HEADERS)
        source_url = redact_url(_value(raw, URL_HEADERS))
        source_id = _value(raw, ID_HEADERS)
        final_sequence = _value(raw, FINAL_SEQUENCE_HEADERS) or str(source_index)
        input_kind = normalize_space(_value(raw, INPUT_KIND_HEADERS)).lower().replace("-", "_")
        if input_kind not in INPUT_KINDS:
            input_kind = "doi" if doi else "pdf_url"
        query = redact_text(_value(raw, QUERY_HEADERS))
        if not source_url and direct_pdf_url:
            source_url = direct_pdf_url
        record_id = "pd_" + hashlib.sha1(record_key.encode("utf-8")).hexdigest()[:12]
        accepted.append(
            {
                "record_key": record_key,
                "record_id": record_id,
                "source_id": source_id,
                "source_row": str(source_index),
                "input_kind": input_kind,
                "query": query,
                "doi": doi,
                "title": title,
                "journal": journal,
                "publisher": detect_publisher(doi=doi, url=source_url or direct_pdf_url, journal=journal),
                "source_url": source_url,
                "article_url": source_url,
                "pdf_url": "",
                "direct_pdf_url": direct_pdf_url,
                "target_pdf": target_pdf_name(final_sequence, title, doi or record_key),
                "resolved_pdf_path": "",
                "pdf_sha256": "",
                "pdf_size": "",
                "status": "pending",
                "state_detail": "",
                "attempts_fast": "0",
                "attempts_browser": "0",
                "last_error": "",
                "updated_at": utc_now(),
            }
        )
    return accepted, rejected
