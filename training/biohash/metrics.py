"""Verification metrics on binary codes: FAR / FRR / EER, TAR@FAR, AUC, and 95% CIs.

Convention (same as the deployed app): accept when Hamming distance <= tau.
  FAR(tau) = share of impostor pairs with distance <= tau
  FRR(tau) = share of genuine  pairs with distance  > tau
All genuine pairs and all impostor pairs of the evaluation set are used (no sampling).
"""
from __future__ import annotations

import math
from typing import Dict, Sequence

import numpy as np


def hamming_matrix(B: np.ndarray) -> np.ndarray:
    """B: [N, bits] in {0,1}. Returns [N, N] Hamming distances (int32)."""
    B = B.astype(np.int32)
    return B @ (1 - B).T + (1 - B) @ B.T


def pair_scores(D: np.ndarray, labels: np.ndarray):
    """Split the upper triangle of a distance matrix into genuine / impostor scores.
    Also returns the subject index (pair owner) for each score, used by the bootstrap."""
    iu, ju = np.triu_indices(len(labels), k=1)
    same = labels[iu] == labels[ju]
    d = D[iu, ju]
    return d[same], d[~same], (labels[iu][same],), (labels[iu][~same], labels[ju][~same])


def far_frr_curve(gen: np.ndarray, imp: np.ndarray, max_d: int):
    t = np.arange(0, max_d + 1)
    g = np.bincount(gen.astype(np.int64), minlength=max_d + 1)[: max_d + 1]
    i = np.bincount(imp.astype(np.int64), minlength=max_d + 1)[: max_d + 1]
    far = np.cumsum(i) / max(len(imp), 1)
    frr = 1.0 - np.cumsum(g) / max(len(gen), 1)
    return t, far, frr


def eer(gen, imp, max_d):
    """EER with linear interpolation between the two integer thresholds that bracket FAR = FRR."""
    t, far, frr = far_frr_curve(gen, imp, max_d)
    diff = far - frr  # increasing in t
    k = int(np.argmax(diff >= 0)) if (diff >= 0).any() else len(t) - 1
    if k == 0 or diff[k] == 0:
        return float((far[k] + frr[k]) / 2), int(t[k])
    a, b = diff[k - 1], diff[k]
    w = -a / (b - a)
    e = (1 - w) * (far[k - 1] + frr[k - 1]) / 2 + w * (far[k] + frr[k]) / 2
    return float(e), int(t[k] if w >= 0.5 else t[k - 1])


def tar_at_far(gen, imp, max_d, target):
    t, far, frr = far_frr_curve(gen, imp, max_d)
    ok = np.where(far <= target)[0]
    if len(ok) == 0:
        return 0.0, -1
    k = ok[-1]
    return float(1 - frr[k]), int(t[k])


def auc_from_scores(gen, imp):
    """ROC AUC with similarity = -distance (Mann-Whitney U, ties count half)."""
    from scipy.stats import rankdata
    s = np.concatenate([-gen, -imp]).astype(np.float64)
    r = rankdata(s)
    n1, n0 = len(gen), len(imp)
    return float((r[:n1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0)) if n1 and n0 else float("nan")


def verification_report(codes: np.ndarray, labels: np.ndarray, taus: Sequence[int] = (15,)) -> Dict:
    bits = codes.shape[1]
    D = hamming_matrix(codes)
    gen, imp, _, _ = pair_scores(D, labels)
    if len(gen) == 0 or len(imp) == 0:
        raise ValueError(f"cannot evaluate: {len(gen)} genuine and {len(imp)} impostor pairs "
                         "(need >= 2 images for some person and >= 2 people)")
    e, t_eer = eer(gen, imp, bits)
    out = {
        "n_codes": int(len(labels)), "n_subjects": int(len(np.unique(labels))),
        "n_genuine_pairs": int(len(gen)), "n_impostor_pairs": int(len(imp)),
        "EER": e, "tau_at_EER": t_eer, "AUC": auc_from_scores(gen, imp),
        "genuine_mean": float(gen.mean()) if len(gen) else None, "genuine_std": float(gen.std()) if len(gen) else None,
        "impostor_mean": float(imp.mean()) if len(imp) else None, "impostor_std": float(imp.std()) if len(imp) else None,
        "genuine_minmax": [int(gen.min()), int(gen.max())] if len(gen) else None,
        "impostor_minmax": [int(imp.min()), int(imp.max())] if len(imp) else None,
    }
    for f in (1e-2, 1e-3, 1e-4):
        out[f"TAR@FAR={f:g}"], out[f"tau@FAR={f:g}"] = tar_at_far(gen, imp, bits, f)
    _, far, frr = far_frr_curve(gen, imp, bits)
    for tau in taus:
        out[f"FAR@tau={tau}"] = float(far[tau])
        out[f"FRR@tau={tau}"] = float(frr[tau])
    return out


def subject_bootstrap_eer(codes: np.ndarray, labels: np.ndarray, n_boot: int = 1000, seed: int = 0,
                          taus: Sequence[int] = (15,)) -> Dict:
    """95% percentile CI by resampling *subjects* with replacement.

    Pairs that share a subject are not independent, so the subject (not the pair) is the
    resampling unit. A subject drawn twice contributes its codes twice. Genuine pairs are formed
    only within one copy, and pairs between two copies of the same subject are dropped (they are
    neither a valid genuine nor a valid impostor comparison).
    """
    rng = np.random.default_rng(seed)
    bits = codes.shape[1]
    subj = np.unique(labels)
    idx_by = {s: np.where(labels == s)[0] for s in subj}
    D = hamming_matrix(codes)
    stats = {"EER": [], **{f"FAR@tau={t}": [] for t in taus}, **{f"FRR@tau={t}": [] for t in taus}}
    for _ in range(n_boot):
        draw = rng.choice(subj, size=len(subj), replace=True)
        idx = np.concatenate([idx_by[s] for s in draw])
        pseudo = np.concatenate([np.full(len(idx_by[s]), k) for k, s in enumerate(draw)])
        orig = labels[idx]
        sub = D[np.ix_(idx, idx)]
        iu, ju = np.triu_indices(len(idx), k=1)
        gen_mask = pseudo[iu] == pseudo[ju]
        imp_mask = orig[iu] != orig[ju]
        d = sub[iu, ju]
        gen, imp = d[gen_mask], d[imp_mask]
        if len(gen) == 0 or len(imp) == 0:
            continue
        stats["EER"].append(eer(gen, imp, bits)[0])
        _, far, frr = far_frr_curve(gen, imp, bits)
        for t in taus:
            stats[f"FAR@tau={t}"].append(far[t])
            stats[f"FRR@tau={t}"].append(frr[t])
    return {k: [float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))] if v else None
            for k, v in stats.items()} | {"n_boot": n_boot, "unit": "subject"}


def mean_ci_t(values: Sequence[float]) -> Dict:
    """Mean and 95% t-interval across independent runs (seeds)."""
    v = np.asarray([x for x in values if x is not None and not math.isnan(x)], dtype=float)
    n = len(v)
    if n == 0:
        return {"mean": None, "ci95": None, "n": 0}
    m = float(v.mean())
    if n == 1:
        return {"mean": m, "ci95": None, "sd": None, "n": 1}
    from scipy.stats import t as tdist
    sd = float(v.std(ddof=1))
    h = float(tdist.ppf(0.975, n - 1) * sd / math.sqrt(n))
    return {"mean": m, "sd": sd, "ci95": [m - h, m + h], "n": n}
