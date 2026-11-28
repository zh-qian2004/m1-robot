"""A bounded memory of measured sound directions, distinct from live validity."""
from __future__ import annotations

import copy
import hashlib
import math
import threading
import time


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class RecentObservation:
    def __init__(self, max_age_ms=3000, *, clock=time.monotonic, wall_clock=time.time):
        if not _finite(max_age_ms) or not 0 <= max_age_ms <= 10000:
            raise ValueError('recent observation max age must be between 0 and 10000 ms')
        self.max_age_ms = float(max_age_ms)
        self.clock, self.wall_clock = clock, wall_clock
        self._lock = threading.RLock()
        self._value = None
        self._captured_mono = None
        self._watermark_mono = None
        self._reason = 'no_measurement'

    def invalidate(self, reason='invalidated', *, captured_mono=None):
        with self._lock:
            barrier = captured_mono if _finite(captured_mono) else self.clock()
            self._watermark_mono = max(self._watermark_mono, barrier) if self._watermark_mono is not None else barrier
            self._value = self._captured_mono = None
            self._reason = str(reason)

    def update(self, result, captured_mono, observed_at=None):
        """Only a new valid measurement can refresh the memory's timestamp.

        An independently qualified, conflicting candidate revokes an older
        direction while that new candidate waits for temporal confirmation.
        Invalid/quiet frames and reads never prolong the stored measurement.
        """
        if self.max_age_ms == 0 or not isinstance(result, dict) or not _finite(captured_mono):
            return False
        now = self.clock()
        if captured_mono > now + .001:
            return False
        with self._lock:
            if self._watermark_mono is not None and captured_mono <= self._watermark_mono:
                return False
            self._watermark_mono = float(captured_mono)
            if result.get('valid') is not True:
                if (self._value and result.get('candidate_accepted') is True
                        and result.get('candidate_label') is not None
                        and result['candidate_label'] != self._value['label']):
                    self.invalidate('direction_change_pending', captured_mono=captured_mono)
                return False
            if (not _finite(result.get('azimuth_deg')) or result.get('warmup') is True
                    or result.get('calibrated') is False
                    or (now - captured_mono)*1000 > self.max_age_ms):
                return False
            if not _finite(observed_at):
                observed_at = self.wall_clock() - max(0, now - captured_mono)
            analysis_window = result.get('analysis_window')
            if not isinstance(analysis_window, dict):
                analysis_window = None
            observation_key = '|'.join((
                str(result.get('processing_version') or ''),
                str(result.get('noise_profile_id') or ''),
                f'{float(captured_mono):.9f}',
                f'{float(result["azimuth_deg"]):.6f}',
            ))
            self._value = {
                'observation_id': 'sound:'+hashlib.sha256(observation_key.encode('utf-8')).hexdigest()[:24],
                'captured_mono': float(captured_mono),
                'label': result.get('label'), 'azimuth_deg': float(result['azimuth_deg']),
                'elevation_deg': result.get('elevation_deg') if _finite(result.get('elevation_deg')) else None,
                'frame': result.get('frame', 'mic_array'), 'source': result.get('source'),
                'noise_profile_id': result.get('noise_profile_id'),
                'processing_version': result.get('processing_version'),
                'estimator_version': result.get('estimator_version'),
                'quality_score': result.get('quality_score') if _finite(result.get('quality_score')) else None,
                'quality_is_probability': False, 'observed_at': float(observed_at),
                'analysis_window_ms': result.get('analysis_window_ms'),
                'calibrated_scope': result.get('calibrated_scope'),
                'resolution_deg': result.get('resolution_deg') if _finite(result.get('resolution_deg')) else None,
                'sector_deg': result.get('sector_deg') if _finite(result.get('sector_deg')) else None,
                'sector_resolution_deg': (result.get('sector_resolution_deg')
                    if _finite(result.get('sector_resolution_deg')) else None),
                'angular_uncertainty_deg': (result.get('angular_uncertainty_deg')
                    if _finite(result.get('angular_uncertainty_deg')) else None),
                'score_peak_width_deg': (result.get('score_peak_width_deg')
                    if _finite(result.get('score_peak_width_deg')) else None),
                'uncertainty_calibrated': result.get('uncertainty_calibrated') is True,
                'uncertainty_kind': result.get('uncertainty_kind'),
                'continuous_estimate': result.get('continuous_estimate') is True,
                'fingerprint_margin': (result.get('fingerprint_margin')
                    if _finite(result.get('fingerprint_margin')) else None),
            }
            if analysis_window is not None:
                self._value['analysis_window'] = copy.deepcopy(analysis_window)
            self._captured_mono = float(captured_mono)
            self._reason = None
            return True

    def snapshot(self, *, capture_online=True, calibrated=True, profile_id=None,
                 processing_version=None):
        with self._lock:
            # A hardware/model interruption revokes the memory itself. It is
            # not only a display mask that could reveal the old angle on recovery.
            if not calibrated:
                self.invalidate('uncalibrated')
            elif not capture_online:
                self.invalidate('capture_unavailable')
            elif self._value is not None:
                if profile_id is not None and self._value['noise_profile_id'] != profile_id:
                    self.invalidate('profile_changed')
                elif processing_version is not None and self._value['processing_version'] != processing_version:
                    self.invalidate('processing_changed')
            value = copy.deepcopy(self._value)
            captured = self._captured_mono
            reason = self._reason
        age = None if captured is None else max(0, (self.clock()-captured)*1000)
        if not calibrated:
            reason = 'uncalibrated'
        elif not capture_online:
            reason = 'capture_unavailable'
        elif self.max_age_ms == 0:
            reason = 'disabled'
        elif value is not None:
            if age > self.max_age_ms:
                reason = 'expired'
            elif profile_id is not None and value['noise_profile_id'] != profile_id:
                reason = 'profile_changed'
            elif processing_version is not None and value['processing_version'] != processing_version:
                reason = 'processing_changed'
        available = value is not None and reason is None
        base = {'available': available, 'observation_state': 'recent' if available else 'unavailable',
                'is_current': False, 'reason': reason, 'age_ms': round(age, 1) if age is not None else None,
                'max_age_ms': self.max_age_ms, 'label': None, 'azimuth_deg': None, 'elevation_deg': None,
                'quality_score': None, 'quality_is_probability': False}
        if available:
            base.update(value)
        return base
