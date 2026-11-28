"""Training, evaluation and the experiment suite.

Every run writes to ``<out>/<protocol>/<experiment>/seed<k>/``:
  config.json          the exact configuration (including batch size, seed, optimiser)
  environment.json     torch / CUDA / GPU / git commit
  split_manifest.json  subject ids per split + SHA-256 of the sample lists
  history.csv          loss per epoch (and validation EER every ``eval_every`` epochs)
  metrics.json         test metrics + subject-level bootstrap 95% CIs
A run whose metrics.json already exists is skipped, so a suite can resume after a Colab disconnect.
"""
from __future__ import annotations

import csv
import dataclasses
import hashlib
import json
import os
import platform
import subprocess
import time
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional

import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import DataLoader

from .data import PairDataset, PKSampler, index_dataset, make_split, save_json, seed_everything, worker_init_fn
from .metrics import mean_ci_t, subject_bootstrap_eer, verification_report
from .model import MultimodalHashNet, batch_hard_triplet, quantization_loss


@dataclass
class Config:
    data_root: str = "multimodal"
    out_dir: str = "results"
    experiment: str = "proposed"
    protocol: str = "subject"           # subject | image | resubstitution
    seed: int = 0
    split_seed: Optional[int] = None    # None -> same as seed (split varies with seed)
    modality: str = "fused"             # fused | face | fingerprint
    hash_bits: int = 128
    pretrained: bool = True
    image_size: int = 112
    augment: bool = False
    epochs: int = 20
    batch_size: int = 32
    k_per_subject: int = 4              # PK sampling: batch = (batch_size // k) subjects x k images
    optimizer: str = "adam"             # adam | sgd
    lr: float = 1e-4
    weight_decay: float = 1e-5
    momentum: float = 0.9
    margin: float = 0.35
    scale: float = 30.0
    lambda_q: float = 0.1
    lambda_t: float = 0.0
    triplet_margin: float = 0.3
    deploy_tau: int = 15                # threshold used by backend/App.py
    eval_every: int = 5
    n_boot: int = 1000
    num_workers: int = 2
    amp: bool = True
    deterministic: bool = True
    min_faces: int = 2
    max_faces_per_subject: Optional[int] = None  # cap for quick runs
    notes: str = ""


# Baselines and ablations. Each entry overrides fields of Config.
EXPERIMENTS: Dict[str, Dict] = {
    # The model in the original notebook and the deployed app (CosFace margin + quantisation).
    "proposed": {},
    # Loss/optimiser as described in the CSOC 2026 paper: CE + 0.5 triplet(m=0.3) + 0.2 quant, SGD 0.01.
    # (The paper's 512+256 -> 768 fusion is NOT reproduced here; the backbone stays as in the code.)
    "paper_loss": {"lambda_t": 0.5, "triplet_margin": 0.3, "lambda_q": 0.2, "optimizer": "sgd", "lr": 0.01},
    # Single-modality baselines.
    "face_only": {"modality": "face"},
    "fingerprint_only": {"modality": "fingerprint"},
    # Ablations.
    "no_quant_loss": {"lambda_q": 0.0},
    "no_margin": {"margin": 0.0},
    "bits_32": {"hash_bits": 32},
    "bits_64": {"hash_bits": 64},
    "bits_256": {"hash_bits": 256},
    # ImageNet backbones + randomly initialised hash layer, no training.
    # This is what backend/App.py serves if it has no trained checkpoint.
    "untrained": {"epochs": 0},
}


def environment_info() -> Dict:
    info = {"python": platform.python_version(), "torch": torch.__version__,
            "cuda": torch.version.cuda, "cudnn": torch.backends.cudnn.version(),
            "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
            "platform": platform.platform(), "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        info["git_commit"] = subprocess.check_output(["git", "-C", here, "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        info["git_commit"] = os.environ.get("GIT_COMMIT")
    return info


def _has_pairs(rows):
    from collections import Counter
    c = Counter(r[2] for r in rows)
    return len(c) >= 2 and max(c.values()) >= 2


def _cap(subjects, n):
    if not n:
        return subjects
    return [dataclasses.replace(s, faces=s.faces[:n]) for s in subjects]


@torch.no_grad()
def encode(model, rows, cfg: Config, device):
    ds = PairDataset(rows, None, cfg.image_size)
    dl = DataLoader(ds, batch_size=max(64, cfg.batch_size), shuffle=False, num_workers=cfg.num_workers)
    model.eval()
    codes = []
    for face, fp, _ in dl:
        with torch.autocast(device_type="cuda", enabled=cfg.amp and device == "cuda"):
            h = model.embed(face.to(device), fp.to(device))
        codes.append((h.float() > 0).to(torch.uint8).cpu())
    labels = np.array([ds.sid_to_eval[r[2]] for r in rows])
    return torch.cat(codes).numpy(), labels


def build_model(cfg: Config, num_classes: int):
    return MultimodalHashNet(num_classes, cfg.hash_bits, cfg.modality, cfg.pretrained, cfg.margin, cfg.scale)


def train_and_evaluate(cfg: Config, device: Optional[str] = None, save_checkpoint: bool = False) -> Dict:
    device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    run_dir = os.path.join(cfg.out_dir, cfg.protocol, cfg.experiment, f"seed{cfg.seed}")
    if os.path.exists(os.path.join(run_dir, "metrics.json")):
        with open(os.path.join(run_dir, "metrics.json")) as fh:
            print(f"[skip] {run_dir} already done")
            return json.load(fh)
    os.makedirs(run_dir, exist_ok=True)
    seed_everything(cfg.seed, cfg.deterministic)

    subjects = _cap(index_dataset(cfg.data_root, cfg.min_faces), cfg.max_faces_per_subject)
    split = make_split(subjects, cfg.protocol, cfg.split_seed if cfg.split_seed is not None else cfg.seed)
    save_json(asdict(cfg), os.path.join(run_dir, "config.json"))
    save_json(environment_info(), os.path.join(run_dir, "environment.json"))
    save_json(split.manifest(), os.path.join(run_dir, "split_manifest.json"))

    label_map = {s: i for i, s in enumerate(split.train_subjects)}
    model = build_model(cfg, len(label_map)).to(device)

    hist_path = os.path.join(run_dir, "history.csv")
    history = []
    t0 = time.time()
    if cfg.epochs > 0:
        train_ds = PairDataset(split.train, label_map, cfg.image_size, cfg.augment)
        sampler = PKSampler(train_ds.labels, cfg.batch_size, cfg.k_per_subject, seed=cfg.seed)
        g = torch.Generator().manual_seed(cfg.seed)
        dl = DataLoader(train_ds, batch_sampler=sampler, num_workers=cfg.num_workers,
                        worker_init_fn=worker_init_fn, generator=g, pin_memory=device == "cuda")
        if cfg.optimizer == "sgd":
            opt = torch.optim.SGD(model.parameters(), lr=cfg.lr, momentum=cfg.momentum, weight_decay=cfg.weight_decay)
        else:
            opt = torch.optim.Adam(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=cfg.epochs)
        scaler = torch.amp.GradScaler("cuda", enabled=cfg.amp and device == "cuda")
        ce = nn.CrossEntropyLoss()
        for ep in range(1, cfg.epochs + 1):
            model.train()
            tot = {"loss": 0.0, "ce": 0.0, "quant": 0.0, "triplet": 0.0}
            nb = 0
            for face, fp, y in dl:
                face, fp, y = face.to(device), fp.to(device), y.to(device)
                opt.zero_grad(set_to_none=True)
                with torch.autocast(device_type="cuda", enabled=cfg.amp and device == "cuda"):
                    h, logits = model(face, fp, y)
                    l_ce = ce(logits.float(), y)
                    l_q = quantization_loss(h.float())
                    l_t = batch_hard_triplet(h.float(), y, cfg.triplet_margin) if cfg.lambda_t > 0 else h.new_zeros(())
                    loss = l_ce + cfg.lambda_q * l_q + cfg.lambda_t * l_t
                scaler.scale(loss).backward()
                scaler.step(opt)
                scaler.update()
                nb += 1
                for k, v in (("loss", loss), ("ce", l_ce), ("quant", l_q), ("triplet", l_t)):
                    tot[k] += float(v.detach())
            sched.step()
            row = {"epoch": ep, **{k: v / max(nb, 1) for k, v in tot.items()},
                   "lr": opt.param_groups[0]["lr"], "seconds": round(time.time() - t0, 1)}
            if _has_pairs(split.val) and (ep % cfg.eval_every == 0 or ep == cfg.epochs):
                vc, vl = encode(model, split.val, cfg, device)
                row["val_EER"] = verification_report(vc, vl, (cfg.deploy_tau,))["EER"]
            history.append(row)
            print(f"[{cfg.protocol}/{cfg.experiment}/seed{cfg.seed}] epoch {ep}/{cfg.epochs} "
                  + " ".join(f"{k}={v:.4g}" if isinstance(v, float) else f"{k}={v}" for k, v in row.items() if k != "epoch"))
    train_seconds = time.time() - t0
    if history:
        keys = sorted({k for r in history for k in r}, key=lambda k: list(history[-1]).index(k) if k in history[-1] else 99)
        with open(hist_path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=keys)
            w.writeheader()
            w.writerows(history)

    # Threshold chosen on validation data only, then applied unchanged to the test set.
    tau_val = None
    if _has_pairs(split.val):
        vc, vl = encode(model, split.val, cfg, device)
        tau_val = verification_report(vc, vl, (cfg.deploy_tau,))["tau_at_EER"]
    taus = sorted({cfg.deploy_tau} | ({tau_val} if tau_val is not None else set()))
    tc, tl = encode(model, split.test, cfg, device)
    test = verification_report(tc, tl, taus)
    ci = subject_bootstrap_eer(tc, tl, cfg.n_boot, cfg.seed, taus)
    np.savez_compressed(os.path.join(run_dir, "codes_test.npz"), codes=tc, labels=tl)

    metrics = {"experiment": cfg.experiment, "protocol": cfg.protocol, "seed": cfg.seed,
               "batch_size": cfg.batch_size, "epochs": cfg.epochs, "hash_bits": cfg.hash_bits,
               "modality": cfg.modality, "train_seconds": round(train_seconds, 1),
               "tau_val": tau_val, "deploy_tau": cfg.deploy_tau,
               "test": test, "test_bootstrap_ci95": ci, "split_notes": split.notes}
    save_json(metrics, os.path.join(run_dir, "metrics.json"))
    if save_checkpoint:
        export_checkpoint(model, cfg, tau_val, os.path.join(run_dir, "model_backend.pth"))
    return metrics


def export_checkpoint(model: MultimodalHashNet, cfg: Config, tau: Optional[int], path: str) -> str:
    """Save the weights the backend needs (no classification head) and print the SHA-256."""
    sd = {k: v.cpu() for k, v in model.state_dict().items() if not k.startswith("margin_head.")}
    torch.save({"format": "biohash-v1", "state_dict": sd, "hash_bits": cfg.hash_bits,
                "modality": cfg.modality, "image_size": cfg.image_size,
                "threshold": tau if tau is not None else cfg.deploy_tau,
                "config": asdict(cfg), "environment": environment_info()}, path)
    h = hashlib.sha256(open(path, "rb").read()).hexdigest()
    with open(path + ".sha256", "w") as fh:
        fh.write(h + "\n")
    print(f"saved {path}  sha256={h}")
    return h


def run_suite(base: Config, experiments: List[str], protocols: List[str], seeds: List[int],
              checkpoint_for: Optional[tuple] = None) -> List[Dict]:
    """checkpoint_for=(experiment, protocol, seed) exports that run's weights for the backend."""
    out = []
    for proto in protocols:
        for name in experiments:
            for s in seeds:
                cfg = dataclasses.replace(base, **EXPERIMENTS[name], experiment=name, protocol=proto, seed=s)
                out.append(train_and_evaluate(cfg, save_checkpoint=checkpoint_for == (name, proto, s)))
    return out


def summarise(out_dir: str) -> List[Dict]:
    """Collect every metrics.json under out_dir into one table: mean and 95% t-CI across seeds,
    plus the subject-bootstrap CI of each seed's EER."""
    groups: Dict[tuple, List[Dict]] = {}
    for dp, _, fs in os.walk(out_dir):
        if "metrics.json" in fs:
            with open(os.path.join(dp, "metrics.json")) as fh:
                m = json.load(fh)
            groups.setdefault((m["protocol"], m["experiment"]), []).append(m)
    rows = []
    for (proto, exp), ms in sorted(groups.items()):
        tau = ms[0]["deploy_tau"]
        def col(key):
            return mean_ci_t([m["test"].get(key) for m in ms])
        eer = col("EER")
        rows.append({
            "protocol": proto, "experiment": exp, "n_seeds": len(ms),
            "seeds": ",".join(str(m["seed"]) for m in sorted(ms, key=lambda m: m["seed"])),
            "batch_size": ms[0]["batch_size"], "epochs": ms[0]["epochs"], "bits": ms[0]["hash_bits"],
            "EER_mean": eer["mean"], "EER_ci95_seeds": eer.get("ci95"),
            "EER_ci95_bootstrap_per_seed": [m["test_bootstrap_ci95"]["EER"] for m in ms],
            f"FAR@tau={tau}_mean": col(f"FAR@tau={tau}")["mean"],
            f"FRR@tau={tau}_mean": col(f"FRR@tau={tau}")["mean"],
            "TAR@FAR=0.001_mean": col("TAR@FAR=0.001")["mean"],
            "AUC_mean": col("AUC")["mean"],
            "tau_val": [m["tau_val"] for m in ms],
            "test_subjects": ms[0]["test"]["n_subjects"],
            "genuine_pairs": ms[0]["test"]["n_genuine_pairs"], "impostor_pairs": ms[0]["test"]["n_impostor_pairs"],
        })
    if rows:
        keys = list(rows[0].keys())
        with open(os.path.join(out_dir, "results_summary.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)
        save_json(rows, os.path.join(out_dir, "results_summary.json"))
    return rows
