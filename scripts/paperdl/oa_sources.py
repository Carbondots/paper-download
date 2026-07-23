from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Mapping
from urllib.parse import quote, urlencode

from .net import safe_get, validate_public_http_url
from .util import normalize_doi


def _json_get(session, url: str, timeout: float) -> Dict[str, Any]:
    response = safe_get(session, url, timeout=timeout, headers={"Accept": "application/json"}, max_bytes=4 * 1024 * 1024)
    if response.status_code != 200:
        return {}
    try:
        return json.loads(response.content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _candidate(url: str, source: str, landing_url: str = "", license_value: str = "") -> Dict[str, str]:
    return {"url": url, "source": source, "landing_url": landing_url, "license": license_value}


def crossref_candidates(session, doi: str, timeout: float) -> List[Dict[str, str]]:
    data = _json_get(session, "https://api.crossref.org/works/%s" % quote(doi, safe=""), timeout)
    message = data.get("message", {}) if isinstance(data, dict) else {}
    result = []
    for item in message.get("link", []) if isinstance(message, dict) else []:
        if not isinstance(item, dict):
            continue
        candidate_url = str(item.get("URL") or "")
        content_type = str(item.get("content-type") or "").lower()
        if candidate_url and ("pdf" in content_type or ".pdf" in candidate_url.lower()):
            result.append(_candidate(candidate_url, "crossref", str(message.get("URL") or "")))
    return result


def openalex_candidates(session, doi: str, timeout: float, api_key: str) -> List[Dict[str, str]]:
    if not api_key:
        return []
    url = "https://api.openalex.org/works/%s?%s" % (quote("https://doi.org/" + doi, safe=""), urlencode({"api_key": api_key}))
    data = _json_get(session, url, timeout)
    locations = []
    for key in ("best_oa_location", "primary_location"):
        if isinstance(data.get(key), dict):
            locations.append(data[key])
    locations.extend(item for item in data.get("locations", []) if isinstance(item, dict))
    result = []
    for item in locations:
        if not item.get("is_oa"):
            continue
        pdf_url = str(item.get("pdf_url") or "")
        if pdf_url:
            result.append(_candidate(pdf_url, "openalex", str(item.get("landing_page_url") or ""), str(item.get("license") or "")))
    return result


def unpaywall_candidates(session, doi: str, timeout: float, email: str) -> List[Dict[str, str]]:
    if not email:
        return []
    url = "https://api.unpaywall.org/v2/%s?%s" % (quote(doi, safe=""), urlencode({"email": email}))
    data = _json_get(session, url, timeout)
    locations = []
    if isinstance(data.get("best_oa_location"), dict):
        locations.append(data["best_oa_location"])
    locations.extend(item for item in data.get("oa_locations", []) if isinstance(item, dict))
    result = []
    for item in locations:
        pdf_url = str(item.get("url_for_pdf") or "")
        if pdf_url:
            result.append(_candidate(pdf_url, "unpaywall", str(item.get("url_for_landing_page") or ""), str(item.get("license") or "")))
    return result


def europe_pmc_candidates(session, doi: str, timeout: float) -> List[Dict[str, str]]:
    query = 'DOI:"%s"' % doi
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?%s" % urlencode({"query": query, "format": "json", "resultType": "core", "pageSize": 5})
    data = _json_get(session, url, timeout)
    results = data.get("resultList", {}).get("result", []) if isinstance(data, dict) else []
    candidates = []
    for result in results:
        if normalize_doi(result.get("doi")) != doi:
            continue
        full_text = result.get("fullTextUrlList", {}).get("fullTextUrl", []) if isinstance(result, dict) else []
        for item in full_text:
            if not isinstance(item, dict):
                continue
            document_style = str(item.get("documentStyle") or "").lower()
            candidate_url = str(item.get("url") or "")
            if candidate_url and (document_style == "pdf" or ".pdf" in candidate_url.lower()):
                candidates.append(_candidate(candidate_url, "europe_pmc", "", str(item.get("availability") or "")))
    return candidates


def discover_oa_candidates(session, doi: str, config: Mapping[str, Any]) -> List[Dict[str, str]]:
    settings = config.get("oa_sources", {})
    if not settings.get("enabled", True):
        return []
    timeout = min(float(config.get("download", {}).get("timeout_seconds", 45)), 30.0)
    providers = []
    if settings.get("crossref", True):
        providers.append(lambda: crossref_candidates(session, doi, timeout))
    if settings.get("europe_pmc", True):
        providers.append(lambda: europe_pmc_candidates(session, doi, timeout))
    # Environment variable names are fixed so an untrusted workspace config
    # cannot select an unrelated secret and exfiltrate it to an external API.
    openalex_key = os.environ.get("OPENALEX_API_KEY", "")
    if settings.get("openalex", True) and openalex_key:
        providers.append(lambda: openalex_candidates(session, doi, timeout, openalex_key))
    unpaywall_email = os.environ.get("UNPAYWALL_EMAIL", "")
    if settings.get("unpaywall", True) and unpaywall_email:
        providers.append(lambda: unpaywall_candidates(session, doi, timeout, unpaywall_email))
    candidates = []
    for provider in providers:
        try:
            candidates.extend(provider())
        except Exception:
            continue
    deduped = []
    seen = set()
    for candidate in candidates:
        url = candidate.get("url", "")
        try:
            validate_public_http_url(url)
        except ValueError:
            continue
        if url not in seen:
            seen.add(url)
            deduped.append(candidate)
    return deduped
