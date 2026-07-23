from __future__ import annotations

import html
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .input_table import direct_pdf_record_key, safe_direct_pdf_url
from .util import normalize_doi, normalize_space, redact_text


CROSSREF_WORKS_URL = "https://api.crossref.org/works"
MAX_INLINE_REQUESTS = 10000
ROW_FIELDS = (
    "DOI",
    "Title",
    "Journal",
    "URL",
    "ID",
    "Input Kind",
    "Query",
    "Direct PDF URL",
)


def _as_values(values: Optional[Iterable[Any]]) -> Tuple[Any, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        return (values,)
    return tuple(values)


def _normalized_title(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _first_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return normalize_space(value)


def _empty_row(input_kind: str, query: str) -> Dict[str, str]:
    row = {field: "" for field in ROW_FIELDS}
    row["Input Kind"] = input_kind
    row["Query"] = query
    return row


def _crossref_row(item: Mapping[str, Any], input_kind: str, query: str) -> Dict[str, str]:
    row = _empty_row(input_kind, query)
    row.update(
        {
            "DOI": normalize_doi(item.get("DOI") or item.get("doi")),
            "Title": _first_text(item.get("title")),
            "Journal": _first_text(item.get("container-title")),
            "URL": normalize_space(item.get("URL") or item.get("url")),
            "ID": normalize_space(item.get("id")),
        }
    )
    return row


def _url_identity(value: Any) -> Tuple[str, str]:
    raw = normalize_space(value)
    canonical = safe_direct_pdf_url(raw)
    return (canonical, canonical) if canonical else ("", "")


def _crossref_items(session: Any, params: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    response = session.get(CROSSREF_WORKS_URL, params=dict(params), timeout=30)
    status_code = int(getattr(response, "status_code", 200))
    if status_code != 200:
        raise RuntimeError("Crossref returned HTTP %s" % status_code)
    payload = response.json()
    if not isinstance(payload, Mapping):
        raise ValueError("Crossref response is not an object")
    message = payload.get("message")
    if not isinstance(message, Mapping):
        raise ValueError("Crossref response has no message object")
    items = message.get("items", [])
    if not isinstance(items, list):
        raise ValueError("Crossref response items are not a list")
    return [item for item in items if isinstance(item, Mapping)]


def _default_session() -> Any:
    try:
        import requests
    except ImportError as exc:
        raise RuntimeError("Metadata lookup requires requests") from exc
    return requests.Session()


def resolve_intake_rows(
    dois: Sequence[Any] = (),
    titles: Sequence[Any] = (),
    topics: Sequence[Any] = (),
    pdf_urls: Sequence[Any] = (),
    topic_count: int = 10,
    session: Any = None,
) -> Dict[str, Any]:
    """Resolve heterogeneous intake values into table-compatible paper rows.

    The function performs no file or browser operations. DOI inputs use the
    downloader's canonical DOI normalizer. Exact titles and bounded topics use
    Crossref through an injectable requests-compatible session. PMID is
    intentionally not accepted because this module does not implement a PMID
    resolver.
    """

    if isinstance(topic_count, bool) or not isinstance(topic_count, int):
        raise ValueError("topic_count must be an integer between 1 and 100")
    if topic_count < 1 or topic_count > 100:
        raise ValueError("topic_count must be between 1 and 100")

    doi_values = _as_values(dois)
    title_values = _as_values(titles)
    topic_values = _as_values(topics)
    pdf_url_values = _as_values(pdf_urls)
    if sum(len(values) for values in (doi_values, title_values, topic_values, pdf_url_values)) > MAX_INLINE_REQUESTS:
        raise ValueError("Inline intake exceeds the maximum of %s requests; use a table" % MAX_INLINE_REQUESTS)

    rows: List[Dict[str, str]] = []
    rejected: List[Dict[str, str]] = []
    request_links: List[Dict[str, Any]] = []
    record_indexes: Dict[str, int] = {}

    def reject(input_kind: str, query: Any, reason: str, detail: str = "") -> None:
        rejected.append(
            {
                "Input Kind": input_kind,
                "Query": redact_text(normalize_space(query)),
                "reason": reason,
                "detail": detail,
            }
        )

    def add_row(row: Dict[str, str], record_key: str) -> None:
        duplicate = record_key in record_indexes
        if duplicate:
            row_index = record_indexes[record_key]
        else:
            row_index = len(rows)
            record_indexes[record_key] = row_index
            rows.append(row)
        request_links.append(
            {
                "Input Kind": row["Input Kind"],
                "Query": row["Query"],
                "record_key": record_key,
                "row_index": row_index,
                "duplicate": duplicate,
            }
        )

    for raw_doi in doi_values:
        query = normalize_space(raw_doi)
        doi = normalize_doi(query)
        if not doi:
            reject("doi", query, "missing_or_invalid_doi")
            continue
        row = _empty_row("doi", query)
        row["Query"] = doi
        row["DOI"] = doi
        add_row(row, doi)

    metadata_session = session
    if (title_values or topic_values) and metadata_session is None:
        metadata_session = _default_session()

    for raw_title in title_values:
        query = normalize_space(raw_title)
        normalized_query = _normalized_title(query)
        if not normalized_query:
            reject("title", query, "missing_title")
            continue
        try:
            items = _crossref_items(
                metadata_session,
                {"query.title": query, "rows": 5},
            )
        except Exception as exc:
            reject("title", query, "metadata_lookup_failed", type(exc).__name__)
            continue
        exact = [
            item
            for item in items
            if _normalized_title(_first_text(item.get("title"))) == normalized_query
        ]
        by_doi: Dict[str, Mapping[str, Any]] = {}
        for item in exact:
            doi = normalize_doi(item.get("DOI") or item.get("doi"))
            if doi and doi not in by_doi:
                by_doi[doi] = item
        if not exact:
            reject("title", query, "title_exact_match_not_found")
            continue
        if not by_doi:
            reject("title", query, "title_exact_match_missing_doi")
            continue
        if len(by_doi) != 1:
            reject("title", query, "title_exact_match_ambiguous")
            continue
        doi, item = next(iter(by_doi.items()))
        row = _crossref_row(item, "title", query)
        row["DOI"] = doi
        add_row(row, doi)

    for raw_topic in topic_values:
        query = normalize_space(raw_topic)
        if not query:
            reject("topic", query, "missing_topic")
            continue
        try:
            items = _crossref_items(
                metadata_session,
                {"query.bibliographic": query, "rows": topic_count},
            )
        except Exception as exc:
            reject("topic", query, "metadata_lookup_failed", type(exc).__name__)
            continue
        linked_dois = set()
        for item in items[:topic_count]:
            row = _crossref_row(item, "topic", query)
            doi = row["DOI"]
            if not doi or doi in linked_dois:
                continue
            linked_dois.add(doi)
            add_row(row, doi)
        if not linked_dois:
            reject("topic", query, "topic_no_valid_doi_results")

    for raw_url in pdf_url_values:
        query, canonical = _url_identity(raw_url)
        if not canonical:
            reject("pdf_url", raw_url, "missing_or_invalid_pdf_url")
            continue
        row = _empty_row("pdf_url", query)
        row["Query"] = query
        row["Direct PDF URL"] = canonical
        add_row(row, direct_pdf_record_key(canonical))

    return {
        "rows": rows,
        "rejected": rejected,
        "request_links": request_links,
        "summary": {
            "rows": len(rows),
            "rejected": len(rejected),
            "request_links": len(request_links),
        },
    }
