import json
import os
import sys

import numpy as np
import pytest
import torch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from biohash import Config, run_suite, summarise  # noqa: E402
from biohash.data import index_dataset, make_split  # noqa: E402
from biohash.metrics import eer, far_frr_curve, hamming_matrix, subject_bootstrap_eer, verification_report  # noqa: E402
from biohash.synthetic import make_synthetic  # noqa: E402


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    return make_synthetic(str(tmp_path_factory.mktemp("mm")), n_subjects=20, faces_per_subject=6)


def test_subject_split_is_disjoint(data):
    subs = index_dataset(data)
    sp = make_split(subs, "subject", seed=3)
    assert not set(sp.train_subjects) & set(sp.test_subjects)
    assert not set(sp.train_subjects) & set(sp.val_subjects)
    assert {r[2] for r in sp.test} == set(sp.test_subjects)
    assert make_split(subs, "subject", seed=3).manifest() == sp.manifest()  # deterministic


def test_image_split_shares_subjects_not_images(data):
    sp = make_split(index_dataset(data), "image", seed=0)
    tr = {r[0] for r in sp.train}
    te = {r[0] for r in sp.test}
    assert not tr & te
    assert {r[2] for r in sp.train} == {r[2] for r in sp.test}
    assert any("fingerprint" in n for n in sp.notes)
    from collections import Counter
    assert min(Counter(r[2] for r in sp.test).values()) >= 2  # genuine pairs exist for every person


def test_metrics_perfect_and_random():
    codes = np.array([[0] * 8, [0] * 8, [1] * 8, [1] * 8])
    labels = np.array([0, 0, 1, 1])
    r = verification_report(codes, labels, (2,))
    assert r["EER"] == 0.0 and r["FAR@tau=2"] == 0.0 and r["FRR@tau=2"] == 0.0
    D = hamming_matrix(codes)
    assert D[0, 2] == 8 and D[0, 1] == 0
    rng = np.random.default_rng(0)
    gen = rng.integers(0, 128, 5000)
    imp = rng.integers(0, 128, 5000)
    e, _ = eer(gen, imp, 128)
    assert 0.4 < e < 0.6
    _, far, frr = far_frr_curve(gen, imp, 128)
    assert far[-1] == 1.0 and frr[-1] == 0.0


def test_bootstrap_ci_contains_point():
    rng = np.random.default_rng(1)
    centers = rng.integers(0, 2, (15, 64))
    codes = np.concatenate([np.where(rng.random((5, 64)) < 0.1, 1 - c, c) for c in centers])
    labels = np.repeat(np.arange(15), 5)
    point = verification_report(codes, labels)["EER"]
    ci = subject_bootstrap_eer(codes, labels, n_boot=200)["EER"]
    assert ci[0] <= point + 1e-9 and point - 1e-9 <= ci[1] + 0.05


def test_suite_end_to_end_and_resume(data, tmp_path):
    torch.set_num_threads(2)
    base = Config(data_root=data, out_dir=str(tmp_path), epochs=2, batch_size=8, k_per_subject=2,
                  pretrained=False, image_size=32, n_boot=50, num_workers=0, eval_every=1, amp=False)
    res = run_suite(base, ["proposed", "paper_loss", "fingerprint_only", "untrained"], ["subject", "image"], [0, 1],
                    checkpoint_for=("proposed", "subject", 0))
    assert len(res) == 16
    run = tmp_path / "subject" / "proposed" / "seed0"
    for f in ("config.json", "environment.json", "split_manifest.json", "history.csv", "metrics.json",
              "model_backend.pth", "model_backend.pth.sha256"):
        assert (run / f).exists(), f
    m = json.loads((run / "metrics.json").read_text())
    assert 0.0 <= m["test"]["EER"] <= 1.0 and m["test_bootstrap_ci95"]["EER"] is not None
    ck = torch.load(run / "model_backend.pth", weights_only=False)
    assert ck["format"] == "biohash-v1" and not any(k.startswith("margin_head") for k in ck["state_dict"])
    rows = summarise(str(tmp_path))
    assert len(rows) == 8 and (tmp_path / "results_summary.csv").exists()
    again = run_suite(base, ["proposed"], ["subject"], [0])  # resumes: must not retrain
    assert again[0]["test"]["EER"] == m["test"]["EER"]
