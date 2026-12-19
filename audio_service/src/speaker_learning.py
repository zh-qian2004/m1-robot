"""Bounded, conservative online speaker templates. Stores embeddings, never PCM."""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from collections import Counter


def normalise(vector):
    norm = math.sqrt(sum(float(v) ** 2 for v in vector))
    if norm <= 1e-12 or not math.isfinite(norm):
        raise ValueError("invalid speaker embedding")
    return [float(v) / norm for v in vector]


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b)) if len(a) == len(b) else -1.0


def centre(vectors):
    return normalise([sum(v[i] for v in vectors) / len(vectors) for i in range(len(vectors[0]))])


class SpeakerLearning:
    def __init__(self, config):
        self.config = {
            "enabled": False, "auto_register": True, "auto_enhance": True,
            "min_audio_ms": 800, "min_snr_db": 15.0, "max_clip_ratio": 0.001,
            "unknown_max_score": 0.45, "candidate_similarity": 0.55,
            "candidate_margin": 0.10, "min_samples": 5, "target_audio_ms": 5000,
            "candidate_ttl_seconds": 3600, "max_candidates": 32, "max_profiles": 100,
            "enhance_threshold": 0.60, "enhance_margin": 0.12,
            "enhance_cooldown_seconds": 30, "max_samples": 12,
            "update_weight": 0.05, "min_anchor_similarity": 0.90,
            "history_limit": 5,
            **(config or {}),
        }
        c = self.config
        for key, minimum in (("min_samples", 2), ("max_candidates", 1),
                             ("max_profiles", 1), ("max_samples", 1), ("history_limit", 1)):
            c[key] = max(minimum, int(c[key]))
        c["candidate_max_samples"] = max(1, int(c.get("candidate_max_samples", c["max_samples"])))
        c["update_weight"] = min(0.10, max(0.001, float(c["update_weight"])))
        self.candidates = {}
        self.counts = Counter()
        self.last_candidate_id = None
        self.dirty = False

    def expire(self, now):
        expired = [key for key, item in self.candidates.items()
                   if now - item["updated_at"] > self.config["candidate_ttl_seconds"]]
        for key in expired:
            del self.candidates[key]
        if expired:
            self.dirty = True

    def restore(self, path, model):
        if not path.is_file():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["model"] != model:
            self.dirty = True
            return
        restored = {}
        for key, item in data["candidates"].items():
            samples = item["samples"]
            if (not samples or len(samples) > self.config["candidate_max_samples"]
                    or any(len(v) != model["dimension"] for v in samples)):
                continue
            # Frame sequences start over when the input process restarts.
            restored[key] = {**item, "last_end": None, "centre": centre(samples)}
        self.candidates = restored
        self.expire(time.time())

    @staticmethod
    def save(path, model, candidates):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        try:
            with open(temporary, "w", encoding="utf-8",
                      opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
                json.dump({"model": model, "candidates": candidates}, handle,
                          separators=(",", ":"), allow_nan=False)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def observe(self, profiles, embedding, *, best_id, score, margin, verified,
                audio_ms, evidence_turns, quality, start_sequence, end_sequence,
                sample_rate=16000, frame_ms=20, threshold=0.3, now=None, speaker_turn_id=None):
        c = self.config
        self.last_candidate_id = None
        if not c["enabled"]:
            return None
        now = time.time() if now is None else now
        self.expire(now)
        # Accumulated short turns may contain multiple people; learning only uses
        # a single sufficiently long segment with explicit acoustic provenance.
        min_audio = c["min_audio_ms"] if verified else c.get("candidate_min_audio_ms", c["min_audio_ms"])
        min_snr = c["min_snr_db"] if verified else c.get("candidate_min_snr_db", c["min_snr_db"])
        if (audio_ms < min_audio or evidence_turns != 1
                or quality.get("playback_frames") != 0
                or quality.get("snr_db", -100) < min_snr
                or quality.get("clip_ratio", 1) > c["max_clip_ratio"]):
            self.counts["quality_rejected"] += 1
            return None
        embedding = normalise(embedding)
        if verified and c["auto_enhance"] and best_id in profiles:
            profile = profiles[best_id]
            if (score < max(c["enhance_threshold"], threshold + 0.15)
                    or margin < max(c["enhance_margin"], 0.0)
                    or now - profile.get("last_enhanced_at", 0) < c["enhance_cooldown_seconds"]):
                self.counts["enhance_rejected"] += 1
                return None
            anchor = profile.get("anchor_embedding", profile["embedding"])
            weight = c["update_weight"]
            proposed = normalise([(1 - weight) * a + weight * b
                                  for a, b in zip(profile["embedding"], embedding)])
            if cosine(proposed, anchor) < c["min_anchor_similarity"]:
                self.counts["drift_rejected"] += 1
                return None
            history = list(profile.get("learning_history", []))
            history.append({key: profile.get(key) for key in (
                "embedding", "learning_samples", "revision", "updated_at",
                "last_enhanced_at", "enhancement_count")})
            profile["learning_history"] = history[-c["history_limit"]:]
            profile["anchor_embedding"] = list(anchor)
            profile["embedding"] = proposed
            profile["learning_samples"] = (profile.get("learning_samples", []) + [embedding])[-c["max_samples"]:]
            profile["revision"] = profile.get("revision", 1) + 1
            profile["enhancement_count"] = profile.get("enhancement_count", 0) + 1
            profile["last_enhanced_at"] = profile["updated_at"] = now
            self.counts["enhanced"] += 1
            return {"type": "speaker.enhanced", "speaker_id": best_id, "revision": profile["revision"]}
        if verified or not c["auto_register"] or score > min(c["unknown_max_score"], threshold - 0.05):
            return None
        ranked = sorted(((cosine(embedding, value["centre"]), key)
                         for key, value in self.candidates.items()), reverse=True)
        if ranked and ranked[0][0] >= c["candidate_similarity"]:
            if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < c["candidate_margin"]:
                self.counts["ambiguous_candidate"] += 1
                return None
            key = ranked[0][1]
        else:
            # Borderline matches stay unresolved rather than fragmenting one voice.
            if ranked and ranked[0][0] >= c["candidate_similarity"] - 0.10:
                return None
            if len(self.candidates) >= c["max_candidates"]:
                oldest = min(self.candidates, key=lambda k: self.candidates[k]["updated_at"])
                del self.candidates[oldest]
            key = "candidate-" + uuid.uuid4().hex[:12]
            self.candidates[key] = {"samples": [], "audio_ms": 0, "updated_at": now, "last_end": None, "evidence": []}
        candidate = self.candidates[key]
        # Require a silence gap between accepted samples, excluding max-length
        # chunks of the same continuous utterance and duplicate segment delivery.
        if candidate["last_end"] is not None and (start_sequence is None
                or (start_sequence - candidate["last_end"]) * frame_ms < 400):
            return None
        if len(candidate["samples"]) >= c["candidate_max_samples"]:
            return None
        # Replace records so a background writer can safely retain a shallow snapshot.
        samples = candidate["samples"] + [embedding]
        candidate = self.candidates[key] = {
            "samples": samples, "centre": centre(samples),
            "updated_at": now, "last_end": end_sequence,
            "audio_ms": candidate["audio_ms"] + audio_ms,
            "evidence": candidate["evidence"] + ([str(speaker_turn_id)] if speaker_turn_id else []),
        }
        self.last_candidate_id = key
        self.dirty = True
        if len(candidate["samples"]) < c["min_samples"] or candidate["audio_ms"] < c["target_audio_ms"]:
            self.counts["candidate_sample"] += 1
            return None
        centroid = candidate["centre"]
        if any(cosine(centroid, p["embedding"]) > min(c["unknown_max_score"], threshold - 0.05)
               for p in profiles.values()) or len(profiles) >= c["max_profiles"]:
            return None
        speaker_id = "guest-" + uuid.uuid4().hex[:12]
        profiles[speaker_id] = {
            "speaker_id": speaker_id, "display_name": speaker_id, "role": "guest",
            "embedding": centroid, "anchor_embedding": centroid,
            "learning_samples": candidate["samples"][-c["max_samples"]:],
            "created_at": now, "updated_at": now, "source": "automatic",
            "sample_count": len(candidate["samples"]), "voiced_ms": candidate["audio_ms"],
            "revision": 1, "enhancement_count": 0,
        }
        evidence = list(candidate["evidence"])
        del self.candidates[key]
        self.counts["registered"] += 1
        return {"type": "speaker.auto_registered", "speaker_id": speaker_id, "candidate_id": key,
                "role": "guest", "sample_count": profiles[speaker_id]["sample_count"],
                "evidence": evidence}

    def status(self):
        return {"config": dict(self.config), "counts": dict(self.counts),
                "candidates": [{"id": key, "sample_count": len(v["samples"]),
                                "audio_ms": v["audio_ms"], "updated_at": v["updated_at"]}
                               for key, v in self.candidates.items()]}
