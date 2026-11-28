"""L2 感知层：实时世界扫描、不可变能力档案、低开销事件监听、低 Token 仪表盘压缩与车道实测。"""

from server.perception.capability import CapabilityProfile, build_capability_profile
from server.perception.compressor import (
    SHORT,
    DashInput,
    build_dashboard,
    estimate_tokens,
    fit_budget,
    lane_sample_positions,
)
from server.perception.lane_audit import (
    CLASSES,
    EPS,
    NAMES,
    LaneReal,
    average,
    feed_boxes,
    lane_notes,
    lane_real,
)
from server.perception.scanner import FREE, GRID_CHUNK, MARGIN_CACHE_TTL_S, SITE_FREE, Grid, PerceptionEngine
from server.perception.watcher import EventWatcher, MergedEvent, merge_key

__all__ = [
    "CapabilityProfile",
    "build_capability_profile",
    "SHORT",
    "DashInput",
    "build_dashboard",
    "estimate_tokens",
    "fit_budget",
    "lane_sample_positions",
    "CLASSES",
    "EPS",
    "NAMES",
    "LaneReal",
    "average",
    "feed_boxes",
    "lane_notes",
    "lane_real",
    "FREE",
    "GRID_CHUNK",
    "MARGIN_CACHE_TTL_S",
    "SITE_FREE",
    "Grid",
    "PerceptionEngine",
    "EventWatcher",
    "MergedEvent",
    "merge_key",
]
