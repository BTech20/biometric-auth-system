"""API tests. Run from backend/:  PRETRAINED_BACKBONES=0 python -m pytest -q tests"""
import base64
import importlib
import io
import os
import sys

import numpy as np
import pytest
import torch
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))


def _img(seed, mode="RGB"):
    rng = np.random.default_rng(seed)
    a = rng.integers(0, 255, (64, 64, 3) if mode == "RGB" else (64, 64)).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(a).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _load_app(tmp_path, monkeypatch, **env):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("PRETRAINED_BACKBONES", "0")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.setenv("MODEL_PATH", str(tmp_path / "none.pth"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("App", None)
    return importlib.import_module("App")


@pytest.fixture
def app_mod(tmp_path, monkeypatch):
    return _load_app(tmp_path, monkeypatch)


def test_health_reports_untrained_without_checkpoint(app_mod):
    r = app_mod.app.test_client().get("/api/health")
    assert r.status_code == 200
    assert r.json["model_loaded"] is False and r.json["model"]["weights"] == "untrained"


def test_register_then_biometric_login(app_mod):
    c = app_mod.app.test_client()
    face, fp = _img(1), _img(2, "L")
    r = c.post("/api/register", json={"username": "u1", "email": "u1@example.org", "password": "pw",
                                      "face_image": face, "fingerprint_image": fp})
    assert r.status_code == 201, r.json
    r = c.post("/api/login", json={"face_image": face, "fingerprint_image": fp})
    assert r.status_code == 200 and r.json["hamming_distance"] == 0.0
    assert c.post("/api/login", json={"username": "u1", "password": "wrong"}).status_code == 401
    tok = c.post("/api/login", json={"username": "u1", "password": "pw"}).json["token"]
    r = c.post("/api/verify", json={"face_image": face, "fingerprint_image": fp},
               headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.json["verified"] is True


def _checkpoint(app_mod, path, threshold=11):
    m = app_mod.MultimodalHashNet(num_classes=5, hash_bits=128, pretrained=False)
    sd = {k: v for k, v in m.state_dict().items() if not k.startswith("margin_head.")}
    torch.save({"format": "biohash-v1", "state_dict": sd, "hash_bits": 128, "modality": "fused",
                "threshold": threshold, "config": {"protocol": "subject"}, "environment": {"git_commit": "abc"}}, path)
    return sd


def test_loads_trained_checkpoint_and_checks_sha(app_mod, tmp_path, monkeypatch):
    path = tmp_path / "model_backend.pth"
    sd = _checkpoint(app_mod, path)
    digest = app_mod._sha256(str(path))
    mod = _load_app(tmp_path, monkeypatch, MODEL_PATH=str(path), MODEL_SHA256=digest)
    h = mod.app.test_client().get("/api/health").json
    assert h["model_loaded"] is True and h["model"]["sha256"] == digest and h["model"]["threshold"] == 11
    k = "hash_layer.weight"
    assert torch.equal(mod.model.state_dict()[k].cpu(), sd[k])
    with pytest.raises(RuntimeError, match="checksum"):
        _load_app(tmp_path, monkeypatch, MODEL_PATH=str(path), MODEL_SHA256="0" * 64)


def test_checkpoint_from_training_code_loads(app_mod, tmp_path, monkeypatch):
    """The weights exported by training/biohash must load into the backend model unchanged."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "training"))
    from biohash.model import MultimodalHashNet as TrainNet
    from biohash.train import Config, export_checkpoint
    path = tmp_path / "from_training.pth"
    net = TrainNet(num_classes=7, hash_bits=128, pretrained=False)
    export_checkpoint(net, Config(), 13, str(path))
    mod = _load_app(tmp_path, monkeypatch, MODEL_PATH=str(path))
    assert mod.MODEL_INFO["weights"] == "trained" and mod.MODEL_INFO["threshold"] == 13
    net.eval()
    x_face, x_fp = torch.randn(2, 3, 112, 112), torch.randn(2, 1, 112, 112)
    with torch.no_grad():
        a = net.embed(x_face, x_fp)
        b, _ = mod.model(x_face, x_fp)
    assert torch.allclose(a, b, atol=1e-5)
