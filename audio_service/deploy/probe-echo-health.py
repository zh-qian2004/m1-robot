#!/usr/bin/env python3
"""Print compact health information for the two robot audio processes."""
from __future__ import annotations

import json
import urllib.request


def load(port: int):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as response:
        return json.load(response)


main = load(8091)
audio_input = load(8093)
print(json.dumps({
    "main": {
        "status": main.get("status"),
        "version": main.get("version"),
        "input_online": main.get("input", {}).get("online"),
        "input_dropped": main.get("input", {}).get("input_dropped"),
        "output_phase": main.get("output", {}).get("phase"),
        "echo_reference": main.get("output", {}).get("echo_reference"),
    },
    "input": {
        "status": audio_input.get("status"),
        "version": audio_input.get("version"),
        "online": audio_input.get("input", {}).get("online"),
        "output_rate_hz": audio_input.get("input", {}).get("output_rate_hz"),
        "input_dropped": audio_input.get("input", {}).get("input_dropped"),
        "echo_suppression": audio_input.get("input", {}).get("echo_suppression"),
    },
}, ensure_ascii=False, indent=2))
