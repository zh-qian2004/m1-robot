"""Partial inverse DFT must preserve the original oversampled GCC values."""
import numpy as np
import pytest

from localization.srp_phat import SrpPhatModel
from m1_localization_test_fixtures import (
    srp_engine as engine,
    srp_geometry as geometry,
    srp_spectra as spectra,
)


@pytest.mark.parametrize("count",[256,512,1024,2048])
def test_physical_lag_samples_match_full_irfft(profile,count):
    localizer = engine(profile)
    parameters = localizer._window_parameters(count)
    nfft, mask = parameters["nfft"], parameters["mask"]
    rng = np.random.default_rng(count)
    phat = rng.normal(size=nfft//2+1)+1j*rng.normal(size=nfft//2+1)
    phat[~mask] = 0
    full = np.fft.irfft(phat,n=nfft*localizer.interpolation)*localizer.interpolation
    if "local_phat_kernels" not in parameters:
        assert sum({len(lag) for lag,_ in parameters["pairs"]})*int(mask.sum())*16>4*1024*1024
        return  # Bounded cache intentionally falls back to the original FFT.
    for kernel,(_,indices) in zip(parameters["local_phat_kernels"],parameters["pairs"]):
        np.testing.assert_allclose((kernel@phat[mask]).real,full[indices],atol=3e-15,rtol=1e-12)
    assert sum(k.nbytes for k in {id(k):k for k in parameters["local_phat_kernels"]}.values())<=4*1024*1024


def test_cache_switch_replaces_the_old_window(profile):
    localizer = engine(profile)
    first = localizer._window_parameters(1024)
    assert localizer._window_parameters(1024) is first
    second = localizer._window_parameters(512)
    assert second is not first
    assert localizer._window_parameters(512) is second


@pytest.mark.parametrize("azimuth,elevation",[(-177,0),(-60,40),(0,30),(90,60)])
def test_winner_only_diagnostics_preserve_all_scores_and_winner_evidence(azimuth,elevation):
    config = geometry(frequency_consistency="two_equal_bands_v1")
    inputs = spectra(config,azimuth,elevation,nfft=2048)
    scorer = SrpPhatModel(config)
    full_scores,full = scorer.score(*inputs,nfft=2048,sample_rate=16000)
    lazy_scores,lazy = scorer.score(*inputs,nfft=2048,sample_rate=16000,details_for_best_only=True)
    np.testing.assert_array_equal(full_scores,lazy_scores)
    winner = int(np.argmax(full_scores))
    assert lazy[winner] == full[winner]
    assert sum(item is not None for item in lazy) == 1
