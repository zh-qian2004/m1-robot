import importlib.util
from pathlib import Path
import numpy as np


spec = importlib.util.spec_from_file_location("channel_audit",Path(__file__).resolve().parents[1]/"scripts/audit-localization-channel-response.py")
AUDIT = importlib.util.module_from_spec(spec)
spec.loader.exec_module(AUDIT)


def test_circular_fit_recovers_known_delay_and_polarity_without_unwrap():
    frequency = np.fft.rfftfreq(2048,1/16000)
    frequency = frequency[(frequency>=400)&(frequency<=3800)]
    delays, polarity = np.array([0.,.375,-.625]),np.array([1,-1,1])
    pair_delay = np.array([delays[i]-delays[j] for i,j in AUDIT.PAIRS])
    pair_polarity = np.array([polarity[i]*polarity[j] for i,j in AUDIT.PAIRS])
    residual = pair_polarity[:,None]*np.exp(-2j*np.pi*pair_delay[:,None]*frequency/16000)
    data = np.repeat(residual[None,:,:],4,axis=0)
    correction, fitted, signs = AUDIT.fixed_delay_fit(data,np.ones_like(data.real),frequency)
    np.testing.assert_allclose(fitted,delays,atol=1e-12)
    assert signs == polarity.tolist()
    assert AUDIT.score(residual,np.ones_like(residual.real),correction)["weighted_abs_phase_deg"]<1e-10
