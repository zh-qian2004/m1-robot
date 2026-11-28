#!/usr/bin/env python3
"""Bounded synthetic Localizer benchmark; no microphone, playback or services."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import time
import wave

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from localization.dsp import Localizer
from localization.noise_profile import build_profile_from_wav


def synthetic_pcm(arrivals, count=1024):
    size = count * 8
    spectrum = np.fft.rfft(np.random.default_rng(871).standard_normal(size))
    frequencies = np.fft.rfftfreq(size)
    spectrum[(frequencies < 350/16000) | (frequencies > 3200/16000)] = 0
    channels = [np.fft.irfft(spectrum * np.exp(-2j*np.pi*frequencies*d), n=size)
                for d in arrivals]
    values = np.column_stack(channels)[count*3:count*4]
    return values * (0.12 / np.sqrt(np.mean(values**2)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--frames", type=int, default=100)
    args = parser.parse_args(argv)
    if not 10 <= args.frames <= 300:
        parser.error("--frames must be between 10 and 300")
    if args.output.exists():
        parser.error("output already exists")
    geometry = {"schema": "m1-localization-srp-geometry/v1", "sample_rate": 16000,
                "channel_indices": [0, 2, 3], "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
                "geometry_source": "Operator approximate ports; synthetic benchmark only",
                "microphones_m": [[0,0,0],[.05,.03,0],[.05,-.03,0]],
                "channel_delay_samples": [0,0,0], "azimuth_step_deg": 3,
                "elevation_grid_deg": [0,10,20,30,40,50,60]}
    with tempfile.TemporaryDirectory(prefix="srp-synthetic-") as directory:
        path = Path(directory) / "noise.wav"
        quiet = np.random.default_rng(491).integers(-6,7,(24*1024,6),dtype=np.int16)
        with wave.open(str(path), "wb") as target:
            target.setparams((6,2,16000,0,"NONE","not compressed"))
            target.writeframes(quiet.astype("<i2").tobytes())
        profile = build_profile_from_wav(path)
    az, el = np.radians([-33,40])
    direction = [np.cos(el)*np.cos(az),np.cos(el)*np.sin(az),np.sin(el)]
    pcm = synthetic_pcm(-np.asarray(geometry["microphones_m"]) @ direction * 16000/343)
    results = []
    for mode in ("off", "two_equal_bands_v1"):
        engine = Localizer({"sample_rate":16000,"frame_samples":1024,"channel_indices":[0,2,3],
                           "noise_profile":profile,"spectral_smoothing_frames":12,
                           "temporal_confirmation_frames":2,"min_level_dbfs":-62,"min_snr_db":6,
                           "calibrated":True,"srp_phat_model":{**geometry,"frequency_consistency":mode}})
        cold, durations, cpu_durations, reasons = [], [], [], Counter()
        for index in range(24 + args.frames):
            cpu_start, start = time.process_time_ns(), time.perf_counter_ns()
            output = engine.process(pcm)
            elapsed = (time.perf_counter_ns()-start)/1e6
            cpu_elapsed = (time.process_time_ns()-cpu_start)/1e6
            if index < 24:
                cold.append(elapsed)
            else:
                durations.append(elapsed)
                cpu_durations.append(cpu_elapsed)
                reasons[output["reason"] or "valid"] += 1
        results.append({"frequency_consistency":mode,"estimator_version":engine.estimator_version,
                        "first_scored_call_ms":cold[11],"cold_ms":cold,
                        "median_ms":float(np.median(durations)),"p95_ms":float(np.percentile(durations,95)),
                        "p99_ms":float(np.percentile(durations,99)),"max_ms":max(durations),
                        "cpu_median_ms":float(np.median(cpu_durations)),
                        "over_64ms":sum(t>64 for t in durations),"frames":args.frames,
                        "steering_bytes":engine._srp.steering_cache_bytes,
                        "reasons":dict(reasons),"wall_times_ms":durations,"cpu_times_ms":cpu_durations})
    sources = [Path(__file__), *sorted((ROOT / "src/localization").glob("*.py"))]
    report = {"schema":"m1-synthetic-srp-runtime-benchmark/v1",
              "created_at":datetime.now(timezone.utc).isoformat(),"real_audio_read":False,
              "recording_started":False,"model_deployed":False,
              "environment":{"python":sys.version,"platform":platform.platform(),"machine":platform.machine(),
                             "numpy":np.__version__,"cpu_count":os.cpu_count(),
                             "load":os.getloadavg() if hasattr(os,"getloadavg") else None,
                             "thread_environment":{k:os.environ.get(k) for k in
                                ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS"]}},
              "source_sha256":{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sources},
              "frame_budget_ms":64,"averaging_frames":12,"results":results,
              "limitations":["Synthetic repeated frame; no capture/network overhead or accuracy measurement.",
                             "Wall timing includes current competing load; CPU and wall timing reported separately.",
                             "First scored frame includes cache construction; no service configuration is changed."]}
    with args.output.open("x", encoding="utf-8") as target:
        json.dump(report,target,indent=2,allow_nan=False)
        target.write("\n")
    print(json.dumps([{k:v for k,v in r.items() if k not in ("cold_ms","wall_times_ms","cpu_times_ms")}
                      for r in results]))


if __name__ == "__main__":
    main()
