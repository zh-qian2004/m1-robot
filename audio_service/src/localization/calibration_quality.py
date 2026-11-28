"""Joint TDOA consensus and temporal support, without accuracy claims."""
from __future__ import annotations

import copy
import math

import numpy as np

SCHEMA = "m1-localization-calibration-quality/v1"
DEFAULTS = {"cluster_radius_samples": 0.6, "min_inliers": 10,
            "min_inlier_fraction": 0.85, "max_competing_cluster_ratio": 0.7,
            "min_nonoverlap_windows": 6, "min_time_bins": 3,
            "time_bin_seconds": 1.0, "min_span_seconds": 2.0}


def _consensus(values, radius):
    """Densest medoid ball, refined jointly; no transitive bridge merging."""
    if not len(values):
        return np.zeros(0, dtype=bool)
    distances = np.linalg.norm(values[:, None, :] - values[None, :, :], axis=2)
    counts = (distances <= radius).sum(axis=1)
    tied = np.flatnonzero(counts == counts.max())
    seed = min(tied, key=lambda index: float(np.minimum(distances[index], radius).sum()))
    mask = distances[seed] <= radius
    for _ in range(8):
        centre = np.median(values[mask], axis=0)
        refined = np.linalg.norm(values - centre, axis=1) <= radius
        if np.array_equal(mask, refined) or not refined.any():
            break
        mask = refined
    return mask


def _support(supports, indices, bin_seconds):
    windows = []
    sequence_windows = []
    for index in indices:
        source = supports[index] if index < len(supports) and isinstance(supports[index], dict) else {}
        start, end = source.get("start_ms"), source.get("end_ms")
        if (not isinstance(start, (int, float)) or not isinstance(end, (int, float))
                or not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start):
            continue
        windows.append((float(start), float(end), index))
        sequence, chunks = source.get("sequence"), source.get("window_chunks")
        if (isinstance(sequence, (int, float)) and math.isfinite(sequence) and int(sequence) == sequence
                and isinstance(chunks, (int, float)) and math.isfinite(chunks) and int(chunks) == chunks and chunks >= 1):
            sequence_windows.append((int(sequence - chunks + 1), int(sequence), index))
    # Sequence domains avoid +/-1ms timestamp estimation jitter claiming that
    # two truly disjoint 5-chunk windows overlap. Fall back to time conservatively.
    selected = []
    last_end = float("-inf")
    domain = sorted(sequence_windows, key=lambda item: item[1]) if len(sequence_windows) == len(windows) else sorted(windows, key=lambda item: item[1])
    discrete = len(sequence_windows) == len(windows)
    for start, end, index in domain:
        disjoint = start > last_end if discrete else start >= last_end
        if disjoint:
            selected.append(index)
            last_end = end
    merged = []
    for start, end, _ in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    centres = [(start + end) / 2 for start, end, _ in windows]
    bins = sorted({int(math.floor(centre / (bin_seconds * 1000))) for centre in centres})
    return {"timed_inlier_windows": len(windows), "nonoverlap_windows": len(selected),
            "nonoverlap_basis": "source_chunk_sequence" if discrete else "estimated_capture_time",
            "nonoverlap_indices": selected,
            "covered_seconds": sum(end - start for start, end in merged) / 1000,
            "centre_span_seconds": (max(centres) - min(centres)) / 1000 if centres else 0.0,
            "time_bin_count": len(bins), "time_bins": bins, "time_bin_seconds": bin_seconds,
            "intervals_ms": merged[:16], "intervals_omitted": max(0, len(merged) - 16)}


def evaluate_calibration(vectors, supports=None, config=None):
    limits = {**DEFAULTS, **(config or {})}
    radius = float(limits["cluster_radius_samples"])
    if not 0.05 <= radius <= 3:
        raise ValueError("cluster radius must be between 0.05 and 3 samples")
    for key in ("min_inliers", "min_nonoverlap_windows", "min_time_bins"):
        if not isinstance(limits[key], int) or limits[key] < 1:
            raise ValueError(key + " must be a positive integer")
    if not .6 <= float(limits["min_inlier_fraction"]) <= 1:
        raise ValueError("min_inlier_fraction must be between 0.6 and 1")
    if not 0 < float(limits["max_competing_cluster_ratio"]) <= 1:
        raise ValueError("max_competing_cluster_ratio must be in (0, 1]")
    if not 0 < float(limits["time_bin_seconds"]) <= 10 or not 0 <= float(limits["min_span_seconds"]) <= 20:
        raise ValueError("time support limits are invalid")
    values = np.asarray(vectors, dtype=float)
    if values.size == 0:
        values = np.empty((0, 3))
    if values.ndim != 2 or values.shape[1] != 3 or len(values) > 1024:
        raise ValueError("calibration requires at most 1024 three-pair TDOA vectors")
    finite = np.all(np.isfinite(values), axis=1)
    valid_indices = np.flatnonzero(finite)
    finite_values = values[finite]
    mask = _consensus(finite_values, radius)
    inliers = valid_indices[mask]
    inlier_set = set(inliers)
    outliers = np.array([index for index in range(len(values)) if index not in inlier_set], dtype=int)
    competitor = int(_consensus(finite_values[~mask], radius).sum()) if (~mask).any() else 0
    median = np.median(values[inliers], axis=0) if len(inliers) else None
    mad = np.median(abs(values[inliers] - median), axis=0) if len(inliers) else None
    temporal = _support(supports or [], inliers.tolist(), float(limits["time_bin_seconds"]))
    ratio = len(inliers) / len(values) if len(values) else 0
    reasons = []
    if competitor and competitor >= max(1, len(inliers)) * float(limits["max_competing_cluster_ratio"]):
        reasons.append("ambiguous_clusters")
    if len(inliers) < limits["min_inliers"]:
        reasons.append("insufficient_inliers")
    if ratio < limits["min_inlier_fraction"]:
        reasons.append("too_many_outliers")
    if temporal["timed_inlier_windows"] != len(inliers):
        reasons.append("missing_time_support")
    if temporal["nonoverlap_windows"] < limits["min_nonoverlap_windows"]:
        reasons.append("insufficient_nonoverlap_windows")
    if temporal["time_bin_count"] < limits["min_time_bins"]:
        reasons.append("insufficient_time_bins")
    if temporal["centre_span_seconds"] < limits["min_span_seconds"]:
        reasons.append("insufficient_time_span")
    return {"schema": SCHEMA, "quality": "supported" if not reasons else "limited",
            "accepted": not reasons, "reasons": reasons,
            "input_population": "signal_gate_accepted_windows",
            "total_samples": len(values), "finite_samples": int(finite.sum()),
            "inlier_samples": len(inliers), "outlier_samples": len(outliers),
            "inlier_fraction": ratio, "outlier_fraction": 1-ratio if len(values) else 0,
            "competing_cluster_samples": competitor, "limits": limits,
            "median_delays_samples": median.tolist() if median is not None else None,
            "tdoa_mad_samples": mad.tolist() if mad is not None else None,
            "inlier_indices": inliers.tolist(), "outlier_indices": outliers.tolist(),
            "support": temporal,
            "statistical_limit": "Nonoverlapping windows are support evidence, not guaranteed independent trials or an accuracy estimate."}


def template_quality(report):
    result = copy.deepcopy(report)
    for key in ("inlier_indices", "outlier_indices"):
        result.pop(key, None)
    result["support"].pop("nonoverlap_indices", None)
    return result


def assess_model_quality(model):
    if (model or {}).get("mode") == "empirical_cross_spectrum":
        evidence = copy.deepcopy(model.get("development_evidence")) if isinstance(model.get("development_evidence"), dict) else None
        supported = bool(evidence and evidence.get("predictions", 0) >= 48
                         and evidence.get("exact_rate", 0) >= 0.75)
        return {"quality": "supported" if supported else "limited",
                "mode": "empirical_cross_spectrum", "development_evidence": evidence,
                "accuracy_verified": bool(model.get("accuracy_verified") is True),
                "note": "Time-block development evidence is not an independent real-world accuracy test."}
    if (model or {}).get("mode") == "geometry_2d":
        fit = copy.deepcopy(model.get("fit")) if isinstance(model.get("fit"), dict) else None
        supported = bool(fit and isinstance(fit.get("directions_used"), int)
                         and fit["directions_used"] >= 8)
        return {"quality": "supported" if supported else "limited",
                "mode": "geometry_2d", "fit": fit, "accuracy_verified": False,
                "note": "Fit support is not an independent held-out direction accuracy test."}
    templates = (model or {}).get("templates", [])
    entries = []
    for template in templates:
        evidence = template.get("sample_quality")
        supported = (isinstance(evidence, dict) and evidence.get("schema") == SCHEMA
                     and evidence.get("accepted") is True)
        entries.append({"label": template.get("label"), "quality": "supported" if supported else "limited",
                        "accepted_frames": template.get("accepted_frames"),
                        "reason": None if supported else "no_joint_cluster_and_temporal_support_evidence",
                        "sample_quality": copy.deepcopy(evidence) if isinstance(evidence, dict) else None})
    return {"quality": "supported" if len(entries) >= 3 and all(x["quality"] == "supported" for x in entries) else "limited",
            "templates": entries, "accuracy_verified": False,
            "note": "Existing templates remain usable; metadata-only acceptance is not a held-out direction accuracy test."}
