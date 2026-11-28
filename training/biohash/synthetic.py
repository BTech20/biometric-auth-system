"""Tiny synthetic dataset in the expected layout. Used only by the smoke tests and CI."""
import os

import numpy as np
from PIL import Image


def make_synthetic(root: str, n_subjects: int = 12, faces_per_subject: int = 6, fps_per_subject: int = 1,
                   size: int = 32, seed: int = 0) -> str:
    rng = np.random.default_rng(seed)
    for s in range(1, n_subjects + 1):
        base_f = rng.integers(0, 255, (size, size, 3))
        base_p = rng.integers(0, 255, (size, size))
        fdir = os.path.join(root, "face", str(s))
        os.makedirs(fdir, exist_ok=True)
        for k in range(faces_per_subject):
            img = np.clip(base_f + rng.normal(0, 20, base_f.shape), 0, 255).astype(np.uint8)
            Image.fromarray(img).save(os.path.join(fdir, f"{k}.jpg"))
        os.makedirs(os.path.join(root, "fingerprint"), exist_ok=True)
        if fps_per_subject == 1:
            Image.fromarray(base_p.astype(np.uint8)).save(os.path.join(root, "fingerprint", f"{s}.bmp"))
        else:
            pdir = os.path.join(root, "fingerprint", str(s))
            os.makedirs(pdir, exist_ok=True)
            for k in range(fps_per_subject):
                img = np.clip(base_p + rng.normal(0, 20, base_p.shape), 0, 255).astype(np.uint8)
                Image.fromarray(img).save(os.path.join(pdir, f"{k}.bmp"))
    return root
