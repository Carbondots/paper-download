from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, Iterable, List, Mapping


def _parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _percentile(values: Iterable[int], ratio: float) -> int:
    ordered = sorted(max(0, int(value)) for value in values)
    if not ordered:
        return 0
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return ordered[index]


def build_throughput_report(event_path: Path, recent_hours: int = 24) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    cutoff = now.timestamp() - max(1, int(recent_hours)) * 3600
    events: List[Mapping[str, Any]] = []
    if event_path.is_file():
        with event_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except (TypeError, ValueError):
                    continue
                observed = _parse_time(item.get("time")) if isinstance(item, Mapping) else None
                if observed is not None and observed.timestamp() >= cutoff:
                    events.append(item)
    counts = Counter(str(item.get("event", "unknown")) for item in events)
    stage_values: Dict[str, List[int]] = defaultdict(list)
    for item in events:
        if item.get("event") != "playwright_stage_timing":
            continue
        try:
            stage_values[str(item.get("stage", "unknown"))].append(int(item.get("elapsed_ms", 0)))
        except (TypeError, ValueError):
            continue
    stages = {
        stage: {
            "count": len(values),
            "median_ms": int(median(values)) if values else 0,
            "p95_ms": _percentile(values, 0.95),
            "max_ms": max(values) if values else 0,
        }
        for stage, values in sorted(stage_values.items())
    }
    downloaded = counts.get("downloaded", 0)
    return {
        "schema_version": 1,
        "generated_at": now.isoformat(),
        "window_hours": max(1, int(recent_hours)),
        "event_count": len(events),
        "downloaded_events": downloaded,
        "estimated_downloads_per_day": round(downloaded * 24 / max(1, int(recent_hours)), 2),
        "event_counts": dict(sorted(counts.items())),
        "stage_timings": stages,
    }
