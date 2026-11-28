# Reproducible training, CI/CD and deployment

## 1. Training on Google Colab

Open `notebooks/Biometric_Hashing_Reproducible.ipynb` in Colab (File ▸ Open notebook ▸ GitHub, paste the repository URL),
choose a GPU runtime and run the cells top to bottom.

* Put the dataset on Google Drive as `multimodal.zip` (folders `face/<id>/*.jpg` and `fingerprint/<id>.bmp`).
* Run `PRESET = "quick"` first (a few minutes) to check everything, then `PRESET = "full"`.
* Results go to `MyDrive/biohash_results/<preset>/`. A run that already has `metrics.json` is skipped,
  so after a disconnect you just run the cells again.
* The same code runs from a terminal:

```bash
python training/run_experiments.py --data-root /path/to/multimodal --out results \
  --protocols subject image --seeds 0 1 2 --epochs 20 --batch-size 32 --checkpoint proposed subject 0
```

### What each run records

| File | Content |
|---|---|
| `config.json` | every hyper-parameter: batch size, epochs, optimiser, lr, loss weights, bits, seed |
| `environment.json` | Python/torch/CUDA versions, GPU name, git commit |
| `split_manifest.json` | the subject ids in train/val/test and a SHA-256 of each sample list |
| `history.csv` | loss terms per epoch, validation EER |
| `metrics.json` | test EER, FAR/FRR at τ=15 and at the τ chosen on validation, TAR@FAR, AUC, genuine/impostor statistics, subject-bootstrap 95% CIs |
| `results_summary.csv` | all runs, mean and 95% t-interval across seeds |

### Protocols

* `subject`: people are split 80/10/10, so nobody in the test set was seen in training (open-set, leakage-free).
* `image`: images of each person are split 80/10/10 (closed-set). With one fingerprint image per person
  the same fingerprint image is in train and test, and the run's `split_notes` say so.
* `resubstitution`: train = test. This is what the original notebook did (it trained on all 224 identities
  and computed EER on the same images). Reported only to show the effect of leakage.

## 2. Working from VS Code

* Clone the repository, open the folder, and create a virtual environment:
  `python -m venv .venv && .venv/bin/pip install torch torchvision -r training/requirements.txt pytest`.
* Run the tests: `cd training && python -m pytest -q tests` and
  `cd backend && pip install -r requirements-dev.txt && PRETRAINED_BACKBONES=0 python -m pytest -q tests`.
* To run the notebook on a Colab GPU from inside VS Code, install Google's Colab extension for VS Code and pick
  a Colab runtime as the notebook kernel. Training code changes are committed and pushed from VS Code as usual;
  the notebook clones the branch you set in `BRANCH`.

## 3. CI/CD (GitHub Actions → Railway)

`.github/workflows/ci-cd.yml` runs on every push and pull request:

1. `backend-test`: API tests on Python 3.9 with CPU torch 2.1.0 (the versions in the Docker image), including a test
   that a checkpoint exported by the training code loads into the backend and produces identical codes.
2. `training-test`: trains and evaluates on a small synthetic dataset to check splits, metrics, CIs, resume and export.
3. `frontend-build`: `npm run build` on Node 18.
4. `docker-build`: builds both Docker images (not pushed).
5. `deploy`: only on `main`, only after 1–4 pass, and only if you choose option B below.

**Option A (recommended, no token):** keep Railway's GitHub auto-deploy. In Railway, open each service ▸ Settings ▸
Source and turn on *Wait for CI*. Railway then deploys a commit on `main` only after the GitHub checks pass.

**Option B (deploy from Actions):** in Railway create a *project token* (project ▸ Settings ▸ Tokens). In GitHub ▸
Settings ▸ Secrets and variables ▸ Actions add the secret `RAILWAY_TOKEN`, and the variables
`RAILWAY_BACKEND_SERVICE`, `RAILWAY_FRONTEND_SERVICE` (service names as shown in Railway) and optionally
`BACKEND_HEALTH_URL` (e.g. `https://<backend>.up.railway.app/api/health`). Turn off Railway's own auto-deploy so each
commit is not deployed twice. Never paste tokens into chat or commit them.

### GitLab

`.gitlab-ci.yml` runs the same checks on GitLab. Railway's automatic deploys only connect to GitHub, so from GitLab the
deploy job uses the Railway CLI. Add these under GitLab ▸ Settings ▸ CI/CD ▸ Variables: `RAILWAY_TOKEN` (a Railway
project token, Masked and Protected), `RAILWAY_BACKEND_SERVICE`, optionally `RAILWAY_FRONTEND_SERVICE` and
`BACKEND_HEALTH_URL`. The deploy job runs only on `main` once every check has passed. If the Railway services are still
connected to the GitHub repository, disconnect them so that only GitLab deploys.

## 4. Serving the trained model

`backend/App.py` previously built the network with ImageNet backbones and a **randomly initialised** fusion and hash
layer and never loaded trained weights. It now loads a checkpoint:

| Railway variable | Meaning |
|---|---|
| `MODEL_URL` | download link of `model_backend.pth` (e.g. a GitHub Release asset) |
| `MODEL_SHA256` | printed by the notebook; the app refuses a file that does not match |
| `SECRET_KEY` | JWT signing key (was hard-coded) |
| `HAMMING_THRESHOLD` | optional override; by default the τ chosen on the validation set, stored in the checkpoint |

`GET /api/health` reports `"weights": "trained"` with the checkpoint hash, or `"untrained"`. Users enrolled under the
old weights must re-enrol because their stored codes came from different weights.

## 5. Data residency

Railway's regions are US West (California), US East (Virginia), EU West (Amsterdam) and Southeast Asia (Singapore);
none is in Zambia. Section 70 of Zambia's Data Protection Act No. 3 of 2021 requires personal and sensitive personal
data to be stored and processed on servers in Zambia unless an exception applies (a category prescribed by the Minister,
or the data subject's express consent plus an approved transfer mechanism or Data Protection Commission approval).
Biometric enrolment data from Zambian participants on Railway therefore needs that basis documented (consent form
wording, approval) or should be described as a limitation; a Zambian host is the alternative. Check the region of each
service in Railway ▸ service ▸ Settings ▸ Regions.
