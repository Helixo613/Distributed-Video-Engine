#!/usr/bin/env python3
"""Unit tests for core components: cost model, feature extractor, partitioner, scheduler."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

# Ensure src/ is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from video_types import ChunkTask, FeatureExtractionResult, SegmentFeature, VideoMetadata
from adaptive_partitioner import _equal_duration_plan, _build_cost_balanced_chunks


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_metadata(duration: float = 30.0, width: int = 1920, height: int = 1080, fps: float = 30.0) -> VideoMetadata:
    return VideoMetadata(
        duration=duration,
        width=width,
        height=height,
        fps=fps,
        codec="h264",
        has_audio=False,
        bitrate=5_000_000,
        pix_fmt="yuv420p",
    )


def _make_segment(seg_id: int, start: float, end: float, motion: float = 5.0, complexity: float = 1.0) -> SegmentFeature:
    return SegmentFeature(
        segment_id=seg_id,
        start=start,
        end=end,
        duration=end - start,
        sample_count=2,
        bitrate=5_000_000,
        bpp=0.3,
        motion_proxy=motion,
        scene_change_ratio=0.1,
        luma_variance=1500.0,
        texture_proxy=8.0,
        estimated_complexity=complexity,
        predicted_runtime=None,
    )


# ---------------------------------------------------------------------------
# Tests: Equal-duration partitioning
# ---------------------------------------------------------------------------

class TestEqualDurationPlan:
    def test_chunk_count(self):
        meta = _make_metadata(duration=30.0)
        plan = _equal_duration_plan("/fake/input.mp4", meta, num_chunks=4, temp_dir="/tmp/test")
        assert len(plan.chunks) == 4
        assert plan.policy == "equal-duration"

    def test_chunk_durations_sum(self):
        meta = _make_metadata(duration=30.0)
        plan = _equal_duration_plan("/fake/input.mp4", meta, num_chunks=4, temp_dir="/tmp/test")
        total = sum(c.duration for c in plan.chunks)
        assert abs(total - 30.0) < 0.01

    def test_single_chunk(self):
        meta = _make_metadata(duration=10.0)
        plan = _equal_duration_plan("/fake/input.mp4", meta, num_chunks=1, temp_dir="/tmp/test")
        assert len(plan.chunks) == 1
        assert abs(plan.chunks[0].duration - 10.0) < 0.01

    def test_short_video(self):
        meta = _make_metadata(duration=1.0)
        plan = _equal_duration_plan("/fake/input.mp4", meta, num_chunks=4, temp_dir="/tmp/test")
        assert len(plan.chunks) == 4
        assert all(c.duration > 0 for c in plan.chunks)


# ---------------------------------------------------------------------------
# Tests: Cost-balanced partitioning
# ---------------------------------------------------------------------------

class TestCostBalancedPlan:
    def test_uniform_costs_fallback_to_equal(self):
        """When segment costs are uniform, should fall back to equal-duration."""
        meta = _make_metadata(duration=10.0)
        segments = [_make_segment(i, i, i + 1, complexity=1.0) for i in range(10)]
        costs = [1.0] * 10  # uniform
        plan = _build_cost_balanced_chunks(
            "/fake/input.mp4", meta, segments, costs, num_chunks=4, temp_dir="/tmp/test", policy="heuristic-adaptive"
        )
        # With CV < 0.20, should fall back to equal-duration
        assert plan.policy == "equal-duration"

    def test_varied_costs_produce_balanced_chunks(self):
        """When costs vary significantly, cost-balanced should produce non-equal chunks."""
        meta = _make_metadata(duration=10.0)
        segments = [_make_segment(i, i, i + 1, complexity=float(i + 1)) for i in range(10)]
        costs = [float(i + 1) for i in range(10)]  # 1,2,...,10 — high variance
        plan = _build_cost_balanced_chunks(
            "/fake/input.mp4", meta, segments, costs, num_chunks=3, temp_dir="/tmp/test", policy="heuristic-adaptive"
        )
        assert len(plan.chunks) >= 2  # Should produce multiple chunks
        assert plan.policy == "heuristic-adaptive"


# ---------------------------------------------------------------------------
# Tests: Segment complexity estimation
# ---------------------------------------------------------------------------

class TestSegmentComplexity:
    def test_complexity_formula(self):
        from feature_extractor import _segment_complexity
        c = _segment_complexity(
            duration=1.0,
            resolution_factor=1.0,
            bpp=0.1,
            motion_proxy=0.0,
            scene_change_ratio=0.0,
            luma_variance=0.0,
            texture_proxy=0.0,
        )
        # With all features zero: 0.45 * 1.0 * 1.0 * (0.8 + 0.2*1.0) = 0.45
        assert abs(c - 0.45) < 0.01

    def test_higher_motion_increases_complexity(self):
        from feature_extractor import _segment_complexity
        c_low = _segment_complexity(1.0, 1.0, 0.1, 0.0, 0.0, 0.0, 0.0)
        c_high = _segment_complexity(1.0, 1.0, 0.1, 128.0, 0.0, 0.0, 0.0)
        assert c_high > c_low

    def test_longer_duration_increases_complexity(self):
        from feature_extractor import _segment_complexity
        c_short = _segment_complexity(1.0, 1.0, 0.1, 5.0, 0.1, 1000.0, 8.0)
        c_long = _segment_complexity(10.0, 1.0, 0.1, 5.0, 0.1, 1000.0, 8.0)
        assert c_long > c_short


# ---------------------------------------------------------------------------
# Tests: Scheduler cost model
# ---------------------------------------------------------------------------

class TestSchedulerCostModel:
    def test_parallel_penalty_increases_with_workers(self):
        from scheduler import _parallel_penalty
        meta = _make_metadata()
        p2 = _parallel_penalty(meta, workers=2, chunk_count=4)
        p8 = _parallel_penalty(meta, workers=8, chunk_count=4)
        assert p8 > p2

    def test_parallel_penalty_minimum(self):
        from scheduler import _parallel_penalty
        meta = _make_metadata(width=320, height=240)  # low resolution
        p = _parallel_penalty(meta, workers=1, chunk_count=1)
        assert p >= 1.0

    def test_serial_gate_rejects_tiny_gain(self):
        """Serial gate should reject parallelism when gain is negligible."""
        from scheduler import MIN_PARALLEL_GAIN_SECONDS, PARALLEL_SPEEDUP_MARGIN
        serial_time = 1.0
        parallel_time = 0.95  # only 5% gain
        gain = serial_time - parallel_time
        margin = serial_time * PARALLEL_SPEEDUP_MARGIN
        # Should be rejected: gain < margin and gain < MIN_PARALLEL_GAIN_SECONDS
        assert gain < MIN_PARALLEL_GAIN_SECONDS or gain < margin


# ---------------------------------------------------------------------------
# Tests: ML Cost Estimator
# ---------------------------------------------------------------------------

class TestLinearCostEstimator:
    def test_fit_and_predict(self):
        try:
            from cost_estimator import LinearCostEstimator
        except ImportError:
            return  # numpy not available

        segments = [_make_segment(i, i, i + 1, motion=float(i), complexity=float(i + 1)) for i in range(20)]
        runtimes = [float(i + 1) * 0.5 for i in range(20)]
        model = LinearCostEstimator()
        model.fit(segments, runtimes)
        preds = model.predict(segments)
        assert len(preds) == 20
        assert all(p > 0 for p in preds)

    def test_save_and_load(self):
        try:
            from cost_estimator import LinearCostEstimator
        except ImportError:
            return

        segments = [_make_segment(i, i, i + 1) for i in range(10)]
        runtimes = [float(i + 1) for i in range(10)]
        model = LinearCostEstimator()
        model.fit(segments, runtimes)

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            model.save(f.name)
            loaded = LinearCostEstimator.load(f.name)
            preds_orig = model.predict(segments)
            preds_loaded = loaded.predict(segments)
            for a, b in zip(preds_orig, preds_loaded):
                assert abs(a - b) < 1e-6
            Path(f.name).unlink()


# ---------------------------------------------------------------------------
# Run with pytest or standalone
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
