"""Multimodal deep hashing network.

The default configuration is exactly the architecture in the original Colab notebook and
in ``backend/App.py``: ResNet-50 face encoder (2048-d) + ResNet-18 fingerprint encoder
(512-d, 1-channel stem) -> Linear(2560, 1024) + BN + ReLU -> Linear(1024, bits) -> tanh,
trained with a CosFace-style margin head.

``modality`` lets the same code train the single-modality baselines.
"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F
from torchvision.models import resnet18, resnet50


class MarginCosineHead(nn.Module):
    def __init__(self, feature_dim, num_classes, scale=30.0, margin=0.35):
        super().__init__()
        self.scale = scale
        self.margin = margin
        self.weight = nn.Parameter(torch.randn(num_classes, feature_dim))
        nn.init.xavier_uniform_(self.weight)

    def forward(self, embeddings, labels=None):
        W = F.normalize(self.weight, dim=1)
        x = F.normalize(embeddings, dim=1)
        cosine = x @ W.t()
        if labels is None:
            return cosine * self.scale
        one_hot = F.one_hot(labels, num_classes=W.size(0)).to(cosine.dtype)
        return (cosine - one_hot * self.margin) * self.scale


def _fp_resnet18(pretrained: bool):
    m = resnet18(weights="IMAGENET1K_V1" if pretrained else None)
    old = m.conv1
    m.conv1 = nn.Conv2d(1, old.out_channels, kernel_size=old.kernel_size, stride=old.stride,
                        padding=old.padding, bias=False)
    m.fc = nn.Identity()
    return m


class MultimodalHashNet(nn.Module):
    def __init__(self, num_classes, hash_bits=128, modality="fused", pretrained=True,
                 margin=0.35, scale=30.0, fusion_dim=1024):
        super().__init__()
        assert modality in ("fused", "face", "fingerprint")
        self.modality = modality
        in_dim = 0
        if modality in ("fused", "face"):
            self.face_model = resnet50(weights="IMAGENET1K_V2" if pretrained else None)
            self.face_model.fc = nn.Identity()
            in_dim += 2048
        if modality in ("fused", "fingerprint"):
            self.fp_model = _fp_resnet18(pretrained)
            in_dim += 512
        self.fusion = nn.Sequential(nn.Linear(in_dim, fusion_dim), nn.BatchNorm1d(fusion_dim), nn.ReLU(inplace=True))
        self.hash_layer = nn.Linear(fusion_dim, hash_bits)
        self.margin_head = MarginCosineHead(hash_bits, num_classes, scale=scale, margin=margin)

    def embed(self, face, fp):
        feats = []
        if self.modality in ("fused", "face"):
            feats.append(self.face_model(face))
        if self.modality in ("fused", "fingerprint"):
            feats.append(self.fp_model(fp))
        return torch.tanh(self.hash_layer(self.fusion(torch.cat(feats, dim=1))))

    def forward(self, face, fp, labels=None):
        h = self.embed(face, fp)
        logits = None if labels is None else self.margin_head(h, labels)
        return h, logits


def quantization_loss(h):
    """Mean |h - sign(h)|, as in the original notebook."""
    return torch.mean(torch.abs(h - h.sign()))


def batch_hard_triplet(h, labels, margin=0.3):
    """Batch-hard triplet loss on L2-normalised continuous codes."""
    x = F.normalize(h, dim=1)
    d = torch.cdist(x, x)
    same = labels[:, None] == labels[None, :]
    eye = torch.eye(len(labels), dtype=torch.bool, device=h.device)
    pos = (same & ~eye)
    if not pos.any() or same.all():
        return h.new_zeros(())
    hardest_pos = (d * pos).max(1).values
    hardest_neg = d.masked_fill(same, float("inf")).min(1).values
    valid = pos.any(1) & torch.isfinite(hardest_neg)
    return F.relu(hardest_pos - hardest_neg + margin)[valid].mean()
