"""Realtime speaker enrollment and identification for the microphone Audio Bus.

The service owns one embedding model instance and one inference worker. Audio
ingest never performs model work inline, so a slow speaker model cannot delay
the realtime microphone WebSocket.
"""
from __future__ import annotations

import asyncio
import audioop
import copy
import json
import logging
import math
import os
import statistics
import time
import uuid
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional

import numpy as np

from input.audio_frame import AudioFrame
from input.capture_timing import CaptureTimingIndex
from speaker_learning import SpeakerLearning
from shared_audio_window import PCM_BYTES, WINDOW_MS, SharedAudioWindow

LOG = logging.getLogger(__name__)


def _normalise(values: Iterable[float]) -> List[float]:
    vector = [float(value) for value in values]
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 1e-12:
        raise ValueError("speaker embedding has zero norm")
    return [value / norm for value in vector]


def _cosine(left: Iterable[float], right: Iterable[float]) -> float:
    return sum(a * b for a, b in zip(left, right))


def _centroid(embeddings: Iterable[Iterable[float]]) -> List[float]:
    vectors = [list(vector) for vector in embeddings]
    if not vectors:
        raise ValueError("at least one speaker embedding is required")
    return _normalise(statistics.fmean(values) for values in zip(*vectors))


def _percentile(values: List[float], percentile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    value = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    return round(value, 3)


class SherpaOnnxSpeakerProvider:
    """CAM++ embedding provider backed by sherpa-onnx."""

    name = "sherpa_onnx_campplus"
    min_audio_ms = 1000

    def __init__(self, model_path: str, num_threads: int = 2):
        self.model_path = str(model_path)
        self.num_threads = max(1, int(num_threads))
        self.extractor = None
        self.dimension = None

    def load(self) -> Dict[str, Any]:
        started = time.perf_counter()
        if not os.path.isfile(self.model_path):
            raise FileNotFoundError(self.model_path)
        import sherpa_onnx

        config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=self.model_path,
            num_threads=self.num_threads,
            debug=False,
            provider="cpu",
        )
        if not config.validate():
            raise RuntimeError(f"invalid speaker model config: {config}")
        self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        self.dimension = int(self.extractor.dim)
        return {
            "provider": self.name,
            "dimension": self.dimension,
            "model_path": self.model_path,
            "load_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }

    def embed(self, pcm: bytes, sample_rate: int = 16000) -> List[float]:
        if self.extractor is None:
            raise RuntimeError("speaker model is not loaded")
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if samples.size * 1000 < sample_rate * self.min_audio_ms:
            raise ValueError("speaker audio must contain at least 1 second")
        stream = self.extractor.create_stream()
        stream.accept_waveform(sample_rate=sample_rate, waveform=samples)
        stream.input_finished()
        if not self.extractor.is_ready(stream):
            raise RuntimeError("speaker model did not accept the audio segment")
        return _normalise(self.extractor.compute(stream))


@dataclass
class Enrollment:
    speaker_id: str
    display_name: str
    role: str
    started_at: float = field(default_factory=time.time)
    pcm: bytearray = field(default_factory=bytearray)
    voiced_ms: int = 0
    dropped_playback_ms: int = 0


class SpeakerIdentityService:
    VERSION = "1.5.0"
    IDENTITY_BINDING_TTL_SECONDS = 120.0
    IDENTITY_BINDING_MAX_CLAIMS = 100
    IDENTITY_BINDING_MAX_TURNS = 400

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        *,
        root: Optional[Path] = None,
        provider: Optional[Any] = None,
        acoustic_state_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    ):
        cfg = dict(config or {})
        self.root = Path(root or Path(__file__).resolve().parent.parent)
        self.enabled = bool(cfg.get("enabled", False))
        self.timing_only = bool(cfg.get("timing_only", False))
        self.sample_rate = int(cfg.get("sample_rate", 16000))
        self.frame_ms = int(cfg.get("frame_ms", 20))
        self.energy_threshold_dbfs = float(cfg.get("energy_threshold_dbfs", -42.0))
        self.adaptive_energy_enabled = bool(cfg.get("adaptive_energy_enabled", True))
        self.energy_floor_dbfs = float(cfg.get("energy_floor_dbfs", -55.0))
        self.energy_ceiling_dbfs = float(cfg.get("energy_ceiling_dbfs", -35.0))
        self.vad_snr_db = max(1.0, float(cfg.get("vad_snr_db", 6.0)))
        self.start_frames = max(1, int(cfg.get("start_frames", 3)))
        self.end_silence_ms = max(self.frame_ms, int(cfg.get("end_silence_ms", 500)))
        self.early_identification_enabled = bool(cfg.get("early_identification_enabled", False))
        self.shared_window_enabled = False
        self._shared_window_task = None
        self._last_shared_window_end = float("-inf")
        self._last_shared_identity = None
        self.near_end_window_enabled = bool(cfg.get("near_end_window_enabled", True))
        self.near_end_window_hop_ms = max(
            self.frame_ms, min(WINDOW_MS, int(cfg.get("near_end_window_hop_ms", 256)))
        )
        self._near_end_window_pcm = bytearray()
        self._last_near_end_window_mono = float("-inf")
        self._near_end_windows_submitted = 0
        self.pre_roll_ms = max(0, int(cfg.get("pre_roll_ms", 300)))
        self.threshold = float(cfg.get("threshold", 0.50))
        self.localized_candidate_threshold = float(
            cfg.get("localized_candidate_threshold", 0.40)
        )
        self.binding_min_margin = float(cfg.get("binding_min_margin", cfg.get("min_margin", 0.04)))
        self.min_snr_db = max(0.0, float(cfg.get("min_snr_db", 8.0)))
        self.max_clip_ratio = min(1.0, max(0.0, float(cfg.get("max_clip_ratio", 0.01))))
        self.evidence_max_gap_ms = max(0, int(cfg.get("evidence_max_gap_ms", 5000)))
        self.auto_finish_enrollment = bool(cfg.get("auto_finish_enrollment", True))
        self.num_threads = max(1, int(cfg.get("num_threads", 2)))
        self.history_size = max(10, int(cfg.get("history_size", 100)))
        self.event_queue_size = max(10, int(cfg.get("event_queue_size", 100)))

        model_path = Path(str(cfg.get(
            "model_path",
            "models/speaker/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
        )))
        if not model_path.is_absolute():
            model_path = self.root / model_path
        self.model_path = model_path

        registry_path = Path(str(cfg.get("registry_path", "data/speakers.json")))
        if not registry_path.is_absolute():
            registry_path = self.root / registry_path
        self.registry_path = registry_path

        listening_target_path = Path(str(
            cfg.get("listening_target_path", "data/speaker-listening-target.json")
        ))
        if not listening_target_path.is_absolute():
            listening_target_path = self.root / listening_target_path
        self.listening_target_path = listening_target_path
        if provider is not None:
            self.provider = provider
        elif cfg.get("provider") == "x5_bpu_campplus":
            from speaker_bpu import X5CampPlusSpeakerProvider

            self.provider = X5CampPlusSpeakerProvider(self.model_path)
        else:
            self.provider = SherpaOnnxSpeakerProvider(str(self.model_path), num_threads=self.num_threads)

        self.min_audio_ms = max(
            getattr(self.provider, "min_audio_ms", SherpaOnnxSpeakerProvider.min_audio_ms),
            int(cfg.get("min_audio_ms", 1500)),
        )
        self.max_audio_ms = max(self.min_audio_ms, int(cfg.get("max_audio_ms", 12000)))
        self.evidence_target_ms = max(self.min_audio_ms, int(cfg.get("evidence_target_ms", 1800)))
        self.enrollment_sample_ms = max(self.min_audio_ms, int(cfg.get("enrollment_sample_ms", 2000)))
        self.enrollment_min_samples = max(2, int(cfg.get("enrollment_min_samples", 3)))
        self.enrollment_target_ms = max(
            self.enrollment_sample_ms * self.enrollment_min_samples,
            int(cfg.get("enrollment_target_ms", 6000)),
        )
        self.acoustic_state_provider = acoustic_state_provider
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speaker-identity")
        self.ready = False
        self.phase = "disabled" if not (self.enabled or self.timing_only) else "created"
        self.last_error: Optional[str] = None
        self.model: Dict[str, Any] = {}
        self.profiles: Dict[str, Dict[str, Any]] = {}
        self._listening_target_id: Optional[str] = None
        self._listening_gate_counts: Counter = Counter()
        self.learning = SpeakerLearning(cfg.get("learning", {}))
        self._candidate_path = self.registry_path.with_suffix(".candidates.json")
        self._candidate_writer = None
        self._candidate_expiry = None
        self.enrollment: Optional[Enrollment] = None

        self.total_frames = 0
        self.voiced_frames = 0
        self.gap_count = 0
        self.last_sequence = None
        self._pre_roll: Deque[bytes] = deque(maxlen=max(1, self.pre_roll_ms // self.frame_ms))
        self._pre_roll_states = deque(maxlen=self._pre_roll.maxlen)
        self._pre_roll_usable_voice = deque(maxlen=self._pre_roll.maxlen)
        self._pre_roll_dbfs = deque(maxlen=self._pre_roll.maxlen)
        self._speech_streak = 0
        self._silence_ms = 0
        self._active_pcm: Optional[bytearray] = None
        self._active_voiced_pcm = bytearray()
        self._active_started_at = None
        self._active_start_sequence = None
        self._active_voiced_start_sequence = None
        self._active_voiced_end_sequence = None
        self._active_last_voice_at = None
        self._active_provisional_attempted = False
        self._active_provisional: Optional[tuple[int, asyncio.Task]] = None
        self._turn_counter = 0
        self._instance_id = uuid.uuid4().hex[:12]
        self._capture_timing = CaptureTimingIndex(
            upstream_latency_bound_ms=cfg.get("capture_upstream_latency_bound_ms"),
            timing_evidence_id=cfg.get("capture_timing_evidence_id"),
        )
        self._inference_tasks: set[asyncio.Task] = set()
        self._enrollment_finish_task: Optional[asyncio.Task] = None
        self._active_voiced_dbfs: List[float] = []
        self._active_playback_frames = 0
        self._active_near_end_frames = 0
        self._noise_floor_dbfs = min(-55.0, self.energy_threshold_dbfs - 12.0)
        self._evidence_pcm = bytearray()
        self._evidence_updated_at = 0.0
        self._evidence_turns = 0

        self._events: Deque[Dict[str, Any]] = deque(maxlen=self.history_size)
        self._subscribers: set = set()
        self._inference_ms: Deque[float] = deque(maxlen=200)
        self._queue_wait_ms: Deque[float] = deque(maxlen=200)
        self._embedding_total_ms: Deque[float] = deque(maxlen=200)
        self._identity_ready_ms: Deque[float] = deque(maxlen=200)
        self._provisional_ready_ms: Deque[float] = deque(maxlen=200)
        self._final_after_last_voice_ms: Deque[float] = deque(maxlen=200)
        self._ingest_us: Deque[float] = deque(maxlen=1000)
        self._inference_count = 0
        self._filter_counts: Counter = Counter()
        # Turn anchors originate only from this service's own event stream. The
        # caller supplies gateway/ASR turn IDs for audit, never an arbitrary profile.
        self._binding_turns: Dict[str, Dict[str, Any]] = {}
        self._binding_claims: Dict[str, Dict[str, Any]] = {}

    async def start(self) -> bool:
        if self.timing_only:
            self.ready = False
            self.phase = "timing_only"
            self.last_error = None
            LOG.info("说话事件 timing-only 模式就绪；未加载说话人嵌入模型")
            return True
        if not self.enabled:
            self.phase = "disabled"
            return False
        if self.ready:
            return True
        self.phase = "loading"
        try:
            # Load the persisted listening target before the model.  If model
            # startup fails, target-only mode must fail closed instead of
            # silently forwarding every nearby voice.
            self._load_profiles()
            self._load_listening_target()
            loop = asyncio.get_running_loop()
            self.model = await loop.run_in_executor(self.executor, self.provider.load)
            self._candidate_model = {"provider": self.model.get("provider"),
                                     "dimension": self.model.get("dimension"),
                                     "path": str(self.model_path)}
            if self.learning.config["enabled"] and self.learning.config["auto_register"]:
                try:
                    self.learning.restore(self._candidate_path, self._candidate_model)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    LOG.exception("Could not restore temporary speaker candidates")
                    self.learning.candidates.clear()
                self._schedule_candidate_save()
            self.ready = True
            self.phase = "ready"
            self.last_error = None
            LOG.info(
                "说话人模型就绪 provider=%s dimension=%s load_ms=%s profiles=%d",
                self.model.get("provider"), self.model.get("dimension"),
                self.model.get("load_ms"), len(self.profiles),
            )
            return True
        except Exception as exc:
            self.ready = False
            self.phase = "failed"
            self.last_error = f"{type(exc).__name__}: {exc}"
            LOG.exception("说话人模型加载失败")
            return False

    def _schedule_candidate_save(self):
        if self._candidate_expiry is not None:
            self._candidate_expiry.cancel()
            self._candidate_expiry = None
        if self.learning.candidates:
            oldest = min(item["updated_at"] for item in self.learning.candidates.values())
            delay = oldest + self.learning.config["candidate_ttl_seconds"] - time.time()
            self._candidate_expiry = asyncio.get_running_loop().call_later(
                max(0.1, delay), self._expire_candidates)
        if self.learning.dirty and (self._candidate_writer is None or self._candidate_writer.done()):
            self._candidate_writer = asyncio.create_task(self._save_candidates())

    def _expire_candidates(self):
        self.learning.expire(time.time())
        self._schedule_candidate_save()

    async def _save_candidates(self):
        while self.learning.dirty:
            self.learning.dirty = False
            try:
                await asyncio.to_thread(self.learning.save, self._candidate_path,
                                        self._candidate_model, self.learning.candidates.copy())
            except (OSError, ValueError, TypeError):
                self.learning.dirty = True
                LOG.exception("Could not save temporary speaker candidates")
                return

    async def stop(self) -> None:
        if self._enrollment_finish_task is not None:
            self._enrollment_finish_task.cancel()
            await asyncio.gather(self._enrollment_finish_task, return_exceptions=True)
            self._enrollment_finish_task = None
        tasks = list(self._inference_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._inference_tasks.clear()
        if self._candidate_expiry is not None:
            self._candidate_expiry.cancel()
        if self._candidate_writer is not None:
            await self._candidate_writer
        self._binding_turns.clear()
        self._binding_claims.clear()
        self.ready = False
        if self.phase != "failed":
            self.phase = "stopped"
        close = getattr(self.provider, "close", None)
        if close is not None:
            try:
                await asyncio.get_running_loop().run_in_executor(self.executor, close)
            except Exception:
                LOG.exception("关闭说话人模型失败")
        self.executor.shutdown(wait=False, cancel_futures=True)

    def _load_profiles(self) -> None:
        self.profiles = {}
        if not self.registry_path.exists():
            return
        with self.registry_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        for item in payload.get("items", []):
            speaker_id = str(item.get("speaker_id", "")).strip()
            embedding = item.get("embedding")
            if not speaker_id or not isinstance(embedding, list):
                continue
            self.profiles[speaker_id] = {
                **item,
                "speaker_id": speaker_id,
                "display_name": str(item.get("display_name") or speaker_id),
                "role": str(item.get("role") or "guest"),
                "embedding": _normalise(embedding),
                "created_at": float(item.get("created_at") or time.time()),
                "updated_at": float(item.get("updated_at") or time.time()),
                "sample_count": int(item.get("sample_count") or 1),
                "voiced_ms": int(item.get("voiced_ms") or 0),
                "sample_dispersion": item.get("sample_dispersion"),
            }

    def _save_profiles(self) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "items": list(self.profiles.values()),
        }
        temporary = self.registry_path.with_suffix(self.registry_path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.chmod(temporary, 0o600)
        temporary.replace(self.registry_path)

    def _load_listening_target(self) -> None:
        self._listening_target_id = None
        if not self.listening_target_path.is_file():
            return
        try:
            payload = json.loads(self.listening_target_path.read_text(encoding="utf-8"))
            speaker_id = str(payload.get("speaker_id") or "").strip()
            if speaker_id in self.profiles:
                self._listening_target_id = speaker_id
            elif speaker_id:
                LOG.warning("ignoring missing listening target speaker=%s", speaker_id)
        except (OSError, ValueError, TypeError):
            LOG.exception("could not load listening target")

    def _save_listening_target(self, speaker_id: Optional[str]) -> None:
        self.listening_target_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.listening_target_path.with_suffix(
            self.listening_target_path.suffix + ".tmp"
        )
        temporary.write_text(
            json.dumps({"version": 1, "speaker_id": speaker_id}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.listening_target_path)

    def list_profiles(self) -> List[Dict[str, Any]]:
        return [
            {key: value for key, value in profile.items()
             if key not in {"embedding", "anchor_embedding", "learning_samples", "learning_history"}}
            for profile in sorted(self.profiles.values(), key=lambda item: item["speaker_id"])
        ]

    @property
    def listening_target_id(self) -> Optional[str]:
        return self._listening_target_id

    def listening_target(self) -> Dict[str, Any]:
        profile = self.profiles.get(self._listening_target_id or "")
        return {
            "enabled": profile is not None,
            "speaker_id": profile["speaker_id"] if profile else None,
            "display_name": profile["display_name"] if profile else None,
            "threshold": self.threshold,
            "gate": {
                "localized_threshold": self.localized_candidate_threshold,
                "counts": dict(self._listening_gate_counts),
            },
        }

    def set_listening_target(self, speaker_id: Optional[str]) -> Dict[str, Any]:
        target = str(speaker_id or "").strip() or None
        if target is not None and target not in self.profiles:
            raise ValueError("speaker not found")
        if target == self._listening_target_id:
            return self.listening_target()
        self._save_listening_target(target)
        self._listening_target_id = target
        status = self.listening_target()
        self._publish_raw({
            "type": "speaker.listening_target",
            "speaker_id": status["speaker_id"],
            "display_name": status["display_name"],
            "enabled": status["enabled"],
        })
        return status

    def record_listening_gate(self, outcome: str) -> None:
        self._listening_gate_counts[str(outcome or "unknown")] += 1

    def _binding_now(self) -> float:
        return time.monotonic()

    def _binding_notice(self, result: Dict[str, Any]) -> None:
        kind = {"bound": "speaker.identity_bound",
                "pending": "speaker.identity_binding_pending"}.get(
                    result["status"], "speaker.identity_binding_rejected")
        self._publish_raw({"type": kind, **result})

    def _prune_binding_state(self, now: float) -> None:
        for claim in list(self._binding_claims.values()):
            if (claim["result"]["status"] == "pending"
                    and now - claim["created_at"] >= self.IDENTITY_BINDING_TTL_SECONDS):
                claim["result"] = {"status": "unavailable", "claim_id": claim["payload"]["claim_id"],
                                   "reason": "binding_expired"}
                self._binding_notice(claim["result"])
        expired = [key for key, value in self._binding_turns.items()
                   if now - value["observed_at"] >= self.IDENTITY_BINDING_TTL_SECONDS]
        for key in expired:
            self._binding_turns.pop(key, None)
        while len(self._binding_turns) > self.IDENTITY_BINDING_MAX_TURNS:
            self._binding_turns.pop(next(iter(self._binding_turns)))

    @staticmethod
    def _binding_payload(claim_id, display_name, turn_id, speaker_turn_ids, claim_text):
        fields = {"claim_id": (claim_id, 200), "display_name": (display_name, 120),
                  "turn_id": (turn_id, 200), "claim_text": (claim_text, 1600)}
        payload = {}
        for key, (value, limit) in fields.items():
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError(f"{key} must contain 1 to {limit} characters")
            payload[key] = value.strip()
        if not isinstance(speaker_turn_ids, list) or not 1 <= len(speaker_turn_ids) <= 16:
            raise ValueError("speaker_turn_ids must contain 1 to 16 turn IDs")
        for value in speaker_turn_ids:
            if not isinstance(value, str) or not value.strip() or len(value) > 120:
                raise ValueError("speaker_turn_ids must contain nonempty IDs up to 120 characters")
        anchors = [value.strip() for value in speaker_turn_ids]
        if len(set(anchors)) != len(anchors):
            raise ValueError("speaker_turn_ids must be unique")
        payload["speaker_turn_ids"] = sorted(anchors)
        return payload

    def _binding_audio_reason(self, identity: Dict[str, Any], *, unknown: bool) -> Optional[str]:
        """Binding requires a single clean segment, not accumulated/mixed evidence."""
        def finite(value):
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if identity.get("evidence_turns") != 1:
            return "mixed_or_missing_audio_evidence"
        minimum = max(self.min_audio_ms, int(self.learning.config["min_audio_ms"])) if unknown else self.min_audio_ms
        audio_ms = identity.get("evidence_audio_ms", identity.get("audio_ms"))
        if not finite(audio_ms) or audio_ms < minimum:
            return "insufficient_audio"
        quality = identity.get("quality") or {}
        if quality.get("playback_frames") != 0:
            return "playback_or_missing_provenance"
        min_snr = max(self.min_snr_db, float(self.learning.config["min_snr_db"])) if unknown else self.min_snr_db
        max_clip = min(self.max_clip_ratio, float(self.learning.config["max_clip_ratio"])) if unknown else self.max_clip_ratio
        if not finite(quality.get("snr_db")) or quality["snr_db"] < min_snr:
            return "low_snr"
        if not finite(quality.get("clip_ratio")) or not 0 <= quality["clip_ratio"] <= max_clip:
            return "clipped_or_missing_provenance"
        score = identity.get("confidence")
        margin = identity.get("margin")
        if not finite(score) or not finite(margin):
            return "missing_identity_confidence"
        threshold = identity.get("threshold", self.threshold)
        if not finite(threshold):
            return "missing_identity_threshold"
        if unknown:
            if identity.get("reason") != "low_score":
                return "ambiguous_identity"
            if score > min(float(self.learning.config["unknown_max_score"]), threshold - 0.05):
                return "ambiguous_identity"
        elif score < threshold or margin < self.binding_min_margin:
            return "ambiguous_identity"
        return None

    def _resolve_binding(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        result = {"claim_id": payload["claim_id"]}
        speaker_ids, waiting = set(), []
        for anchor in payload["speaker_turn_ids"]:
            state = self._binding_turns.get(anchor)
            if state is None:
                return {**result, "status": "unavailable", "reason": "missing_or_stale_audio_anchor"}
            identity = state.get("identity")
            if identity is None:
                waiting.append("started")
                continue
            status = identity.get("status")
            if status not in {"verified", "unknown"}:
                return {**result, "status": "unavailable", "reason": "unusable_audio_segment"}
            reason = self._binding_audio_reason(identity, unknown=status == "unknown")
            if reason:
                return {**result, "status": "unavailable", "reason": reason}
            linked = set(state.get("registered_ids", set()))
            if status == "verified":
                speaker_id = identity.get("speaker_id")
                if not speaker_id:
                    return {**result, "status": "unavailable", "reason": "missing_verified_identity"}
                linked.add(speaker_id)
            if linked:
                speaker_ids.update(linked)
            else:
                waiting.append("unknown")
        if len(speaker_ids) > 1:
            return {**result, "status": "conflict", "reason": "multiple_speaker_identities"}
        if "unknown" in waiting and len(payload["speaker_turn_ids"]) != 1:
            return {**result, "status": "unavailable", "reason": "multiple_unresolved_audio_segments"}
        if waiting:
            return {**result, "status": "pending", "reason": "awaiting_audio_identity"}
        if not speaker_ids:
            return {**result, "status": "unavailable", "reason": "no_reliable_identity"}
        return self._bind_profile(next(iter(speaker_ids)), payload)

    def _bind_profile(self, speaker_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        result = {"claim_id": payload["claim_id"]}
        profile = self.profiles.get(speaker_id)
        if profile is None:
            return {**result, "status": "unavailable", "reason": "profile_unavailable"}
        name = profile.get("display_name") or speaker_id
        # Origin describes how the template was created, not whether somebody
        # has named it since. A prior binding also makes an ID-shaped name real.
        anonymous = not profile.get("identity_binding") and name == speaker_id
        if name != payload["display_name"] and not anonymous:
            return {**result, "status": "conflict", "reason": "profile_already_named",
                    "speaker_id": speaker_id, "display_name": name}
        before = copy.deepcopy(profile)
        now = time.time()
        profile["display_name"] = payload["display_name"]
        profile["updated_at"] = now
        profile["identity_binding"] = {**copy.deepcopy(payload), "source": "self_report", "bound_at": now}
        try:
            self._save_profiles()
        except Exception:
            # Only this profile was touched; retain the object for in-flight readers.
            profile.clear()
            profile.update(before)
            LOG.exception("speaker identity binding could not be persisted claim=%s", payload["claim_id"])
            return {**result, "status": "unavailable", "reason": "binding_persistence_failed"}
        return {**result, "status": "bound", "speaker_id": speaker_id,
                "display_name": payload["display_name"]}

    async def bind_identity(self, *, claim_id: str, display_name: str, turn_id: str,
                            speaker_turn_ids: List[str], claim_text: str) -> Dict[str, Any]:
        """Bind a self-reported name to server-observed audio, preserving template/role."""
        payload = self._binding_payload(claim_id, display_name, turn_id, speaker_turn_ids, claim_text)
        claim_id = payload["claim_id"]
        now = self._binding_now()
        self._prune_binding_state(now)
        existing = self._binding_claims.get(claim_id)
        if existing:
            if existing["payload"] == payload:
                return dict(existing["result"])
            result = {"status": "conflict", "claim_id": claim_id, "reason": "claim_id_reused"}
            self._binding_notice(result)
            return result
        # Recover the latest accepted claim after restart without requiring old
        # transient audio anchors to be replayed or accepting a different request.
        for profile in self.profiles.values():
            binding = profile.get("identity_binding") or {}
            if binding.get("claim_id") != claim_id:
                continue
            if all(binding.get(key) == value for key, value in payload.items()):
                return {"status": "bound", "claim_id": claim_id,
                        "speaker_id": profile["speaker_id"], "display_name": profile["display_name"]}
            result = {"status": "conflict", "claim_id": claim_id, "reason": "claim_id_reused"}
            self._binding_notice(result)
            return result
        while len(self._binding_claims) >= self.IDENTITY_BINDING_MAX_CLAIMS:
            removable = next((key for key, value in self._binding_claims.items()
                              if value["result"]["status"] != "pending"), None)
            if removable is None:
                result = {"status": "unavailable", "claim_id": claim_id, "reason": "binding_capacity_reached"}
                self._binding_notice(result)
                return result
            self._binding_claims.pop(removable)
        if not self.ready:
            result = {"status": "unavailable", "claim_id": claim_id, "reason": "speaker_service_unavailable"}
        else:
            result = self._resolve_binding(payload)
        self._binding_claims[claim_id] = {"payload": payload, "created_at": now, "result": result}
        self._binding_notice(result)
        return dict(result)

    def _advance_identity_bindings(self, event: Dict[str, Any]) -> None:
        kind = event.get("type")
        if kind not in {"speaker.turn.started", "speaker.identity", "speaker.auto_registered"}:
            return
        now = self._binding_now()
        self._prune_binding_state(now)
        if kind in {"speaker.turn.started", "speaker.identity"}:
            anchor = event.get("speaker_turn_id")
            if not isinstance(anchor, str) or not anchor:
                return
            state = self._binding_turns.setdefault(anchor, {"registered_ids": set()})
            state["observed_at"] = now
            if kind == "speaker.identity":
                state["identity"] = copy.deepcopy(event)
        else:
            speaker_id = event.get("speaker_id")
            if speaker_id in self.profiles:
                for anchor in event.get("evidence", []):
                    state = self._binding_turns.get(anchor)
                    identity = state.get("identity") if state else None
                    if (identity and identity.get("status") in {"verified", "unknown"}
                            and self._binding_audio_reason(identity, unknown=identity["status"] == "unknown") is None):
                        state["registered_ids"].add(speaker_id)
        # Work on snapshots: notices append to event queues and binding decisions
        # may touch profiles, but never recursively feed the binding event handler.
        for claim in list(self._binding_claims.values()):
            if claim["result"]["status"] != "pending":
                continue
            result = self._resolve_binding(claim["payload"])
            if result != claim["result"]:
                claim["result"] = result
                self._binding_notice(result)
        self._prune_binding_state(now)

    async def begin_enrollment(self, speaker_id: str, display_name: str, role: str) -> Dict[str, Any]:
        if not self.ready:
            raise RuntimeError("speaker model is not ready")
        speaker_id = str(speaker_id or "").strip()
        if not speaker_id or len(speaker_id) > 80:
            raise ValueError("speaker_id is required and must be at most 80 characters")
        if self.enrollment is not None:
            raise RuntimeError("another enrollment is active")
        self.enrollment = Enrollment(
            speaker_id=speaker_id,
            display_name=str(display_name or speaker_id).strip()[:120],
            role=str(role or "guest").strip()[:40],
        )
        return self.enrollment_status()

    async def finish_enrollment(self) -> Dict[str, Any]:
        enrollment = self.enrollment
        if enrollment is None:
            raise RuntimeError("no enrollment is active")
        if enrollment.voiced_ms < self.enrollment_target_ms:
            raise ValueError(
                f"not enough voiced audio: {enrollment.voiced_ms}ms, "
                f"need {self.enrollment_target_ms}ms across "
                f"{self.enrollment_min_samples} samples"
            )
        sample_bytes = self.enrollment_sample_ms * self.sample_rate * 2 // 1000
        samples = [
            bytes(enrollment.pcm[offset:offset + sample_bytes])
            for offset in range(0, len(enrollment.pcm), sample_bytes)
            if len(enrollment.pcm[offset:offset + sample_bytes]) >= self.min_audio_ms * self.sample_rate * 2 // 1000
        ][:self.enrollment_min_samples]
        if len(samples) < self.enrollment_min_samples:
            raise ValueError(
                f"not enough enrollment samples: {len(samples)}, "
                f"need {self.enrollment_min_samples}"
            )
        embedded = [await self._embed(sample) for sample in samples]
        if self.enrollment is not enrollment:
            raise RuntimeError("speaker enrollment was cancelled during finalization")
        embeddings = [item[0] for item in embedded]
        embedding = _centroid(embeddings)
        similarities = [_cosine(vector, embedding) for vector in embeddings]
        timings = {
            "inference_ms": round(sum(item[1]["inference_ms"] for item in embedded), 3),
            "queue_wait_ms": round(sum(item[1]["queue_wait_ms"] for item in embedded), 3),
        }
        if self.enrollment is enrollment:
            self.enrollment = None
        now = time.time()
        previous = self.profiles.get(enrollment.speaker_id)
        self.profiles[enrollment.speaker_id] = {
            "speaker_id": enrollment.speaker_id,
            "display_name": enrollment.display_name,
            "role": enrollment.role,
            "embedding": embedding,
            "created_at": previous.get("created_at", now) if previous else now,
            "updated_at": now,
            "sample_count": len(samples),
            "voiced_ms": enrollment.voiced_ms,
            "sample_dispersion": round(1.0 - min(similarities), 4),
        }
        self._save_profiles()
        result = {
            "speaker_id": enrollment.speaker_id,
            "display_name": enrollment.display_name,
            "role": enrollment.role,
            "voiced_ms": enrollment.voiced_ms,
            "sample_count": len(samples),
            "sample_dispersion": round(1.0 - min(similarities), 4),
            "auto_completed": enrollment.voiced_ms >= self.enrollment_target_ms,
            **timings,
        }
        await self._publish({"type": "speaker.enrolled", **result})
        return result

    def cancel_enrollment(self) -> Dict[str, Any]:
        active = self.enrollment
        self.enrollment = None
        task = self._enrollment_finish_task
        if task is not None and not task.done():
            task.cancel()
        return {
            "cancelled": active is not None,
            "speaker_id": active.speaker_id if active else None,
        }

    def delete_profile(self, speaker_id: str) -> bool:
        removed = self.profiles.pop(str(speaker_id), None)
        if removed is not None:
            self._save_profiles()
            if removed["speaker_id"] == self._listening_target_id:
                self.set_listening_target(None)
        return removed is not None

    def rollback_learning(self, speaker_id: str) -> Dict[str, Any]:
        profile = self.profiles.get(speaker_id)
        if profile is None:
            raise ValueError("speaker not found")
        history = profile.get("learning_history", [])
        if not history:
            raise RuntimeError("no learning revision to restore")
        snapshot = history.pop()
        for key, value in snapshot.items():
            if value is None:
                profile.pop(key, None)
            else:
                profile[key] = value
        self._save_profiles()
        return {"speaker_id": speaker_id, "revision": profile.get("revision", 1), "restored": True}

    def enrollment_status(self) -> Dict[str, Any]:
        if self.enrollment is None:
            return {"active": False}
        return {
            "active": True,
            "speaker_id": self.enrollment.speaker_id,
            "display_name": self.enrollment.display_name,
            "role": self.enrollment.role,
            "voiced_ms": self.enrollment.voiced_ms,
            "target_ms": self.enrollment_target_ms,
            "sample_ms": self.enrollment_sample_ms,
            "required_samples": self.enrollment_min_samples,
            "collected_samples": min(
                self.enrollment_min_samples,
                self.enrollment.voiced_ms // self.enrollment_sample_ms,
            ),
            "dropped_playback_ms": self.enrollment.dropped_playback_ms,
            "auto_finish_pending": self._enrollment_finish_task is not None,
            "started_at": round(self.enrollment.started_at, 3),
        }

    async def accept(self, frame: AudioFrame) -> None:
        started = time.perf_counter()
        self._capture_timing.add(frame)
        self.total_frames += 1
        if self.last_sequence is not None and frame.sequence != self.last_sequence + 1:
            self.gap_count += 1
        self.last_sequence = frame.sequence

        acoustic_state = (
            str(frame.acoustic_state)
            if frame.acoustic_state in {"idle", "suppressed", "near_end"}
            else self._acoustic_state()
        )
        self._offer_near_end_window(frame, acoustic_state)
        rms = audioop.rms(frame.pcm, 2) if frame.pcm else 0
        dbfs = 20.0 * math.log10(rms / 32768.0) if rms else -96.0
        voice_threshold_dbfs = self._voice_threshold_dbfs()
        voiced = dbfs >= voice_threshold_dbfs
        usable_voice = voiced and acoustic_state != "suppressed"
        if not voiced and acoustic_state == "idle":
            self._noise_floor_dbfs = self._noise_floor_dbfs * 0.98 + dbfs * 0.02
        if usable_voice:
            self.voiced_frames += 1
            self._speech_streak += 1
            self._silence_ms = 0
            if self.enrollment is not None:
                if acoustic_state == "idle" and self.enrollment.voiced_ms < self.enrollment_target_ms:
                    self.enrollment.pcm.extend(frame.pcm)
                    self.enrollment.voiced_ms += self.frame_ms
                    self._maybe_auto_finish_enrollment(self.enrollment)
                elif acoustic_state != "idle":
                    self.enrollment.dropped_playback_ms += self.frame_ms
                    self._filter_counts["enrollment_playback"] += 1
        else:
            self._speech_streak = 0
            if self._active_pcm is not None:
                self._silence_ms += self.frame_ms

        if self._active_pcm is None:
            self._pre_roll.append(frame.pcm)
            self._pre_roll_states.append(acoustic_state)
            self._pre_roll_usable_voice.append(usable_voice)
            self._pre_roll_dbfs.append(dbfs)
            if self._speech_streak >= self.start_frames:
                self._turn_counter += 1
                self._active_pcm = bytearray(b"".join(self._pre_roll))
                self._active_started_at = time.monotonic()
                self._active_start_sequence = frame.sequence - len(self._pre_roll) + 1
                voiced_indexes = [
                    index for index, usable in enumerate(self._pre_roll_usable_voice) if usable
                ]
                first_voiced_index = voiced_indexes[0]
                self._active_voiced_start_sequence = self._active_start_sequence + first_voiced_index
                self._active_voiced_end_sequence = frame.sequence
                self._active_last_voice_at = self._active_started_at
                self._silence_ms = 0
                self._active_voiced_pcm = bytearray(b"".join(
                    pcm for pcm, usable in zip(self._pre_roll, self._pre_roll_usable_voice) if usable
                ))
                self._active_voiced_dbfs = [
                    level for level, usable in zip(self._pre_roll_dbfs, self._pre_roll_usable_voice)
                    if usable
                ]
                self._active_playback_frames = sum(s in {"suppressed", "near_end"} for s in self._pre_roll_states)
                self._active_near_end_frames = sum(s == "near_end" for s in self._pre_roll_states)
                await self._publish({
                    "type": "speaker.turn.started",
                    "speaker_turn_id": f"speaker-{self._instance_id}-{self._turn_counter}",
                    "audio_start_sequence": self._active_start_sequence,
                    "audio_end_sequence": frame.sequence,
                })
        else:
            self._active_pcm.extend(frame.pcm)
            if usable_voice:
                self._active_voiced_dbfs.append(dbfs)
                self._active_voiced_pcm.extend(frame.pcm)
                self._active_voiced_end_sequence = frame.sequence
                self._active_last_voice_at = time.monotonic()
            if acoustic_state in {"suppressed", "near_end"}:
                self._active_playback_frames += 1
            if acoustic_state == "near_end":
                self._active_near_end_frames += 1
            active_ms = len(self._active_pcm) * 1000 // (self.sample_rate * 2)
            if self._silence_ms >= self.end_silence_ms or active_ms >= self.max_audio_ms:
                pcm = bytes(self._active_pcm)
                voiced_pcm = bytes(self._active_voiced_pcm)
                started_at = self._active_started_at or time.monotonic()
                start_sequence = self._active_start_sequence
                voiced_start_sequence = self._active_voiced_start_sequence
                voiced_end_sequence = self._active_voiced_end_sequence
                last_voice_at = self._active_last_voice_at
                provisional = self._active_provisional
                turn_id = f"speaker-{self._instance_id}-{self._turn_counter}"
                self._active_pcm = None
                self._active_voiced_pcm.clear()
                self._active_started_at = None
                self._active_start_sequence = None
                self._active_voiced_start_sequence = None
                self._active_voiced_end_sequence = None
                self._active_last_voice_at = None
                self._active_provisional_attempted = False
                self._active_provisional = None
                self._silence_ms = 0
                self._pre_roll.clear()
                self._pre_roll_states.clear()
                self._pre_roll_usable_voice.clear()
                self._pre_roll_dbfs.clear()
                segment_ms = len(pcm) * 1000 // (self.sample_rate * 2)
                audio_ms = len(voiced_pcm) * 1000 // (self.sample_rate * 2)
                voiced_dbfs = self._active_voiced_dbfs
                playback_frames = self._active_playback_frames
                near_end_frames = self._active_near_end_frames
                self._active_voiced_dbfs = []
                self._active_playback_frames = 0
                self._active_near_end_frames = 0
                await self._publish({
                    "type": "speaker.turn.ended", "speaker_turn_id": turn_id,
                    "audio_start_sequence": start_sequence, "audio_end_sequence": frame.sequence,
                    "voiced_start_sequence": voiced_start_sequence,
                    "voiced_end_sequence": voiced_end_sequence,
                    "audio_ms": audio_ms, "segment_ms": segment_ms,
                })
                await self._complete_segment(
                    pcm=voiced_pcm,
                    turn_id=turn_id,
                    started_at=started_at,
                    start_sequence=start_sequence,
                    end_sequence=frame.sequence,
                    audio_ms=audio_ms,
                    voiced_dbfs=voiced_dbfs,
                    playback_frames=playback_frames,
                    near_end_frames=near_end_frames,
                    segment_ms=segment_ms,
                    voiced_start_sequence=voiced_start_sequence,
                    voiced_end_sequence=voiced_end_sequence,
                    last_voice_at=last_voice_at,
                    provisional=provisional,
                )
            elif (
                self.early_identification_enabled
                and not self.shared_window_enabled
                and usable_voice
                and not self._active_provisional_attempted
                and self.ready
                and self.enrollment is None
                and self.profiles
                and not self._inference_tasks
                and len(self._active_voiced_pcm) * 1000 >= self.min_audio_ms * self.sample_rate * 2
            ):
                self._schedule_provisional(frame.sequence)

        self._ingest_us.append((time.perf_counter() - started) * 1_000_000.0)

    def _acoustic_state(self) -> str:
        if self.acoustic_state_provider is None:
            return "idle"
        try:
            status = self.acoustic_state_provider() or {}
            return str((status.get("last") or {}).get("state") or "idle")
        except Exception:
            return "idle"

    def _voice_threshold_dbfs(self) -> float:
        if not self.adaptive_energy_enabled:
            return self.energy_threshold_dbfs
        lower = min(self.energy_floor_dbfs, self.energy_ceiling_dbfs)
        upper = max(self.energy_floor_dbfs, self.energy_ceiling_dbfs)
        return min(upper, max(lower, self._noise_floor_dbfs + self.vad_snr_db))

    def _maybe_auto_finish_enrollment(self, enrollment: Enrollment) -> None:
        if not self.auto_finish_enrollment:
            return
        if enrollment.voiced_ms < self.enrollment_target_ms:
            return
        if self._enrollment_finish_task is not None:
            return

        async def finish() -> None:
            try:
                if self.enrollment is enrollment:
                    await self.finish_enrollment()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.exception("自动完成说话人注册失败 speaker=%s", enrollment.speaker_id)
                await self._publish({
                    "type": "speaker.enrollment.failed",
                    "speaker_id": enrollment.speaker_id,
                    "error": self.last_error,
                })
            finally:
                self._enrollment_finish_task = None

        self._enrollment_finish_task = asyncio.create_task(
            finish(), name=f"speaker-enroll-{enrollment.speaker_id}"
        )

    async def _complete_segment(
        self,
        *,
        pcm: bytes,
        turn_id: str,
        started_at: float,
        start_sequence: Optional[int],
        end_sequence: int,
        audio_ms: int,
        voiced_dbfs: List[float],
        playback_frames: int,
        near_end_frames: int,
        segment_ms: int,
        voiced_start_sequence: Optional[int] = None,
        voiced_end_sequence: Optional[int] = None,
        last_voice_at: Optional[float] = None,
        provisional: Optional[tuple[int, asyncio.Task]] = None,
    ) -> None:
        common = {
            "speaker_turn_id": turn_id,
            "speaker_id": None,
            "confidence": None,
            "audio_ms": audio_ms,
            "audio_start_sequence": start_sequence,
            "audio_end_sequence": end_sequence,
            "voiced_start_sequence": voiced_start_sequence,
            "voiced_end_sequence": voiced_end_sequence,
        }
        if self.timing_only:
            self._clear_evidence()
            self._filter_counts["timing_only"] += 1
            await self._publish({
                "type": "speaker.identity",
                "status": "timing_only",
                "reason": "embedding_model_disabled_for_resource_safety",
                "segment_ms": segment_ms,
                **common,
            })
            return
        if not self.profiles and not self.learning.config["enabled"]:
            self._clear_evidence()
            self._filter_counts["no_profiles"] += 1
            await self._publish({"type": "speaker.identity", "status": "no_profiles", **common})
            return

        reason, quality = self._segment_quality(
            pcm, voiced_dbfs, playback_frames, near_end_frames
        )
        if reason is not None:
            self._clear_evidence()
            self._filter_counts[reason] += 1
            await self._publish({
                "type": "speaker.identity",
                "status": "unknown",
                "reason": reason,
                "quality": quality,
                "segment_ms": segment_ms,
                **common,
            })
            return

        evidence_pcm = bytes(pcm)
        evidence_ms = len(evidence_pcm) * 1000 // (self.sample_rate * 2)
        if evidence_ms < self.min_audio_ms:
            # Never concatenate separate speaking turns. The following turn may
            # belong to another person, so pooling short clips corrupts both
            # recognition and automatic registration.
            self._clear_evidence()
            self._filter_counts["too_short"] += 1
            await self._publish({
                "type": "speaker.identity",
                "status": "insufficient_audio",
                "reason": "too_short",
                "evidence_audio_ms": evidence_ms,
                "evidence_turns": 1,
                "quality": quality,
                "segment_ms": segment_ms,
                **common,
            })
            return

        self._clear_evidence()
        reusable = (
            provisional[1]
            if provisional is not None and provisional[0] == len(pcm)
            else None
        )
        self._schedule_identification(
            evidence_pcm,
            turn_id,
            started_at,
            start_sequence,
            end_sequence,
            audio_ms,
            evidence_audio_ms=evidence_ms,
            evidence_turns=1,
            quality=quality,
            voiced_start_sequence=voiced_start_sequence,
            voiced_end_sequence=voiced_end_sequence,
            last_voice_at=last_voice_at,
            provisional_task=reusable,
        )

    def _clear_evidence(self) -> None:
        self._evidence_pcm.clear()
        self._evidence_updated_at = 0.0
        self._evidence_turns = 0

    def _segment_quality(
        self,
        pcm: bytes,
        voiced_dbfs: List[float],
        playback_frames: int,
        near_end_frames: int,
    ) -> tuple[Optional[str], Dict[str, Any]]:
        samples = np.frombuffer(pcm, dtype="<i2") if pcm else np.array([], dtype=np.int16)
        clip_ratio = float(np.mean(np.abs(samples.astype(np.int32)) >= 32700)) if samples.size else 0.0
        speech_dbfs = statistics.median(voiced_dbfs) if voiced_dbfs else -96.0
        snr_db = speech_dbfs - self._noise_floor_dbfs
        quality = {
            "snr_db": round(snr_db, 2),
            "clip_ratio": round(clip_ratio, 5),
            "playback_frames": playback_frames,
            "near_end_frames": near_end_frames,
        }
        if playback_frames and near_end_frames == 0:
            return "playback_active", quality
        if clip_ratio > self.max_clip_ratio:
            return "clipped", quality
        if snr_db < self.min_snr_db:
            return "low_snr", quality
        return None, quality

    def _match_embedding(
        self,
        embedding: List[float],
        *,
        threshold_override: Optional[float] = None,
        target_id: Optional[str] = None,
    ):
        ranked = sorted(
            ((_cosine(embedding, profile["embedding"]), profile) for profile in self.profiles.values()),
            key=lambda item: item[0],
            reverse=True,
        )
        target = self.profiles.get(target_id or "") if target_id is not None else None
        if target is not None:
            best = target
            best_score = _cosine(embedding, target["embedding"])
            competitors = [score for score, profile in ranked if profile is not target]
            second_score = competitors[0] if competitors else -1.0
        else:
            best_score, best = ranked[0] if ranked else (-1.0, {})
            second_score = ranked[1][0] if len(ranked) > 1 else -1.0
        margin = best_score - second_score
        threshold = float(
            threshold_override
            if threshold_override is not None
            else best.get("threshold", self.threshold)
        )
        # Report the gap for diagnostics and profile writes only.
        reason = "low_score" if best_score < threshold else None
        return best, best_score, margin, threshold, reason

    def _offer_near_end_window(self, frame: AudioFrame, acoustic_state: str) -> None:
        """Build exact 512 ms speaker windows from confirmed double-talk audio.

        Sound localization deliberately stops while the robot is speaking, so
        it cannot supply the normal shared window needed by the listening gate.
        These frames have already passed the echo suppressor's near-end test;
        they are used only for speaker identity and never for sound direction.
        """
        compatible = (
            self.near_end_window_enabled
            and self.ready
            and self._listening_target_id is not None
            and self.enrollment is None
            and acoustic_state == "near_end"
            and not frame.discontinuity
            and frame.sample_rate == self.sample_rate
            and frame.channels == 1
            and frame.sample_width == 2
        )
        if not compatible:
            self._near_end_window_pcm.clear()
            self._last_near_end_window_mono = float("-inf")
            return

        self._near_end_window_pcm.extend(frame.pcm)
        if len(self._near_end_window_pcm) > PCM_BYTES:
            del self._near_end_window_pcm[:-PCM_BYTES]
        if len(self._near_end_window_pcm) < PCM_BYTES:
            return

        end_mono = frame.captured_at_ns / 1_000_000_000
        if end_mono - self._last_near_end_window_mono < self.near_end_window_hop_ms / 1000:
            return
        if self._submit_realtime_window(
            pcm=bytes(self._near_end_window_pcm),
            end_mono=end_mono,
            window_id=f"near-end:{end_mono:.9f}",
            timing_source="echo_suppressed_near_end",
            azimuth_deg=None,
            required_acoustic_state="near_end",
            require_shared_receiver=False,
        ):
            self._last_near_end_window_mono = end_mono
            self._near_end_windows_submitted += 1

    def submit_shared_window(self, window: SharedAudioWindow) -> None:
        self._submit_realtime_window(
            pcm=window.pcm,
            end_mono=window.end_mono,
            window_id=window.window_id,
            timing_source="alsa_shared_capture",
            azimuth_deg=window.azimuth_deg,
            required_acoustic_state="idle",
            require_shared_receiver=True,
        )

    def _submit_realtime_window(
        self,
        *,
        pcm: bytes,
        end_mono: float,
        window_id: str,
        timing_source: str,
        azimuth_deg: Optional[float],
        required_acoustic_state: str,
        require_shared_receiver: bool,
    ) -> bool:
        now = time.monotonic()
        if ((require_shared_receiver and not self.shared_window_enabled)
                or not self.ready or not self.profiles or self.enrollment is not None
                or len(pcm) != PCM_BYTES or not 0 <= now - end_mono <= .5
                or end_mono <= self._last_shared_window_end
                or (self._shared_window_task is not None and not self._shared_window_task.done())):
            return False
        self._last_shared_window_end = end_mono
        pending = tuple(self._inference_tasks)

        def acoustic_state_is_valid() -> bool:
            # A near-end window carries the per-frame decision captured before
            # it was queued.  The global echo state may advance to the next
            # frame while BPU inference runs, so re-reading it would discard a
            # valid interruption window.  ALSA localization windows have no
            # per-frame marker and retain the race guard against playback.
            return (
                required_acoustic_state == "near_end"
                or self._acoustic_state() == required_acoustic_state
            )

        async def run():
            try:
                if pending:
                    await asyncio.gather(*pending)
                if (time.monotonic() - end_mono > .5 or self.enrollment is not None
                        or not acoustic_state_is_valid()):
                    return
                embedding, timings = await self._embed(pcm, queued_at=now)
                if (time.monotonic() - end_mono > .5 or self.enrollment is not None
                        or not acoustic_state_is_valid()):
                    return
                best, score, margin, threshold, reason = self._match_embedding(
                    embedding,
                    threshold_override=self.localized_candidate_threshold,
                    target_id=self._listening_target_id,
                )
                accepted = bool(best) and reason is None
                self._last_shared_identity = self._publish_raw({
                    "type": "speaker.identity.localized_candidate",
                    "status": "candidate" if accepted else "unknown",
                    "reason": reason,
                    "speaker_id": best["speaker_id"] if accepted else None,
                    "confidence": round(score, 4),
                    "margin": round(margin, 4),
                    "threshold": round(threshold, 4),
                    "window_id": window_id,
                    "audio_ms": WINDOW_MS,
                    "audio_start_captured_mono": end_mono - WINDOW_MS / 1000,
                    "audio_end_captured_mono": end_mono,
                    "audio_timing_source": timing_source,
                    "azimuth_deg": azimuth_deg,
                    "window_end_to_identity_ms": round((time.monotonic() - end_mono) * 1000, 3),
                    **timings,
                })
            except Exception:
                LOG.exception("realtime window speaker identification failed source=%s", timing_source)

        task = self._shared_window_task = asyncio.create_task(run(), name="speaker-shared-window")
        self._inference_tasks.add(task)
        task.add_done_callback(self._inference_tasks.discard)
        return True

    def _schedule_provisional(self, end_sequence: int) -> None:
        self._active_provisional_attempted = True
        pcm = bytes(self._active_voiced_pcm)
        reason, quality = self._segment_quality(
            pcm, self._active_voiced_dbfs, self._active_playback_frames, self._active_near_end_frames
        )
        if reason is not None:
            return
        turn_counter = self._turn_counter
        turn_id = f"speaker-{self._instance_id}-{turn_counter}"
        started_at = self._active_started_at
        start_sequence = self._active_voiced_start_sequence
        queued_at = time.monotonic()

        async def run():
            try:
                result = await self._embed(pcm, queued_at=queued_at)
                if self._active_pcm is not None and self._turn_counter == turn_counter:
                    best, score, margin, threshold, reason = self._match_embedding(result[0])
                    if best and reason is None and self.enrollment is None:
                        ready_ms = (time.monotonic() - started_at) * 1000.0
                        self._provisional_ready_ms.append(ready_ms)
                        self._publish_raw({
                            "type": "speaker.identity.provisional",
                            "speaker_turn_id": turn_id,
                            "status": "candidate",
                            "speaker_id": best["speaker_id"],
                            "confidence": round(score, 4),
                            "margin": round(margin, 4),
                            "threshold": round(threshold, 4),
                            "audio_ms": len(pcm) * 1000 // (self.sample_rate * 2),
                            "quality": quality,
                            "audio_start_sequence": start_sequence,
                            "audio_end_sequence": end_sequence,
                            "identity_ready_ms": round(ready_ms, 3),
                            **result[1],
                        })
                return result
            except Exception:
                LOG.exception("provisional speaker identification failed turn=%s", turn_id)
                return None

        task = asyncio.create_task(run(), name=f"speaker-provisional-{turn_id}")
        self._active_provisional = (len(pcm), task)
        self._inference_tasks.add(task)
        task.add_done_callback(self._inference_tasks.discard)

    def _schedule_identification(
        self,
        pcm: bytes,
        turn_id: str,
        started_at: float,
        start_sequence: Optional[int],
        end_sequence: int,
        audio_ms: int,
        *,
        evidence_audio_ms: Optional[int] = None,
        evidence_turns: int = 1,
        quality: Optional[Dict[str, Any]] = None,
        voiced_start_sequence: Optional[int] = None,
        voiced_end_sequence: Optional[int] = None,
        last_voice_at: Optional[float] = None,
        provisional_task: Optional[asyncio.Task] = None,
    ) -> None:
        queued_at = time.monotonic()

        async def run():
            try:
                result = await provisional_task if provisional_task is not None else None
                reused_embedding = result is not None
                if result is None:
                    result = await self._embed(pcm, queued_at=queued_at)
                embedding, timings = result
                best, best_score, margin, profile_threshold, decision_reason = self._match_embedding(embedding)
                verified = bool(best) and decision_reason is None
                self._filter_counts["verified" if verified else decision_reason] += 1
                ready_at = time.monotonic()
                identity_ready_ms = (ready_at - started_at) * 1000.0
                self._identity_ready_ms.append(identity_ready_ms)
                payload = {
                    "type": "speaker.identity",
                    "speaker_turn_id": turn_id,
                    "speaker_id": best["speaker_id"] if verified else None,
                    "display_name": best["display_name"] if verified else None,
                    "role": best["role"] if verified else None,
                    "status": "verified" if verified else "unknown",
                    "reason": decision_reason,
                    "confidence": round(best_score, 4),
                    "margin": round(margin, 4),
                    "threshold": round(profile_threshold, 4),
                    "audio_ms": audio_ms,
                    "evidence_audio_ms": evidence_audio_ms or audio_ms,
                    "evidence_turns": evidence_turns,
                    "quality": quality or {},
                    "audio_start_sequence": start_sequence,
                    "audio_end_sequence": end_sequence,
                    "identity_ready_ms": round(identity_ready_ms, 3),
                    **timings,
                }
                if reused_embedding:
                    payload["embedding_reused"] = True
                if last_voice_at is not None:
                    after_last_voice_ms = (ready_at - last_voice_at) * 1000.0
                    self._final_after_last_voice_ms.append(after_last_voice_ms)
                    payload["final_after_last_voice_ms"] = round(after_last_voice_ms, 3)
                # Keep known-speaker results ahead of any profile update or disk I/O.
                if verified:
                    await self._publish(payload)
                learned = None
                if self.enrollment is None:
                    previous_profiles = copy.deepcopy(self.profiles)
                    previous_candidates = self.learning.candidates.copy()
                    try:
                        learned = self.learning.observe(
                            self.profiles, embedding, best_id=best.get("speaker_id"),
                            score=best_score, margin=margin, verified=verified,
                            audio_ms=evidence_audio_ms or audio_ms, evidence_turns=evidence_turns,
                            quality=quality or {},
                            start_sequence=(voiced_start_sequence
                                            if voiced_start_sequence is not None else start_sequence),
                            end_sequence=(voiced_end_sequence
                                          if voiced_end_sequence is not None else end_sequence),
                            frame_ms=self.frame_ms,
                            threshold=profile_threshold, speaker_turn_id=turn_id,
                        )
                        if learned:
                            self._save_profiles()
                        if self.learning.last_candidate_id:
                            payload["candidate_id"] = self.learning.last_candidate_id
                        self._schedule_candidate_save()
                    except Exception as exc:
                        self.profiles = previous_profiles
                        self.learning.candidates = previous_candidates
                        learned = None
                        LOG.exception("speaker learning failed turn=%s", turn_id)
                        await self._publish({"type": "speaker.learning.failed", "error": str(exc)})
                if not verified:
                    await self._publish(payload)
                if learned:
                    await self._publish(learned)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.exception("说话人识别失败 turn=%s", turn_id)
                await self._publish({
                    "type": "speaker.identity",
                    "speaker_turn_id": turn_id,
                    "speaker_id": None,
                    "status": "failed",
                    "error": self.last_error,
                })

        task = asyncio.create_task(run(), name=f"speaker-identify-{turn_id}")
        self._inference_tasks.add(task)
        task.add_done_callback(self._inference_tasks.discard)

    async def _embed(
        self, pcm: bytes, queued_at: Optional[float] = None
    ) -> tuple[List[float], Dict[str, Any]]:
        queued_at = time.monotonic() if queued_at is None else queued_at
        loop = asyncio.get_running_loop()

        def run_embedding():
            worker_started = time.monotonic()
            embedding = self.provider.embed(pcm, self.sample_rate)
            worker_finished = time.monotonic()
            return embedding, worker_started, worker_finished

        embedding, worker_started, worker_finished = await loop.run_in_executor(
            self.executor, run_embedding
        )
        completed = time.monotonic()
        queue_wait_ms = (worker_started - queued_at) * 1000.0
        inference_ms = (worker_finished - worker_started) * 1000.0
        total_ms = (completed - queued_at) * 1000.0
        self._queue_wait_ms.append(queue_wait_ms)
        self._inference_ms.append(inference_ms)
        self._embedding_total_ms.append(total_ms)
        self._inference_count += 1
        return embedding, {
            "queue_wait_ms": round(queue_wait_ms, 3),
            "inference_ms": round(inference_ms, 3),
            "embedding_total_ms": round(total_ms, 3),
        }

    async def benchmark(self, pcm: bytes, iterations: int = 5) -> Dict[str, Any]:
        if not self.ready:
            raise RuntimeError("speaker model is not ready")
        if len(pcm) < self.sample_rate * 2:
            raise ValueError("benchmark requires at least one second of PCM")
        samples = []
        for _ in range(max(1, min(int(iterations), 50))):
            _embedding, timing = await self._embed(pcm)
            samples.append(timing["inference_ms"])
        audio_ms = len(pcm) * 1000.0 / (self.sample_rate * 2)
        return {
            "iterations": len(samples),
            "audio_ms": round(audio_ms, 3),
            "inference_ms": {
                "min": round(min(samples), 3),
                "mean": round(statistics.fmean(samples), 3),
                "p50": _percentile(samples, 0.50),
                "p95": _percentile(samples, 0.95),
                "max": round(max(samples), 3),
            },
            "realtime_factor_mean": round(statistics.fmean(samples) / audio_ms, 5),
        }

    def _publish_raw(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        event = {**payload, "occurred_at": round(time.time(), 3)}
        if event.get("type") in {
            "speaker.turn.started", "speaker.turn.ended", "speaker.identity", "speaker.identity.provisional"
        }:
            event.update(self._capture_timing.describe(
                event.get("audio_start_sequence"), event.get("audio_end_sequence")))
        self._events.append(event)
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    async def _publish(self, payload: Dict[str, Any]) -> None:
        event = self._publish_raw(payload)
        try:
            self._advance_identity_bindings(event)
        except Exception:
            # A failed name binding must never break recognition or automatic
            # registration. Persistence failures are handled per claim above.
            LOG.exception("speaker identity binding event handler failed type=%s", event.get("type"))

    def subscribe(self) -> asyncio.Queue:
        queue = asyncio.Queue(maxsize=self.event_queue_size)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def status(self) -> Dict[str, Any]:
        self._prune_binding_state(self._binding_now())
        inference = list(self._inference_ms)
        queue_wait = list(self._queue_wait_ms)
        embedding_total = list(self._embedding_total_ms)
        identity_ready = list(self._identity_ready_ms)
        ingest = list(self._ingest_us)
        return {
            "version": self.VERSION,
            "enabled": self.enabled,
            "timing_only": self.timing_only,
            "early_identification_enabled": self.early_identification_enabled,
            "shared_window": {
                "enabled": self.shared_window_enabled,
                "window_ms": WINDOW_MS,
                "last_result": self._last_shared_identity,
                "near_end_enabled": self.near_end_window_enabled,
                "near_end_hop_ms": self.near_end_window_hop_ms,
                "near_end_windows_submitted": self._near_end_windows_submitted,
            },
            "mode": "timing_only" if self.timing_only else ("identity" if self.enabled else "disabled"),
            "capture_ready": self.ready or self.timing_only,
            "ready": self.ready,
            "phase": self.phase,
            "provider": getattr(self.provider, "name", type(self.provider).__name__),
            "model": self.model,
            "profile_count": len(self.profiles),
            "listening_target": self.listening_target(),
            "enrollment": self.enrollment_status(),
            "learning": self.learning.status(),
            "identity_binding": {
                "pending": sum(c["result"]["status"] == "pending" for c in self._binding_claims.values()),
                "cached_claims": len(self._binding_claims),
                "ttl_seconds": self.IDENTITY_BINDING_TTL_SECONDS,
            },
            "input": {
                "sample_rate": self.sample_rate,
                "frame_ms": self.frame_ms,
                "total_frames": self.total_frames,
                "voiced_frames": self.voiced_frames,
                "gap_count": self.gap_count,
            },
            "latency": {
                "inference_count": self._inference_count,
                "inference_ms_p50": _percentile(inference, 0.50),
                "inference_ms_p95": _percentile(inference, 0.95),
                "queue_wait_ms_p95": _percentile(queue_wait, 0.95),
                "embedding_total_ms_p95": _percentile(embedding_total, 0.95),
                "identity_ready_ms_p95": _percentile(identity_ready, 0.95),
                "provisional_ready_ms_p50": _percentile(list(self._provisional_ready_ms), 0.50),
                "provisional_ready_ms_p95": _percentile(list(self._provisional_ready_ms), 0.95),
                "final_after_last_voice_ms_p95": _percentile(list(self._final_after_last_voice_ms), 0.95),
                "ingest_us_p95": _percentile(ingest, 0.95),
            },
            "decisions": dict(self._filter_counts),
            "evidence": {
                "cross_turn_aggregation_enabled": False,
                "buffered_audio_ms": 0,
                "buffered_turns": 0,
                "target_ms": self.evidence_target_ms,
                "max_gap_ms": self.evidence_max_gap_ms,
            },
            "thresholds": {
                "energy_dbfs": self.energy_threshold_dbfs,
                "adaptive_energy_enabled": self.adaptive_energy_enabled,
                "current_energy_dbfs": round(self._voice_threshold_dbfs(), 2),
                "energy_floor_dbfs": self.energy_floor_dbfs,
                "energy_ceiling_dbfs": self.energy_ceiling_dbfs,
                "vad_snr_db": self.vad_snr_db,
                "speaker": self.threshold,
                "localized_candidate": self.localized_candidate_threshold,
                "min_margin": 0.0,
                "binding_min_margin": self.binding_min_margin,
                "min_audio_ms": self.min_audio_ms,
                "min_snr_db": self.min_snr_db,
                "max_clip_ratio": self.max_clip_ratio,
                "noise_floor_dbfs": round(self._noise_floor_dbfs, 2),
                "enrollment_target_ms": self.enrollment_target_ms,
                "enrollment_min_samples": self.enrollment_min_samples,
                "auto_finish_enrollment": self.auto_finish_enrollment,
            },
            "last_error": self.last_error,
            "recent_events": list(self._events)[-10:],
        }
