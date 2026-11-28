"""Dataset indexing, leakage-controlled splits and PyTorch datasets.

Expected layout under ``root`` (the same layout the original notebook used)::

    root/face/<subject_id>/*.jpg            one folder of face images per subject
    root/fingerprint/<subject_id>.bmp       one fingerprint per subject, OR
    root/fingerprint/<subject_id>/*.bmp     several fingerprint images per subject

Each subject is a *virtual identity*: a face identity paired with a fingerprint
identity from a different dataset. A sample is one (face image, fingerprint
image) pair belonging to the same subject.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import random
from dataclasses import dataclass, field
from typing import Dict, List, Sequence, Tuple

import torch
from PIL import Image
from torch.utils.data import Dataset, Sampler
import torchvision.transforms as T

FACE_EXT = (".jpg", ".jpeg", ".png", ".bmp")
FP_EXT = (".bmp", ".png", ".jpg", ".tif", ".tiff")


def _files(folder: str, exts: Sequence[str]) -> List[str]:
    out = []
    for e in exts:
        out += glob.glob(os.path.join(folder, "*" + e)) + glob.glob(os.path.join(folder, "*" + e.upper()))
    return sorted(set(out))


def _sort_key(sid: str):
    return (0, int(sid)) if sid.isdigit() else (1, sid)


@dataclass
class Subject:
    sid: str
    faces: List[str]
    fps: List[str]


def index_dataset(root: str, min_faces: int = 2) -> List[Subject]:
    """Return subjects that have >= ``min_faces`` face images and >= 1 fingerprint."""
    face_root = os.path.join(root, "face")
    fp_root = os.path.join(root, "fingerprint")
    subjects = []
    for sid in sorted(os.listdir(face_root), key=_sort_key):
        fdir = os.path.join(face_root, sid)
        if not os.path.isdir(fdir):
            continue
        faces = _files(fdir, FACE_EXT)
        fp_dir = os.path.join(fp_root, sid)
        if os.path.isdir(fp_dir):
            fps = _files(fp_dir, FP_EXT)
        else:
            fps = [p for p in (os.path.join(fp_root, sid + e) for e in FP_EXT) if os.path.exists(p)]
            fps += [p for p in (os.path.join(fp_root, sid + e.upper()) for e in FP_EXT) if os.path.exists(p)]
        if len(faces) >= min_faces and fps:
            subjects.append(Subject(sid, faces, sorted(set(fps))))
    if not subjects:
        raise RuntimeError(f"No usable subjects found under {root!r}")
    return subjects


def _pairs(sub: Subject, face_idx: Sequence[int]) -> List[Tuple[str, str, str]]:
    # Deterministic pairing: the k-th face image is paired with fingerprint k mod n_fp.
    return [(sub.faces[i], sub.fps[i % len(sub.fps)], sub.sid) for i in face_idx]


@dataclass
class Split:
    protocol: str
    train: List[Tuple[str, str, str]]
    val: List[Tuple[str, str, str]]
    test: List[Tuple[str, str, str]]
    train_subjects: List[str]
    val_subjects: List[str]
    test_subjects: List[str]
    notes: List[str] = field(default_factory=list)

    def manifest(self) -> Dict:
        """Everything needed to audit or reproduce the split exactly."""
        def digest(rows):
            h = hashlib.sha256()
            for f, p, s in rows:
                h.update(f"{os.path.basename(f)}|{os.path.basename(p)}|{s}\n".encode())
            return h.hexdigest()
        return {
            "protocol": self.protocol,
            "n_samples": {"train": len(self.train), "val": len(self.val), "test": len(self.test)},
            "subjects": {"train": self.train_subjects, "val": self.val_subjects, "test": self.test_subjects},
            "n_subjects": {"train": len(self.train_subjects), "val": len(self.val_subjects),
                            "test": len(self.test_subjects)},
            "sha256": {"train": digest(self.train), "val": digest(self.val), "test": digest(self.test)},
            "notes": self.notes,
        }


def make_split(subjects: List[Subject], protocol: str, seed: int,
               ratios: Tuple[float, float, float] = (0.8, 0.1, 0.1)) -> Split:
    """Build a split.

    protocol:
      * ``"subject"``  person-disjoint (open-set). No test person is seen in training.
                       This is the leakage-free protocol.
      * ``"image"``    per-image split inside every person (closed-set). The same people
                       appear in train and test, only different images.
      * ``"resubstitution"`` train and test on the same data. Reproduces what the original
                       Colab notebook did; reported only to show the size of the leakage effect.
    """
    rng = random.Random(seed)
    notes: List[str] = []
    if protocol == "subject":
        ids = [s.sid for s in subjects]
        rng.shuffle(ids)
        n = len(ids)
        n_tr = int(round(ratios[0] * n))
        n_va = int(round(ratios[1] * n))
        tr, va, te = set(ids[:n_tr]), set(ids[n_tr:n_tr + n_va]), set(ids[n_tr + n_va:])
        by = {s.sid: s for s in subjects}
        rows = lambda S: [r for sid in sorted(S, key=_sort_key) for r in _pairs(by[sid], range(len(by[sid].faces)))]
        sp = Split(protocol, rows(tr), rows(va), rows(te),
                   sorted(tr, key=_sort_key), sorted(va, key=_sort_key), sorted(te, key=_sort_key))
        assert not (tr & te) and not (tr & va) and not (va & te)
        return sp

    if protocol in ("image", "resubstitution"):
        train, val, test = [], [], []
        single_fp = 0
        for s in subjects:
            idx = list(range(len(s.faces)))
            if protocol == "resubstitution":
                train += _pairs(s, idx)
                test += _pairs(s, idx)
                continue
            rng.shuffle(idx)
            n = len(idx)
            # Verification needs >= 2 test (and val) images per person to form genuine pairs.
            n_te = max(2, int(round(ratios[2] * n)))
            n_va = max(2, int(round(ratios[1] * n))) if n >= 6 else 0
            if n < 3:  # too few images to hold any out: train only
                train += _pairs(s, idx)
                continue
            te_i, va_i, tr_i = idx[:n_te], idx[n_te:n_te + n_va], idx[n_te + n_va:]
            if not tr_i:
                tr_i, va_i = va_i[:1] or te_i[:1], va_i[1:]
            train += _pairs(s, tr_i)
            val += _pairs(s, va_i)
            test += _pairs(s, te_i)
            if len(s.fps) == 1:
                single_fp += 1
        ids = sorted((s.sid for s in subjects), key=_sort_key)
        if protocol == "image" and single_fp:
            notes.append(f"{single_fp} subjects have only one fingerprint image, so the same fingerprint "
                         "image occurs in both train and test for them (fingerprint-level leakage).")
        if protocol == "resubstitution":
            notes.append("Train set == test set. Not a valid estimate of generalisation.")
            val = list(test)
        return Split(protocol, train, val, test, ids, ids, ids, notes)

    raise ValueError(f"unknown protocol {protocol!r}")


def face_transform(size: int = 112, augment: bool = False):
    aug = [T.RandomHorizontalFlip(), T.ColorJitter(0.2, 0.2, 0.2)] if augment else []
    return T.Compose([T.Resize((size, size)), *aug, T.ToTensor(), T.Normalize([0.5] * 3, [0.5] * 3)])


def fp_transform(size: int = 112, augment: bool = False):
    aug = [T.RandomRotation(8)] if augment else []
    return T.Compose([T.Grayscale(1), T.Resize((size, size)), *aug, T.ToTensor(), T.Normalize([0.5], [0.5])])


class PairDataset(Dataset):
    def __init__(self, rows, label_map: Dict[str, int] | None = None, size: int = 112, augment: bool = False):
        self.rows = rows
        self.label_map = label_map
        self.ft = face_transform(size, augment)
        self.pt = fp_transform(size, augment)
        sids = sorted({r[2] for r in rows}, key=_sort_key)
        self.sid_to_eval = {s: i for i, s in enumerate(sids)}
        self.labels = [self._label(r[2]) for r in rows]

    def _label(self, sid):
        return self.label_map[sid] if self.label_map is not None else self.sid_to_eval[sid]

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        f, p, sid = self.rows[i]
        face = self.ft(Image.open(f).convert("RGB"))
        fp = self.pt(Image.open(p))
        return face, fp, self.labels[i]


class PKSampler(Sampler):
    """Batches of P subjects x K images, so every batch has positives (needed by triplet loss)."""

    def __init__(self, labels: List[int], batch_size: int, k: int = 4, seed: int = 0):
        self.k = k
        self.p = max(2, batch_size // k)
        self.by = {}
        for i, l in enumerate(labels):
            self.by.setdefault(l, []).append(i)
        self.n = len(labels)
        self.seed = seed
        self.epoch = 0

    def __iter__(self):
        rng = random.Random(self.seed + self.epoch)
        self.epoch += 1
        pools = {l: rng.sample(ix, len(ix)) for l, ix in self.by.items()}
        batches = []
        while True:
            live = [l for l, ix in pools.items() if len(ix) >= 1]
            if len(live) < 2:
                break
            chosen = rng.sample(live, min(self.p, len(live)))
            b = []
            for l in chosen:
                take, pools[l] = pools[l][:self.k], pools[l][self.k:]
                b += take
            batches.append(b)
        rng.shuffle(batches)
        return iter(batches)

    def __len__(self):
        return max(1, self.n // (self.p * self.k))


def save_json(obj, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as fh:
        json.dump(obj, fh, indent=2, default=str)


def seed_everything(seed: int, deterministic: bool = True):
    import numpy as np
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    os.environ["PYTHONHASHSEED"] = str(seed)
    if deterministic:
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False


def worker_init_fn(worker_id):
    import numpy as np
    s = torch.initial_seed() % 2 ** 32
    np.random.seed(s)
    random.seed(s)
