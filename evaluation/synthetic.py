"""
A synthetic ArcGIS server for the evaluation: fixed records for every layer,
answered the way the live service answers listings, counts and metadata.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from dates_and_coverage import PHOENIX
from evaluation.where_eval import matches
from run_municipal_agent import (
    ArcGISCountRequest,
    ArcGISMetadataRequest,
    ArcGISQueryRequest,
    BaseMunicipalTool,
    BuildingPermitsTool,
    GeneralOffensesTool,
    StreetClosuresTool,
    TransportResponse,
)

DATA_DIR = Path(__file__).resolve().parent / "data"
DATE_FIELDS = ("OccurrenceDatetime", "StartDate", "EndDate")
# Date-only fields that the live layer stores as midnight UTC of the day.
CALENDAR_DATE_FIELDS = ("IssuedDateDtm", "AppliedDateDtm")
DEFAULT_LAST_EDIT = "2026-12-15T08:30"


def epoch_ms(phoenix_text: str) -> int:
    """'2026-12-16' or '2026-12-16T08:30' in Phoenix time, as ArcGIS epoch milliseconds."""
    return int(datetime.fromisoformat(phoenix_text).replace(tzinfo=PHOENIX).timestamp() * 1000)


def utc_calendar_epoch_ms(day_text: str) -> int:
    """'2026-12-16' as midnight UTC in epoch milliseconds, as a date-only ArcGIS field stores it."""
    return int(datetime.fromisoformat(day_text).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _stored_value(field: str, value: Any) -> Any:
    if not value:
        return value
    if field in DATE_FIELDS:
        return epoch_ms(value)
    if field in CALENDAR_DATE_FIELDS:
        return utc_calendar_epoch_ms(value)
    return value


def load_records(name: str) -> List[Dict[str, Any]]:
    rows = json.loads((DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))["records"]
    return [{k: _stored_value(k, v) for k, v in row.items()} for row in rows]


RECORDS: Dict[str, List[Dict[str, Any]]] = {
    GeneralOffensesTool.name: load_records("offenses"),
    StreetClosuresTool.name: load_records("closures"),
    BuildingPermitsTool.name: load_records("permits"),
}
ID_FIELDS = {tool.name: tool.record_id_field for tool in (GeneralOffensesTool, StreetClosuresTool, BuildingPermitsTool)}


def layer_metadata(profile: Optional[Mapping[str, Any]] = None) -> TransportResponse:
    """
    Layer metadata for one case. The default profile has an edit time and no
    time extent, like the live Tempe layers. A profile may set "time_extent"
    [first_day, last_day] or "status" (an HTTP failure).
    """
    profile = profile or {}
    if profile.get("status"):
        return TransportResponse(status_code=profile["status"], payload=None)
    metadata: Dict[str, Any] = {"editingInfo": {"dataLastEditDate": epoch_ms(DEFAULT_LAST_EDIT)}}
    if profile.get("time_extent"):
        first, last = profile["time_extent"]
        metadata["timeInfo"] = {"timeExtent": [epoch_ms(first), epoch_ms(last)]}
    return TransportResponse(status_code=200, payload=metadata)


class SyntheticArcGISTransport:
    """An ArcGISTransport over the synthetic records; it never touches the network."""

    def __init__(
        self,
        tools: List[BaseMunicipalTool],
        metadata_profile: Optional[Mapping[str, Any]] = None,
        records: Optional[Mapping[str, List[Dict[str, Any]]]] = None,
    ) -> None:
        """records, keyed by tool name, replaces that layer's evaluation records (for focused tests)."""
        layers = {**RECORDS, **(records or {})}
        self._records_by_endpoint = {tool.endpoint: layers[tool.name] for tool in tools}
        self._metadata_profile = metadata_profile

    def send(self, request: Any, timeout: float) -> TransportResponse:
        if isinstance(request, ArcGISMetadataRequest):
            return layer_metadata(self._metadata_profile)
        records = [r for r in self._records_by_endpoint[request.endpoint] if matches(request.where, r)]
        if isinstance(request, ArcGISCountRequest):
            return TransportResponse(status_code=200, payload={"count": len(records)})
        if isinstance(request, ArcGISQueryRequest):
            rows = _sorted(records, request.order_by_fields)[: request.result_record_count]
            features = [{"attributes": {f: row.get(f) for f in request.out_fields}} for row in rows]
            return TransportResponse(status_code=200, payload={"features": features})
        raise TypeError(f"unsupported request {type(request).__name__}")


def _sorted(records: List[Dict[str, Any]], order_by_fields: tuple) -> List[Dict[str, Any]]:
    rows = list(records)
    # Sort by the last key first so earlier keys take precedence; NULLs sort last.
    for item in reversed(order_by_fields):
        field, _, direction = item.partition(" ")
        descending = direction.upper() == "DESC"
        present = [r for r in rows if r.get(field) is not None]
        missing = [r for r in rows if r.get(field) is None]
        rows = sorted(present, key=lambda r: r[field], reverse=descending) + missing
    return rows
