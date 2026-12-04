"""Unit tests for WarpCore.profile_log (spans + soft gputaskman + correlate)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from WarpCore.config_defaults import merge_ctx_settings
from WarpCore.profile_log import (
    ProfileSample,
    ProfileSession,
    ProfileSpan,
    attach_profile_to_timing,
    correlate_span_metrics,
    current_session,
    end_session,
    format_profile_bits,
    profile_enabled,
    sample_interval_sec,
    span,
    start_session,
)


def test_profile_ctx_knobs():
    assert merge_ctx_settings(None)["profile_logging_enabled"] is False
    assert merge_ctx_settings(None)["profile_sample_interval_ms"] == 100
    assert merge_ctx_settings({"profile_logging_enabled": "on"})[
        "profile_logging_enabled"
    ] is True
    assert merge_ctx_settings({"profile_sample_interval_ms": 5})[
        "profile_sample_interval_ms"
    ] == 20
    assert merge_ctx_settings({"profile_sample_interval_ms": 99999})[
        "profile_sample_interval_ms"
    ] == 2000
    assert profile_enabled({"profile_logging_enabled": True})
    assert not profile_enabled({})
    assert abs(sample_interval_sec({"profile_sample_interval_ms": 250}) - 0.25) < 1e-9


def test_span_timing_without_gpu(tmp_path: Path):
    session = ProfileSession(
        mode="ask",
        question="how does hybrid search work?",
        out_dir=tmp_path,
        enable_gpu=False,
    )
    session.start()
    assert current_session() is session
    with span("embed_query") as sp:
        time.sleep(0.01)
        sp.set_meta(url="http://localhost/embeddings")
    with span("vector_search") as sp:
        time.sleep(0.005)
        sp.set_meta(sql_kind="vec", fallback=False, hit_count=3)
    with span("fts_search"):
        time.sleep(0.002)
    summary = end_session(session)
    assert current_session() is None
    assert summary is not None
    assert summary["gputaskman"] is False
    assert summary["embed_ms"] is not None and summary["embed_ms"] >= 5
    assert summary["vec_ms"] is not None
    assert summary["fts_ms"] is not None
    assert session.path and session.path.is_file()
    lines = session.path.read_text(encoding="utf-8").strip().splitlines()
    events = [json.loads(line)["event"] for line in lines]
    assert events[0] == "session_start"
    assert "span" in events
    assert events[-1] == "session_end"


def test_start_session_respects_flag(tmp_path: Path):
    assert (
        start_session(mode="ask", question="q", ctx={"profile_logging_enabled": False})
        is None
    )
    session = start_session(
        mode="deep_dive",
        question="q",
        ctx={"profile_logging_enabled": True, "profile_sample_interval_ms": 50},
        out_dir=tmp_path,
        enable_gpu=False,
    )
    assert session is not None
    end_session(session)


def test_soft_import_missing_gputaskman(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import builtins

    real_import = builtins.__import__

    def _blocked(name, *args, **kwargs):
        if name == "gputaskman" or name.startswith("gputaskman."):
            raise ImportError("blocked for test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    session = ProfileSession(
        mode="ask",
        question="q",
        out_dir=tmp_path,
        enable_gpu=True,
        warm_up=False,
    )
    session.start()
    with span("hybrid_search"):
        time.sleep(0.001)
    summary = end_session(session)
    assert summary["gputaskman"] is False
    assert summary["gpu_error"]
    assert summary["hybrid_ms"] is not None


def test_correlate_with_fake_samples():
    span_obj = ProfileSpan(
        name="vector_search",
        start_mono=10.0,
        start_wall=1000.0,
        end_mono=10.2,
        end_wall=1000.2,
        duration_ms=200.0,
    )
    samples = [
        ProfileSample(
            monotonic=10.05,
            wall_time=1000.05,
            snapshot={
                "vram_used": 2 * 1024 * 1024,
                "device": {"util_gpu": 40.0},
                "system": {"cpu": {"pct": 12.5}, "ram": {"used": 8 * 1024 * 1024}},
            },
        ),
        ProfileSample(
            monotonic=10.15,
            wall_time=1000.15,
            snapshot={
                "vram_used": 4 * 1024 * 1024,
                "device": {"util_gpu": 60.0},
                "system": {
                    "cpu": {"pct": 20.0},
                    "top_cpu": [{"name": "llama-server.exe", "pid": 1, "cpu_pct": 18}],
                },
            },
        ),
    ]
    metrics = correlate_span_metrics(span_obj, samples)
    assert metrics["avg_gpu_util_pct"] == 50.0
    assert metrics["max_gpu_util_pct"] == 60.0
    assert metrics["max_vram_used_mib"] == 4.0
    assert metrics["avg_cpu_util_pct"] == 16.25
    assert metrics["top_process"]["name"] == "llama-server.exe"


def test_attach_and_format_profile():
    timing = {"pack_ms": 0, "retrieve_ms": 10, "llm_ms": 100, "total_ms": 120}
    profile = {
        "session_id": "x",
        "gputaskman": False,
        "embed_ms": 12.3,
        "vec_ms": 8.1,
        "fts_ms": 3.0,
        "pack_ms": 4.5,
        "gpu_avg": None,
    }
    out = attach_profile_to_timing(timing, profile)
    assert out["profile"]["embed_ms"] == 12.3
    assert out["stage_timings"]["profile"]["vec_ms"] == 8.1
    assert out["stage_timings"]["retrieve_ms"] == 10
    assert out["stage_timings"]["llm_ms"] == 100
    assert out["pack_ms"] == 4  # filled from profile when was 0
    line = format_profile_bits(profile)
    assert "embed 12ms" in line
    assert "vec 8ms" in line
    assert "no-gputaskman" in line


def test_fake_sampler_factory(tmp_path: Path):
    def factory():
        def sample():
            return {
                "taken": time.time(),
                "vram_used": 1024 * 1024,
                "device": {"util_gpu": 7.0},
                "system": {"cpu": {"pct": 3.0}},
            }

        return sample

    session = ProfileSession(
        mode="ask",
        question="q",
        out_dir=tmp_path,
        enable_gpu=True,
        sample_fn_factory=factory,
        sample_interval=0.05,
    )
    session.start()
    assert session.gputaskman is True
    time.sleep(0.12)
    with span("llm"):
        time.sleep(0.05)
    summary = end_session(session)
    assert summary["gputaskman"] is True
    assert summary["sample_count"] >= 1
    assert summary["gpu_avg"] is not None
