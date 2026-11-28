#!/usr/bin/env python3
"""Leave-one-direction-out fixed response audit of a legacy DEVELOPMENT set.

Fits circular spectra directly, never unwrapped phase. Does not produce an
activation model or accept verification/development collection indexes as a
legacy steering set. Unknown source height makes delay estimates conditional.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import wave

import numpy as np

PAIRS = ((0,1),(0,2),(1,2))
FS, NFFT, FRAME = 16000, 2048, 1024


def spectrum(path):
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(),source.getnchannels(),source.getsampwidth()) != (FS,6,2):
            raise ValueError("Expected 16 kHz six-channel PCM16")
        audio = np.frombuffer(source.readframes(source.getnframes()),dtype="<i2").reshape(-1,6)[:,[0,2,3]]/32768
    count = len(audio)//FRAME
    blocks = audio[:count*FRAME].reshape(count,FRAME,3)
    blocks = (blocks-blocks.mean(axis=1,keepdims=True))*np.hanning(FRAME)[None,:,None]
    spectra = np.fft.rfft(blocks,n=NFFT,axis=1)
    power = (abs(spectra)**2).mean(axis=0)
    cross = np.array([(spectra[:,:,i]*spectra[:,:,j].conj()).mean(axis=0) for i,j in PAIRS])
    return power, cross


def score(residual, weights, correction):
    corrected = residual * np.conj(correction)
    total = weights.sum()
    return {"weighted_cosine":float((weights*corrected.real).sum()/total),
            "weighted_abs_phase_deg":float((weights*abs(np.angle(corrected,deg=True))).sum()/total)}


def fixed_delay_fit(residual, weights, frequency):
    # Fixed search bounds/step declare an electronic-delay diagnostic, not a
    # phone-label tuning sweep. Every fold excludes its held-out direction.
    offsets = np.arange(-128,129)/16
    integer = np.arange(-128,129)
    delta = np.arange(-256,257)/16
    spectrum_sum = (residual*weights).sum(axis=0)
    curves = np.real(spectrum_sum @ np.exp(2j*np.pi*frequency[:,None]*delta/FS))
    indices = [-integer[:,None]+np.zeros((1,len(integer)),dtype=int)+256,
               -integer[None,:]+np.zeros((len(integer),1),dtype=int)+256,
               integer[:,None]-integer[None,:]+256]
    best = None
    for g1,g2 in [(1,1),(-1,1),(1,-1),(-1,-1)]:
        signs = np.array([g1,g2,g1*g2])
        surface = sum(signs[k]*curves[k][indices[k]] for k in range(3))
        index = np.unravel_index(np.argmax(surface),surface.shape)
        value = float(surface[index])
        if best is None or value > best[0]:
            best = (value,[0.,float(offsets[index[0]]),float(offsets[index[1]])],[1,g1,g2])
    _, delays, polarity = best
    pair_delays = np.array([delays[i]-delays[j] for i,j in PAIRS])
    pair_polarity = np.array([polarity[i]*polarity[j] for i,j in PAIRS])
    correction = pair_polarity[:,None]*np.exp(-2j*np.pi*pair_delays[:,None]*frequency/FS)
    return correction, delays, polarity


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session",required=True,type=Path)
    parser.add_argument("--geometry",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    args = parser.parse_args(argv)
    if args.output.exists(): parser.error("output exists")
    index_path = args.session/"steering-dataset.json"
    data = json.loads(index_path.read_text(encoding="utf-8"))
    if data.get("schema") != "m1-localization-steering-dataset/v1":
        raise ValueError("Only legacy development steering datasets are accepted")
    if (args.session/"verification-dataset.json").exists():
        raise ValueError("Refusing verification dataset")
    model = json.loads(args.geometry.read_text(encoding="utf-8"))
    positions = np.asarray(model["microphones_m"])
    frequency = np.fft.rfftfreq(NFFT,1/FS)
    selected = (frequency>=400)&(frequency<=3800)
    frequency = frequency[selected]
    power_noise,_ = spectrum(args.session/data["silence_wav"])
    power_noise = power_noise[selected]
    residuals, weights, labels, hashes = [], [], [], {}
    for item in data["recordings"]:
        name = item["wav_path"]
        if Path(name).name != name: raise ValueError("Unsafe WAV path")
        path = args.session/name
        power,cross = spectrum(path)
        power,cross = power[selected],cross[:,selected]
        mag = abs(cross)
        reliability = np.clip(1-power_noise/np.maximum(power,1e-30),0,1)
        coherence = np.array([mag[k]**2/np.maximum(power[:,i]*power[:,j],1e-30) for k,(i,j) in enumerate(PAIRS)])
        weight = np.array([np.sqrt(reliability[:,i]*reliability[:,j]) for i,j in PAIRS])
        weight *= np.clip((coherence-.1)/.8,0,1)
        az = np.radians(item["azimuth_deg"])
        direction = [np.cos(az),np.sin(az),0.]
        delays = np.array([(positions[j]-positions[i])@direction*FS/343 for i,j in PAIRS])
        residuals.append(cross/np.maximum(mag,1e-30)*np.exp(2j*np.pi*delays[:,None]*frequency/FS))
        weights.append(weight)
        labels.append({"wav_path":name,"azimuth_deg":item["azimuth_deg"]})
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    residuals,weights = np.array(residuals),np.array(weights)
    if len(set(t["azimuth_deg"] for t in labels)) != len(labels) or len(labels)<4:
        raise ValueError("Need distinct development directions for leave-one-direction-out audit")
    folds=[]
    for held in range(len(labels)):
        train = np.arange(len(labels)) != held
        fixed,delays,polarity = fixed_delay_fit(residuals[train],weights[train],frequency)
        circular_sum = (residuals[train]*weights[train]).sum(axis=0)
        flexible = circular_sum/np.maximum(abs(circular_sum),1e-30)
        folds.append({**labels[held],"zero_offset":score(residuals[held],weights[held],1),
                      "fixed_delay_polarity":score(residuals[held],weights[held],fixed),
                      "flexible_pair_frequency_response":score(residuals[held],weights[held],flexible),
                      "fitted_channel_delay_samples":delays,"fitted_channel_polarity":polarity})
    summary = {method:{metric:float(np.mean([fold[method][metric] for fold in folds]))
                       for metric in ["weighted_cosine","weighted_abs_phase_deg"]}
               for method in ["zero_offset","fixed_delay_polarity","flexible_pair_frequency_response"]}
    result={"schema":"m1-development-channel-response-audit/v1","created_at":datetime.now(timezone.utc).isoformat(),
            "source":str(args.session.resolve()),"source_sha256":hashes,"directions":len(folds),
            "frequency_hz":[400,3800],"summary_equal_weight_directions":summary,"folds":folds,
            "recording_started":False,"verification_audio_used":False,"deployable_model_generated":False,
            "limitations":["Only historical development audio; one accepted recording per direction, no independent room/day validation.",
                           "Source height/precise XYZ absent; assumed horizontal plane wave and approximate measured port geometry.",
                           "Flexible pair-frequency response is a generous diagnostic and need not correspond to three physical channel filters.",
                           "Fitted delay/polarity can absorb directional acoustic response and unknown geometry; not measured electronics.",
                           "Cosine/phase residual is model agreement, not direction accuracy."]}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open("x",encoding="utf-8") as target: json.dump(result,target,indent=2)
    print(json.dumps(summary))
    print(args.output)


if __name__ == "__main__":
    main()
