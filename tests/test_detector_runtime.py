"""The runtime refuses detectors for checks the knowledge doesn't have."""

from __future__ import annotations

import dataclasses

import pytest

from core.detectors import DetectorRefused, run_detector, validate
from payments.detectors import DETECTORS
from payments.sources import FixtureSource
from tests.conftest import FIXTURE

CFS_PAID = DETECTORS["cfs-paid-means-paydb-paid"]


def run(detector, bundle, as_of):
    return run_detector(detector, bundle, FixtureSource(FIXTURE), as_of, {"files": []})


def test_every_detector_matches_the_knowledge(bundle):
    for detector in DETECTORS.values():
        validate(detector, bundle)


def test_unknown_check_is_refused(bundle, as_of):
    with pytest.raises(DetectorRefused, match="not in the bundle"):
        run(dataclasses.replace(CFS_PAID, check_id="no-such-check"), bundle, as_of)


CMAP_FILE = "settlement file with the CMAP (name not recorded)"


def test_replay_gives_identical_results(bundle, as_of):
    for detector in DETECTORS.values():
        runs = [run_detector(detector, bundle, FixtureSource(FIXTURE), as_of, {"files": [CMAP_FILE]}) for _ in (1, 2)]
        assert runs[0] == runs[1]
        if detector.check_id in ("cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"):  # the checks REG11868556 fails
            assert runs[0].findings


def test_failure_mid_run_returns_no_partial_result(bundle, as_of):
    calls = []

    def inspect(ctx, entity):
        calls.append(entity)
        raise RuntimeError("source broke part way")

    detector = dataclasses.replace(CFS_PAID, inspect=inspect)
    with pytest.raises(RuntimeError):
        run_detector(detector, bundle, FixtureSource(FIXTURE), as_of, {"files": [CMAP_FILE]})
    assert calls  # it failed while inspecting, and nothing was returned to store
