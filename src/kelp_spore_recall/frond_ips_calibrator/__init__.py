"""Public facade for frond_ips_calibrator subpackage."""

from kelp_spore_recall.frond_ips_calibrator.contracts import (
    CalibratedCandidate,
    CalibrationOutcome,
    CalibrationParams,
)
from kelp_spore_recall.frond_ips_calibrator.service import (
    FrondIpsCalibratorService,
    compute_expected_calibration_error,
    compute_ips_weight,
    decimal_reference_logsumexp_softmax,
    helmholtz_free_energy,
    shifted_logsumexp,
    shifted_softmax,
)

__all__ = [
    "CalibratedCandidate",
    "CalibrationOutcome",
    "CalibrationParams",
    "FrondIpsCalibratorService",
    "compute_expected_calibration_error",
    "compute_ips_weight",
    "decimal_reference_logsumexp_softmax",
    "helmholtz_free_energy",
    "shifted_logsumexp",
    "shifted_softmax",
]
