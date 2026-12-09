"""Validated, persistent parameters; each scan freezes its own snapshot."""
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal
from . import config


class SimilarityParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    threshold: float = Field(default=.50, ge=0, le=1)
    grid_size: int = Field(default=3, ge=2, le=4)
    global_weight: float = Field(default=.55, ge=0, le=1)
    aligned_weight: float = Field(default=.15, ge=0, le=1)
    coverage_weight: float = Field(default=.30, ge=0, le=1)
    block_threshold: float = Field(default=.25, ge=0, le=1)
    block_match_ratio: float = Field(default=.55, ge=0, le=1)
    block_thresholds: list[float | None] = Field(default_factory=list, max_length=16)
    group_check: Literal["both", "head", "center"] = "both"
    scan_limit: int = Field(default=0, ge=0, le=10000)  # 0 means all
    inference_batch: int = Field(default=2, ge=1, le=8)
    candidate_lookback: int = Field(default=20, ge=0, le=10000)
    center_priority: bool = False
    center_threshold: float = Field(default=.60, ge=0, le=1)
    center_match_ratio: float = Field(default=.75, ge=0, le=1)
    edge_priority: bool = False
    edge_threshold: float = Field(default=.90, ge=0, le=1)
    center_min_matches: int = Field(default=3, ge=1, le=16)
    center_block_threshold: float = Field(default=.60, ge=0, le=1)
    shift_priority: bool = False
    shift_threshold: float = Field(default=.90, ge=0, le=1)
    text_priority: bool = False
    text_global_threshold: float = Field(default=.40, ge=0, le=1)
    ocr_bottom_fraction: float = Field(default=.30, gt=0, le=1)
    ocr_min_confidence: float = Field(default=.75, ge=0, le=1)
    ocr_min_chars: int = Field(default=2, ge=1, le=100)
    color_guard: bool = False
    color_similarity_min: float = Field(default=.60, ge=0, le=1)
    scale_priority: bool = False
    scale_threshold: float = Field(default=.80, ge=0, le=1)
    scale_global_min: float = Field(default=.50, ge=0, le=1)
    scale_min_gain: float = Field(default=.10, ge=0, le=1)

    @model_validator(mode="after")
    def weight_sum(self):
        if abs(self.global_weight + self.aligned_weight + self.coverage_weight - 1) > 1e-6:
            raise ValueError("三项相似度权重之和必须为 100%")
        if self.block_thresholds and len(self.block_thresholds) != self.grid_size ** 2:
            raise ValueError("逐块阈值数量必须与分块数量一致；切换分块方式后请重新设置")
        if any(value is not None and not 0 <= value <= 1 for value in self.block_thresholds):
            raise ValueError("逐块匹配阈值应在 0～1 之间")
        if self.center_priority and self.center_min_matches > self.grid_size * (2 if self.grid_size % 2 == 0 else 1):
            raise ValueError("中间命中块数不能超过当前网格中间列的块数")
        return self


def defaults():
    return SimilarityParameters().model_dump()


def load():
    return SimilarityParameters.model_validate(config.load_settings().get("image_similarity", {})).model_dump()


def save(parameters):
    value = SimilarityParameters.model_validate(parameters).model_dump()
    settings = config.load_settings()
    config.save_settings({**settings, "image_similarity": value})
    return value
