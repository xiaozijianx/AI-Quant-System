# -*- coding: utf-8 -*-
"""
lib/factor_rl/vocab.py -- RL 因子挖掘词表 (深度复刻 AlphaMaster model_core/vocab.py)

token id 分段: feature id ∈ [0, F-1], operator id ∈ [F, F+O-1], 两段严格不相交。
VOCAB_VERSION 由「有序 token 名称列表 + 特征语义签名」确定性派生:
    VOCAB_VERSION = "v" + sha256("\\n".join(token_names) + "\\n#feature_semantics\\n"
                                 + FEATURE_SEMANTICS_SIGNATURE).hexdigest()[:12]
特征语义签名涵盖每个特征的归一化口径与表达式原文 (见 features.FEATURE_SEMANTICS_SIGNATURE),
因此"名称不变但取值口径变了"也会改变版本号, 旧 checkpoint 会被显式拒绝加载。
相同输入 -> 相同版本; 任意组成/顺序/特征口径变化 -> 不同版本。
checkpoint 加载时严格校验版本, 不匹配拒绝加载。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .features import FEATURE_NAMES, FEATURE_SEMANTICS_SIGNATURE
from .ops import OPERATOR_NAMES


class VocabVersionMismatchError(Exception):
    """加载产物版本 ≠ 当前派生 VOCAB_VERSION"""


def compute_vocab_version(token_names, feature_semantics: str = "") -> str:
    """token 名称序列 (+ 特征语义签名) -> 版本号

    feature_semantics 为空时退化为"仅 token 名称"的旧口径, 供按名核对时使用;
    FormulaVocab.version 始终传入 features.FEATURE_SEMANTICS_SIGNATURE。
    """
    payload = "\n".join(token_names)
    if feature_semantics:
        payload = payload + "\n#feature_semantics\n" + feature_semantics
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return "v" + digest[:12]


@dataclass(frozen=True)
class FormulaVocab:
    feature_names: tuple
    operator_names: tuple

    @property
    def feature_count(self) -> int:
        return len(self.feature_names)

    @property
    def operator_offset(self) -> int:
        return self.feature_count

    @property
    def token_names(self) -> tuple:
        return self.feature_names + self.operator_names

    @property
    def size(self) -> int:
        return len(self.token_names)

    @property
    def version(self) -> str:
        return compute_vocab_version(self.token_names, FEATURE_SEMANTICS_SIGNATURE)

    def verify(self, artifact_version: str) -> None:
        current = self.version
        if artifact_version != current:
            raise VocabVersionMismatchError(
                f"词表版本不匹配: 产物版本 {artifact_version!r} != 当前派生版本 {current!r}"
            )


def _build_formula_vocab() -> FormulaVocab:
    feature_names = tuple(FEATURE_NAMES)
    operator_names = tuple(OPERATOR_NAMES)

    feat_set = set(feature_names)
    op_set = set(operator_names)

    if len(feat_set) != len(feature_names):
        raise ValueError("feature 名称存在重复")
    if len(op_set) != len(operator_names):
        raise ValueError("operator 名称存在重复")
    overlap = feat_set & op_set
    if overlap:
        raise ValueError(f"feature 与 operator 名称冲突: {sorted(overlap)}")

    vocab = FormulaVocab(feature_names=feature_names, operator_names=operator_names)
    if vocab.size != len(feature_names) + len(operator_names):
        raise ValueError("词表计数不一致")
    if len(set(vocab.token_names)) != vocab.size:
        raise ValueError("token 名称存在重复或缺失")
    return vocab


FORMULA_VOCAB = _build_formula_vocab()
FEATURE_NAMES_TUPLE = FORMULA_VOCAB.feature_names
VOCAB_VERSION = FORMULA_VOCAB.version
