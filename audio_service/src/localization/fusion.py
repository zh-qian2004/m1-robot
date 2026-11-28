"""Experimental equal-weight low-band geometry and frozen fingerprint scoring.

This scorer combines evidence; it does not certify accuracy or accept a frame.
Activity, clipping, margin and temporal gates remain the caller's responsibility.
The fingerprint's 1-degree grid is sampled on the fixed 3-degree geometry grid.
Pair scores, delays and nuisance elevation describe only the geometry component.
"""
from __future__ import annotations

import hashlib
import json

import numpy as np

from .fingerprint import FingerprintModel
from .srp_phat import SrpPhatModel


SCHEMA = "m1-localization-geometry-fingerprint-fusion/v1"
POLICY_TAG = "equal_low_geometry_fingerprint_v1"


def _frozen_json(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return json.loads(encoded), hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must contain finite JSON data") from None


class GeometryFingerprintFusionModel(SrpPhatModel):
    """Fixed experimental scorer with the SrpPhatModel score interface.

    ``geometry`` must explicitly select high_hz=2100, use low_hz=400,
    azimuth_step_deg=3 and frequency_consistency=off (the latter three may
    use those defaults). No bands or other input parameters are rewritten.
    ``fingerprint`` must be a valid, activated frozen fingerprint JSON object.

    score = 0.5 * low_geometry + 0.5 * (2 * fingerprint - 1).
    This score is in [-1,1], is not a probability, and has not been calibrated
    against independent acceptance data. Geometry support remains mandatory.
    """

    policy_tag = POLICY_TAG

    def __init__(self, geometry, fingerprint):
        geometry, _ = _frozen_json(geometry, "fusion geometry")
        fingerprint, fingerprint_hash = _frozen_json(fingerprint, "fusion fingerprint")
        if geometry.get("low_hz", 400) != 400 or geometry.get("high_hz", 3800) != 2100:
            raise ValueError("fusion geometry must use 400-2100 Hz explicitly")
        if geometry.get("azimuth_step_deg", 3) != 3:
            raise ValueError("fusion geometry must use a 3-degree azimuth grid")
        if geometry.get("frequency_consistency", "off") != "off":
            raise ValueError("fusion geometry frequency_consistency must be off")
        super().__init__(geometry)
        self.geometry_model_sha256 = self.model_sha256
        self.fingerprint = FingerprintModel(fingerprint, require_activation=True)
        self.fingerprint_model_sha256 = fingerprint_hash
        indices = np.searchsorted(self.fingerprint.search_angles, self.search_angles)
        if (np.any(indices >= len(self.fingerprint.search_angles))
                or not np.array_equal(self.fingerprint.search_angles[indices], self.search_angles)):
            raise ValueError("fusion component azimuth grids do not align")
        self._fingerprint_indices = indices
        # The combined identity binds full JSON, including provenance/evidence,
        # and the scoring policy. It cannot be mistaken for either component.
        self.value, self.model_sha256 = _frozen_json({
            "schema": SCHEMA, "geometry": self.value, "fingerprint": fingerprint,
            "policy": {"tag": POLICY_TAG, "geometry_weight": .5,
                       "fingerprint_weight": .5, "fingerprint_scale": 2,
                       "fingerprint_offset": -1, "score_is_probability": False},
        }, "fusion model")
        self.geometry_version = "geometry-fingerprint-fusion-v1:" + self.model_sha256[:16]

    def score(self, power, cross, noise_power, *, nfft, sample_rate,
              peak_separation_deg=25.0, details_for_best_only=False):
        # A joint winner need not be the geometry winner. Request all existing
        # geometry diagnostics once, then select by the JOINT score. No scorer
        # or steering cache is reconstructed during repeated score calls.
        geometry, details = super().score(power, cross, noise_power, nfft=nfft,
            sample_rate=sample_rate, peak_separation_deg=peak_separation_deg,
            details_for_best_only=False)
        fingerprint, _ = self.fingerprint.score(power, cross, noise_power,
            nfft=nfft, sample_rate=sample_rate, continuous=True)
        fingerprint = np.asarray(fingerprint)[self._fingerprint_indices]
        supported = np.isfinite(geometry) & np.isfinite(fingerprint)
        scores = np.full(geometry.shape, -np.inf)
        scores[supported] = .5*geometry[supported] + .5*(2*fingerprint[supported]-1)
        # Invalid observations cannot turn unsupported component scores into
        # finite joint scores or NaNs. The caller rejects an all-infinite array.
        supported &= np.isfinite(scores)
        scores[~supported] = -np.inf
        indices = ([int(np.argmax(scores))] if details_for_best_only and np.any(supported)
                   else ([] if details_for_best_only else range(len(scores))))
        result = [None] * len(scores)
        for index in indices:
            result[index] = {
                **details[index], "score_source": "geometry_fingerprint_fusion",
                "component_diagnostics": "low_frequency_geometry_only",
                "fusion_policy": POLICY_TAG,
                "fusion_geometry_score": float(geometry[index]) if np.isfinite(geometry[index]) else None,
                "fusion_fingerprint_score": float(fingerprint[index]) if np.isfinite(fingerprint[index]) else None,
                "fusion_score": float(scores[index]) if supported[index] else None,
            }
        return scores, result
