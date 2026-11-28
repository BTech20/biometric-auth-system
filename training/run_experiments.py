"""Command-line entry point (same code the Colab notebook calls).

Example:
  python training/run_experiments.py --data-root /content/multimodal --out /content/drive/MyDrive/biohash_results \
      --protocols subject image --experiments proposed face_only fingerprint_only --seeds 0 1 2 \
      --epochs 20 --batch-size 32 --checkpoint proposed subject 0
"""
import argparse
import dataclasses
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from biohash import EXPERIMENTS, Config, run_suite, summarise  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", required=True)
    ap.add_argument("--out", default="results")
    ap.add_argument("--protocols", nargs="+", default=["subject", "image"])
    ap.add_argument("--experiments", nargs="+", default=list(EXPERIMENTS))
    ap.add_argument("--seeds", nargs="+", type=int, default=[0, 1, 2])
    ap.add_argument("--epochs", type=int, default=20)
    ap.add_argument("--batch-size", type=int, default=32)
    ap.add_argument("--n-boot", type=int, default=1000)
    ap.add_argument("--num-workers", type=int, default=2)
    ap.add_argument("--max-faces-per-subject", type=int, default=None)
    ap.add_argument("--image-size", type=int, default=112)
    ap.add_argument("--no-pretrained", action="store_true")
    ap.add_argument("--checkpoint", nargs=3, metavar=("EXPERIMENT", "PROTOCOL", "SEED"))
    a = ap.parse_args(argv)
    base = Config(data_root=a.data_root, out_dir=a.out, epochs=a.epochs, batch_size=a.batch_size,
                  n_boot=a.n_boot, num_workers=a.num_workers, max_faces_per_subject=a.max_faces_per_subject,
                  image_size=a.image_size, pretrained=not a.no_pretrained)
    ck = (a.checkpoint[0], a.checkpoint[1], int(a.checkpoint[2])) if a.checkpoint else None
    run_suite(base, a.experiments, a.protocols, a.seeds, ck)
    for r in summarise(a.out):
        print(r["protocol"], r["experiment"], "EER", r["EER_mean"], r["EER_ci95_seeds"])


if __name__ == "__main__":
    main()
