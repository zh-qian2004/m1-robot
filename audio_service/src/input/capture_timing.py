"""Bound sequence IDs to existing capture metadata; never stores PCM.

The ROS arrival anchor is not an ADC hardware timestamp. Consumers must retain
the declared upstream timing uncertainty when comparing with other sensors.
"""
from collections import deque
import math
import time
import uuid


class CaptureTimingIndex:
    def __init__(self, capacity=10000, *, upstream_latency_bound_ms=None,
                 timing_evidence_id=None, wall_clock=time.time, mono_clock=time.monotonic):
        self.instance_id = uuid.uuid4().hex
        self.capacity = max(2, int(capacity))
        self.rows, self.order = {}, deque()
        self.wall_clock, self.mono_clock = wall_clock, mono_clock
        self.wall_offset = wall_clock() - mono_clock()
        bound = upstream_latency_bound_ms
        self.upstream_bound = (float(bound) if isinstance(bound, (float, int)) and not isinstance(bound, bool)
                               and math.isfinite(bound) and bound >= 0
                               and isinstance(timing_evidence_id, str) and timing_evidence_id else None)
        self.evidence_id = timing_evidence_id if self.upstream_bound is not None else None

    def add(self, frame):
        end = frame.captured_at_ns / 1e9
        duration = frame.duration_ms / 1000
        if (not math.isfinite(end) or end <= 0 or end > self.mono_clock() + .1
                or not math.isfinite(duration) or duration <= 0):
            return
        offset = self.wall_clock() - self.mono_clock()
        clock_jump = abs(offset - self.wall_offset) > 0.1
        previous = self.rows.get(self.order[-1]) if self.order else None
        discontinuity = bool(frame.discontinuity or clock_jump
                             or previous and (frame.sequence != previous['sequence'] + 1 or end <= previous['end']))
        if previous and frame.sequence <= previous['sequence']:
            self.rows.clear()
            self.order.clear()
            self.instance_id = uuid.uuid4().hex
        self.rows[frame.sequence] = {'sequence': frame.sequence, 'start': end - duration, 'end': end,
                                     'offset': offset, 'duration_ms': frame.duration_ms,
                                     'discontinuity': discontinuity}
        self.order.append(frame.sequence)
        self.wall_offset = offset
        while len(self.order) > self.capacity:
            old = self.order.popleft()
            self.rows.pop(old, None)

    def describe(self, start_sequence, end_sequence):
        if (not isinstance(start_sequence, int) or isinstance(start_sequence, bool)
                or not isinstance(end_sequence, int) or isinstance(end_sequence, bool)
                or end_sequence < start_sequence or end_sequence - start_sequence >= self.capacity):
            return {'audio_timing_available': False, 'audio_timing_reason': 'invalid_sequence_range'}
        selected = [self.rows.get(index) for index in range(start_sequence, end_sequence + 1)]
        if not selected or any(row is None for row in selected):
            return {'audio_timing_available': False, 'audio_timing_reason': 'capture_metadata_expired_or_missing'}
        first, last = selected[0], selected[-1]
        gap = any(row['discontinuity'] for row in selected)
        duration_ms = max(row['duration_ms'] for row in selected)
        return {
            'audio_timing_available': not gap,
            'audio_timing_reason': 'input_discontinuity' if gap else None,
            'audio_instance_id': self.instance_id,
            'audio_start_sequence': start_sequence, 'audio_end_sequence': end_sequence,
            'sequence_end_inclusive': True,
            'audio_start_captured_mono': first['start'], 'audio_end_captured_mono': last['end'],
            'audio_start_time_ms': round((first['start'] + first['offset']) * 1000, 3),
            'audio_end_time_ms': round((last['end'] + last['offset']) * 1000, 3),
            'audio_timing_source': 'monotonic_sample_clock_anchored_to_ros_arrival',
            'audio_timing_note': ('20 ms output frames advance by sample count; ROS arrival anchors the '
                                  'timeline, while upstream DSP/ALSA latency remains unverified.'),
            'audio_timing_uncertainty_ms': duration_ms + self.upstream_bound if self.upstream_bound is not None else None,
            'audio_rechunk_uncertainty_ms': duration_ms,
            'audio_upstream_latency_verified': self.upstream_bound is not None,
            'audio_timing_evidence_id': self.evidence_id,
            'audio_discontinuity': gap,
        }
