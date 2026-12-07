#!/usr/bin/env python
"""Linear Blend Skinning (LBS) 数学核心，独立可单测。

CODM 蒙皮网格的最终顶点 = Σ_i  weight_i × (skinMat_i × bindPos)，其中
  - bindPos  = 绑定姿态下的顶点（就是静态解码出的「折叠/压扁」状态，span 0.22m）
  - weight_i = 该顶点受第 i 根骨骼影响的权重（4 个，和通常为 1）
  - skinMat_i = 第 i 根骨骼的蒙皮矩阵（= 逆绑定矩阵 × 骨骼动画矩阵，GPU 常量缓冲里的明文）

这里只做纯数学，输入/输出都是 numpy 数组，方便用合成数据单测，
也方便 renderdoc_parse.py / make_1p003_fixed.py 直接复用。

约定：
  - 顶点用 (N,3) float64，矩阵用 (B,4,4) 或 (B,16) 行主序 float64。
  - 骨骼索引 (N,4) int，权重 (N,4) float；weight 用 <0 或索引 = -1 表示「空槽」。
"""
from __future__ import annotations

import numpy as np


def normalize_weights(w: np.ndarray) -> np.ndarray:
    """把 (N,4) 权重按行归一化，忽略负值槽（CODM 常用 -1 或负值标记空槽）。

    返回和归一化后的权重；全 0 行返回 [1,0,0,0] 并依赖索引 0（兜底）。
    """
    w = np.asarray(w, dtype=np.float64).copy()
    w = np.where(w >= 0.0, w, 0.0)
    s = w.sum(axis=1, keepdims=True)
    s = np.where(s > 0.0, s, 1.0)  # 避免除零
    w = w / s
    return w


def lbs_positions(bind_pos: np.ndarray,
                  bone_idx: np.ndarray,
                  weights: np.ndarray,
                  skin_mats: np.ndarray) -> np.ndarray:
    """核心 LBS：返回 (N,3) 蒙皮后的顶点。

    bind_pos : (N,3)
    bone_idx : (N,4) int（-1 或超界会被钳制到 0，权重会先被置 0）
    weights  : (N,4) float
    skin_mats: (B,4,4) 或 (B,16) 行主序，B = 骨骼数

    公式：out[n] = Σ_k w[n,k] · (skin_mats[idx] · [bind_pos; 1])[0:3]
    """
    bind_pos = np.asarray(bind_pos, dtype=np.float64)
    bone_idx = np.asarray(bone_idx, dtype=np.int64)
    weights = np.asarray(weights, dtype=np.float64)
    skin_mats = np.asarray(skin_mats, dtype=np.float64)

    N = bind_pos.shape[0]
    if bind_pos.shape != (N, 3):
        raise ValueError(f"bind_pos 形状应为 (N,3)，实际 {bind_pos.shape}")
    if bone_idx.shape[0] != N or weights.shape[0] != N:
        raise ValueError("bone_idx/weights 的行数必须等于顶点数")

    # 统一矩阵为 (B,4,4)
    if skin_mats.ndim == 2 and skin_mats.shape[1] == 16:
        skin_mats = skin_mats.reshape(-1, 4, 4)
    if skin_mats.ndim != 3 or skin_mats.shape[1:] != (4, 4):
        raise ValueError(f"skin_mats 形状应为 (B,4,4) 或 (B,16)，实际 {skin_mats.shape}")
    B = skin_mats.shape[0]

    # 钳制索引 + 负索引权重置零
    idx = np.clip(bone_idx, 0, B - 1)
    w = normalize_weights(np.where(bone_idx >= 0, weights, 0.0))

    # 对每个有效骨骼槽累加：out += w[:,k] · (M[idx[:,k]] · [pos;1])
    ones = np.ones((N, 1), dtype=np.float64)
    pos_h = np.hstack([bind_pos, ones])  # (N,4)
    out = np.zeros((N, 3), dtype=np.float64)
    for k in range(4):
        # skin_mats[idx[:,k]] -> (N,4,4); pos_h[:,None,:] -> (N,1,4)
        t = np.einsum("nij,nj->ni", skin_mats[idx[:, k]], pos_h)  # (N,4)
        out += w[:, k, None] * t[:, :3]
    return out


def _selftest() -> None:
    # 合成数据：2 根骨骼，2 个顶点
    # 骨骼 0 = 单位阵（不动），骨骼 1 = 沿 X 平移 2.0
    mats = np.stack([
        np.eye(4),
        np.array([[1, 0, 0, 2],
                  [0, 1, 0, 0],
                  [0, 0, 1, 0],
                  [0, 0, 0, 1]], dtype=np.float64),
    ])
    bind = np.array([[1.0, 0.0, 0.0],
                     [0.0, 1.0, 0.0]])
    # v0 完全受骨骼 1 影响（应平移到 x=3）
    # v1 完全受骨骼 0 影响（不动）
    idx = np.array([[1, 0, 0, 0],
                    [0, 0, 0, 0]])
    wgt = np.array([[1.0, 0.0, 0.0, 0.0],
                    [1.0, 0.0, 0.0, 0.0]])
    out = lbs_positions(bind, idx, wgt, mats)
    assert np.allclose(out[0], [3.0, 0.0, 0.0], atol=1e-9), out
    assert np.allclose(out[1], [0.0, 1.0, 0.0], atol=1e-9), out

    # 五五开混合：骨骼 1 平移 2 的 50% => x=2
    idx2 = np.array([[1, 0, 0, 0]])
    wgt2 = np.array([[0.5, 0.5, 0.0, 0.0]])
    out2 = lbs_positions(bind[:1], idx2, wgt2, mats)
    assert np.allclose(out2[0], [2.0, 0.0, 0.0], atol=1e-9), out2

    # 负索引（空槽）应被忽略：槽0 索引 -1 权重 0.7 被丢弃，只剩槽1 索引0 权重1.0
    idx3 = np.array([[-1, 0, 0, 0]])
    wgt3 = np.array([[0.7, 1.0, 0.0, 0.0]])
    out3 = lbs_positions(bind[:1], idx3, wgt3, mats)
    assert np.allclose(out3[0], [1.0, 0.0, 0.0], atol=1e-9), out3

    print("lbs self-test PASS: translation / blend / negative-slot all correct")


if __name__ == "__main__":
    _selftest()
