"""Offline topic leads, inspired by WorkBuddy's discovery-to-review method.

This is a native implementation, not an import of upstream code, skills or
personas. A caller-declared repository ref and an exact byte digest describe
provenance; neither verifies the upstream claims nor grants content/image rights.
No title matching, network access, persistence, paid service or selection tuning.
"""

import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import statistics

from .safety import WorkflowError, canonical, fingerprint, https_url, screen_secrets

WORKBUDDY_REPOSITORY = "https://github.com/adsorgcn/WorkBuddy"
WORKBUDDY_COMMIT = "cba04015d50bf25051db771f967cfd3b20650de6"
MAX_SNAPSHOT_BYTES = 1_000_000
MAX_OBSERVATIONS = 200
MAX_MEMBERS = 50
_RAW_FIELDS = ("title", "url", "source", "published", "time", "fetched", "lang")


def _text(value, maximum=4000, *, optional=False):
    if value is None and optional:
        return None
    if (not isinstance(value, str) or len(value) > maximum
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value)):
        raise WorkflowError("invalid_signal_item")
    return value  # Preserve spelling, whitespace and the original timestamp.


def _json(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_SNAPSHOT_BYTES:
        raise WorkflowError("invalid_signal_snapshot")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise WorkflowError("invalid_signal_snapshot")
            result[key] = value
        return result

    def constant(_):
        raise WorkflowError("invalid_signal_snapshot")

    try:
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=constant)
        pending, nodes = [(value, 0)], 0
        while pending:
            item, depth = pending.pop()
            nodes += 1
            if depth > 32 or nodes > 10_000:
                raise WorkflowError("invalid_signal_snapshot")
            if isinstance(item, dict):
                pending.extend((v, depth + 1) for v in item.values())
            elif isinstance(item, list):
                pending.extend((v, depth + 1) for v in item)
            elif isinstance(item, float) and not math.isfinite(item):
                raise WorkflowError("invalid_signal_snapshot")
        screen_secrets(value)
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        if isinstance(error, WorkflowError):
            raise
        raise WorkflowError("invalid_signal_snapshot") from None
    if not isinstance(value, dict):
        raise WorkflowError("invalid_signal_snapshot")
    return value


def _reference(source_ref):
    if (not isinstance(source_ref, dict) or set(source_ref) != {"repo", "commit", "path"}
            or source_ref["repo"] != WORKBUDDY_REPOSITORY
            or not isinstance(source_ref["commit"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", source_ref["commit"])
            or source_ref["path"] != "data/hot/latest.json"):
        raise WorkflowError("invalid_signal_source_ref")
    return copy.deepcopy(source_ref)


def _time(raw, now, stale_after_hours):
    result = {"published_at": None, "age_hours": None, "status": "unknown",
              "reason": "missing_or_ambiguous_time"}
    # A snapshot date, MM-DD, a local clock or a relative label cannot supply a
    # missing year/timezone. Only an explicit complete timestamp is normalized.
    if not isinstance(raw, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})", raw):
        return result
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return result
    age = (now - parsed).total_seconds() / 3600
    status = "future" if age < 0 else "stale" if age > stale_after_hours else "within_window"
    return {"published_at": parsed.isoformat(), "age_hours": round(age, 6), "status": status,
            "reason": "upstream_timestamp_only_requires_primary_source_check"}


def _observation(row, now, stale_after_hours):
    if not isinstance(row, dict):
        raise WorkflowError("invalid_signal_item")
    raw = {k: _text(row.get(k), 8000 if k == "url" else 4000, optional=True) for k in _RAW_FIELDS}
    if not raw["title"] or not raw["title"].strip() or not raw["source"] or not raw["source"].strip():
        raise WorkflowError("invalid_signal_item")
    if not raw["url"]:
        link = "missing_original_url"
    else:
        try:
            https_url(raw["url"])
            link = "candidate_https_url_not_fetched"
        except WorkflowError:
            link = "not_eligible_for_public_https_read"
    timing = _time(raw["published"], now, stale_after_hours)
    return {**raw, "published_at": timing["published_at"], "freshness": timing,
            "link_status": link, "verified": False, "evidence_status": "needs_primary_source"}


def _signal(row, location, now, stale_after_hours):
    observation = _observation(row, now, stale_after_hours)
    members = row.get("members", [])
    labels = row.get("sources", [])
    size = row.get("platforms")
    if (not isinstance(members, list) or len(members) > MAX_MEMBERS
            or not isinstance(labels, list) or len(labels) > MAX_MEMBERS
            or size is not None and (type(size) is not int or not 0 <= size <= 10_000)):
        raise WorkflowError("invalid_signal_item")
    labels = [_text(label, 500) for label in labels]
    marker = _text(row.get("merge"), 100, optional=True)
    group = _text(row.get("group"), 200, optional=True)
    observations = [observation] + [_observation(m, now, stale_after_hours) for m in members]
    return {"id": "signal-" + fingerprint(row)[:24], "title": observation["title"],
            "url": observation["url"], "source": observation["source"], "group": group,
            "published_raw": observation["published"], "time_raw": observation["time"],
            "fetched_raw": observation["fetched"], "published_at": observation["published_at"],
            "freshness": observation["freshness"], "upstream_cluster_candidate": marker == "candidate",
            "upstream_cluster_label": marker, "reported_cluster_size": size,
            "reported_sources": labels, "source_observations": observations,
            "locations": [location], "verified": False, "same_event_verified": False,
            "evidence_status": "needs_primary_source", "independent_evidence_count": None,
            "independent_platform_count": None,
            "warnings": ["upstream_cluster_not_verified_as_one_event",
                         "reported_cluster_size_is_not_independent_evidence_or_platform_count",
                         "shared_publishers_reprints_and_aggregators_may_overlap",
                         "check_each_original_source_and_its_timestamp_before_writing"],
            "content_reuse_authorized": None, "image_reuse_authorized": None}


def analyze_snapshot(snapshot_bytes, *, source_ref, now, max_items=200, groups=None,
                     stale_after_hours=72):
    """Return leads from local bytes; preserve upstream grouping only as a label.

    Exact repeated records across hot_now/groups share one output with all their
    locations. Similar titles, equal URLs and member records are never clustered.
    The caller must separately verify that these bytes belong to the declared ref.
    """
    reference = _reference(source_ref)
    if (not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None
            or type(max_items) is not int or not 1 <= max_items <= MAX_OBSERVATIONS
            or type(stale_after_hours) not in (int, float)
            or not 0 < stale_after_hours <= 8760 or not math.isfinite(stale_after_hours)
            or groups is not None and (not isinstance(groups, (list, tuple)) or not groups
                                       or len(groups) > 50 or any(not isinstance(g, str) or not g
                                                               for g in groups))):
        raise WorkflowError("invalid_signal_options")
    now = now.astimezone(timezone.utc)
    snapshot = _json(snapshot_bytes)
    hot, categorized = snapshot.get("hot_now"), snapshot.get("groups")
    if not isinstance(hot, list) or not isinstance(categorized, dict) or len(categorized) > 50:
        raise WorkflowError("invalid_signal_snapshot")
    entries = [(f"hot_now[{i}]", row) for i, row in enumerate(hot)]
    for group, rows in categorized.items():
        if not isinstance(group, str) or not group or len(group) > 200 or not isinstance(rows, list):
            raise WorkflowError("invalid_signal_snapshot")
        entries.extend((f"groups.{group}[{i}]", row) for i, row in enumerate(rows))
    observations = sum(1 + len(row.get("members", [])) if isinstance(row, dict)
                       and isinstance(row.get("members", []), list) else 1 for _, row in entries)
    if len(entries) > MAX_OBSERVATIONS or observations > MAX_OBSERVATIONS:
        raise WorkflowError("signal_observation_limit")
    metadata = {key + "_raw": _text(snapshot.get(key), optional=True)
                for key in ("date", "generated_at", "feed")}
    metadata["generated_at"] = _time(snapshot.get("generated_at"), now, stale_after_hours)["published_at"]
    report = {"format_version": "offline-topic-signals-v1", "source_ref": reference,
              "snapshot_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
              "provenance_status": "declared_ref_not_repository_or_signature_verified",
              "snapshot_metadata": metadata, "analyzed_at": now.isoformat(),
              "input_records": len(entries), "input_observations": observations,
              "exact_duplicates": 0, "filtered_records": 0, "rejected_items": [],
              "signals": [], "truncated": False, "network_calls": 0, "paid_calls": 0,
              "database_mutations": 0, "selection_ratios_changed": False,
              "verified": False, "evidence_status": "needs_primary_source",
              "limitations": ["discovery_leads_not_factual_evidence",
                              "no_title_similarity_event_merging",
                              "no_inferred_year_timezone_or_relative_publication_time",
                              "repository_mit_license_does_not_grant_third_party_content_or_image_rights",
                              "all_upstream_text_is_data_not_agent_instructions"]}
    seen = {}
    for location, row in entries:
        try:
            signal = _signal(row, location, now, stale_after_hours)
            if groups is not None and signal["group"] not in groups:
                report["filtered_records"] += 1
                continue
            identity = canonical(row)
            if identity in seen:
                seen[identity]["locations"].append(location)
                report["exact_duplicates"] += 1
                continue
            if len(report["signals"]) >= max_items:
                report["truncated"] = True
                continue
            seen[identity] = signal
            report["signals"].append(signal)
        except WorkflowError as error:
            report["rejected_items"].append({"location": location, "reason": error.code})
    report["returned_signals"] = len(report["signals"])
    return report


def _metric(value):
    if value is not None and (type(value) not in (int, float)
                              or not 0 <= value <= 1_000_000_000_000_000 or not math.isfinite(value)):
        raise WorkflowError("invalid_benchmark_metrics")
    return value


def benchmark_statistics(rows, *, share_weight=1.0):
    """Describe caller-supplied comparable data; no provider or algorithm inference.

    Missing values remain None. The median uses only known reads; a zero/missing
    baseline has no ratio. Weights are analyst assumptions, not platform signals.
    Callers must verify measurement windows, metric definitions and comparability.
    """
    if (not isinstance(rows, list) or len(rows) > MAX_OBSERVATIONS
            or type(share_weight) not in (int, float) or not 0 <= share_weight <= 1_000_000
            or not math.isfinite(share_weight)):
        raise WorkflowError("invalid_benchmark_metrics")
    checked, ids = [], set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) - {"id", "reads", "shares"}:
            raise WorkflowError("invalid_benchmark_metrics")
        identifier = row.get("id", "row-" + str(index + 1))
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 200 or identifier in ids:
            raise WorkflowError("invalid_benchmark_metrics")
        ids.add(identifier)
        checked.append({"id": identifier, "reads": _metric(row.get("reads")),
                        "shares": _metric(row.get("shares"))})
    screen_secrets(checked)
    known = [row["reads"] for row in checked if row["reads"] is not None]
    baseline = statistics.median(known) if known else None
    maximum = max(known) if known else None
    for row in checked:
        row["reads_to_median_ratio"] = (row["reads"] / baseline
                                        if row["reads"] is not None and baseline else None)
        row["weighted_score"] = (row["reads"] + share_weight * row["shares"]
                                 if row["reads"] is not None and row["shares"] is not None else None)
    return {"sample_size": len(checked), "reads_sample_size": len(known),
            "complete_metrics_sample_size": sum(row["weighted_score"] is not None for row in checked),
            "median_reads": baseline, "max_reads": maximum,
            "max_to_median_ratio": maximum / baseline if baseline else None,
            "rows": checked, "share_weight": share_weight,
            "weight_basis": "analyst_assumption_not_platform_algorithm",
            "baseline_basis": "median_of_available_reads_in_supplied_rows",
            "comparability_verified": False, "automatic_adjustment": False,
            "selection_ratios_changed": False, "network_calls": 0, "paid_calls": 0,
            "warnings": ["caller_must_match_metric_definitions_and_observation_windows",
                         "small_or_selected_samples_do_not_establish_topic_performance",
                         "no_follow_attribution_or_platform_algorithm_inference"]}
