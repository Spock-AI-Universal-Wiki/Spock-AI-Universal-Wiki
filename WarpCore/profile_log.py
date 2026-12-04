"""Optional query-path profile logging for Ask AI / Deep Dive.

Records named spans (embed, vec, FTS, hybrid, retrieve, pack, llm) to JSONL
under logs/profile_sessions/. Soft-imports gputaskman for GPU/CPU anchors when
available; spans still work without it.
"""

from __future__ import annotations

import hashlib
import json
import platform
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

_active_session: ContextVar[Optional["ProfileSession"]] = ContextVar(
    "spock_profile_session", default=None
)

DEFAULT_SAMPLE_INTERVAL_MS = 100
MIB = 1024 * 1024


def host_platform_label() -> str:
    """Short OS label for Win vs Linux profile comparisons."""
    sys_name = (platform.system() or "").strip().lower()
    if sys_name.startswith("win"):
        return "windows"
    if sys_name.startswith("linux"):
        return "linux"
    if sys_name == "darwin":
        return "macos"
    return sys_name or "unknown"


def _spock_root() -> Path:
    try:
        from spock_shell.paths import ROOT

        return Path(ROOT)
    except Exception:
        return Path(__file__).resolve().parent.parent


def profile_sessions_dir(root: Optional[Path] = None) -> Path:
    base = Path(root) if root is not None else _spock_root()
    return base / "logs" / "profile_sessions"


def current_session() -> Optional["ProfileSession"]:
    return _active_session.get()


def profile_enabled(ctx: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(ctx, dict):
        return False
    val = ctx.get("profile_logging_enabled", False)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def sample_interval_sec(ctx: Optional[Dict[str, Any]]) -> float:
    ms = DEFAULT_SAMPLE_INTERVAL_MS
    if isinstance(ctx, dict) and ctx.get("profile_sample_interval_ms") is not None:
        try:
            ms = int(ctx.get("profile_sample_interval_ms"))
        except (TypeError, ValueError):
            ms = DEFAULT_SAMPLE_INTERVAL_MS
    ms = max(20, min(2000, ms))
    return ms / 1000.0


def _question_hash(question: str) -> str:
    raw = (question or "").encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class ProfileSpan:
    name: str
    start_mono: float
    start_wall: float
    end_mono: Optional[float] = None
    end_wall: Optional[float] = None
    duration_ms: Optional[float] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def set_meta(self, **kwargs: Any) -> None:
        self.meta.update(kwargs)


@dataclass
class ProfileSample:
    monotonic: float
    wall_time: float
    snapshot: Dict[str, Any]


class ProfileSession:
    """One Ask/Deep Dive profile run: spans + optional gputaskman samples."""

    def __init__(
        self,
        *,
        mode: str = "ask",
        question: str = "",
        filter_clause: str = "",
        sample_interval: float = 0.1,
        out_dir: Optional[Path] = None,
        enable_gpu: bool = True,
        sample_fn_factory: Optional[Callable[[], Any]] = None,
        warm_up: bool = True,
    ) -> None:
        self.session_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        self.mode = (mode or "ask").strip().lower() or "ask"
        self.question_hash = _question_hash(question)
        self.filter_clause = (filter_clause or "")[:500]
        self.platform = host_platform_label()
        self.sample_interval = max(0.02, float(sample_interval or 0.1))
        self.out_dir = Path(out_dir) if out_dir else profile_sessions_dir()
        self.enable_gpu = bool(enable_gpu)
        self._sample_fn_factory = sample_fn_factory
        self.warm_up = bool(warm_up)

        self.start_mono = time.monotonic()
        self.start_wall = time.time()
        self.end_mono: Optional[float] = None
        self.end_wall: Optional[float] = None

        self.spans: List[ProfileSpan] = []
        self.samples: List[ProfileSample] = []
        self.gputaskman = False
        self.gpu_error: Optional[str] = None

        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._token = None
        self._file: Optional[Any] = None
        self._path: Optional[Path] = None

    @property
    def path(self) -> Optional[Path]:
        return self._path

    def start(self) -> "ProfileSession":
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._path = self.out_dir / f"{self.session_id}.jsonl"
        self._file = open(self._path, "a", encoding="utf-8", newline="\n")
        self._write(
            {
                "event": "session_start",
                "session_id": self.session_id,
                "mode": self.mode,
                "platform": self.platform,
                "question_hash": self.question_hash,
                "filter_clause": self.filter_clause or None,
                "wall_time": self.start_wall,
                "monotonic": self.start_mono,
                "sample_interval_sec": self.sample_interval,
            }
        )
        self._token = _active_session.set(self)
        if self.enable_gpu:
            self._start_sampler()
        else:
            self._ready.set()
        return self

    def _start_sampler(self) -> None:
        self._running = True
        self._thread = threading.Thread(
            target=self._sampler_main,
            name=f"spock-profile-{self.session_id}",
            daemon=True,
        )
        self._thread.start()
        # Wait for source() warm-up + first ready (bounded).
        self._ready.wait(timeout=20.0)

    def _sampler_main(self) -> None:
        try:
            if self._sample_fn_factory is not None:
                sample_fn = self._sample_fn_factory()
                self.gputaskman = True
                self._ready.set()
                self._profile_loop(sample_fn)
                return
            try:
                from gputaskman.record import source  # type: ignore
            except ImportError as e:
                self.gpu_error = f"ImportError: {e}"
                self.gputaskman = False
                self._ready.set()
                return
            except Exception as e:  # pragma: no cover
                self.gpu_error = f"{type(e).__name__}: {e}"
                self.gputaskman = False
                self._ready.set()
                return

            try:
                with source(0, host=True, system=True) as sample_fn:
                    self.gputaskman = True
                    # source() already warms ~1s; mark ready so Ask can proceed.
                    self._ready.set()
                    self._profile_loop(sample_fn)
            except Exception as e:
                self.gpu_error = f"{type(e).__name__}: {e}"
                self.gputaskman = False
                self._ready.set()
        finally:
            self._ready.set()

    def _profile_loop(self, sample_fn: Callable[[], dict]) -> None:
        while self._running:
            t0 = time.monotonic()
            try:
                snap = sample_fn()
                sample = ProfileSample(
                    monotonic=t0,
                    wall_time=time.time(),
                    snapshot=snap if isinstance(snap, dict) else {},
                )
                with self._lock:
                    self.samples.append(sample)
                self._write(
                    {
                        "event": "sample",
                        "session_id": self.session_id,
                        "monotonic": sample.monotonic,
                        "wall_time": sample.wall_time,
                        "taken": (sample.snapshot or {}).get("taken"),
                        "snapshot": sample.snapshot,
                    }
                )
            except Exception:
                pass
            elapsed = time.monotonic() - t0
            time.sleep(max(0.0, self.sample_interval - elapsed))

    def _write(self, obj: Dict[str, Any]) -> None:
        if self._file is None:
            return
        try:
            with self._lock:
                self._file.write(
                    json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":"))
                    + "\n"
                )
                self._file.flush()
        except Exception:
            pass

    def end(self) -> Dict[str, Any]:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.end_mono = time.monotonic()
        self.end_wall = time.time()
        for sp in self.spans:
            if not sp.metrics:
                sp.metrics = correlate_span_metrics(sp, self.samples)
        summary = self.summary()
        self._write(
            {
                "event": "session_end",
                "session_id": self.session_id,
                "wall_time": self.end_wall,
                "monotonic": self.end_mono,
                "duration_ms": int((self.end_mono - self.start_mono) * 1000),
                "gputaskman": self.gputaskman,
                "gpu_error": self.gpu_error,
                "summary": summary,
            }
        )
        try:
            if self._file is not None:
                self._file.close()
        except Exception:
            pass
        self._file = None
        if self._token is not None:
            try:
                _active_session.reset(self._token)
            except Exception:
                _active_session.set(None)
            self._token = None
        return summary

    def record_span(self, span: ProfileSpan) -> None:
        span.metrics = correlate_span_metrics(span, self.samples)
        with self._lock:
            self.spans.append(span)
        self._write(
            {
                "event": "span",
                "session_id": self.session_id,
                "name": span.name,
                "start_mono": span.start_mono,
                "end_mono": span.end_mono,
                "start_wall": span.start_wall,
                "end_wall": span.end_wall,
                "duration_ms": span.duration_ms,
                "meta": span.meta,
                "metrics": span.metrics,
            }
        )

    def span_ms(self, name: str) -> Optional[float]:
        for sp in reversed(self.spans):
            if sp.name == name and sp.duration_ms is not None:
                return float(sp.duration_ms)
        return None

    def summary(self) -> Dict[str, Any]:
        by_name: Dict[str, float] = {}
        for sp in self.spans:
            if sp.duration_ms is None:
                continue
            # Prefer outermost / last occurrence for stage keys.
            by_name[sp.name] = float(sp.duration_ms)

        gpu_utils: List[float] = []
        vram: List[float] = []
        cpu: List[float] = []
        for s in self.samples:
            m = extract_sample_metrics(s.snapshot)
            if m.get("util_gpu") is not None:
                gpu_utils.append(float(m["util_gpu"]))
            if m.get("vram_used") is not None:
                vram.append(float(m["vram_used"]))
            if m.get("cpu_pct") is not None:
                cpu.append(float(m["cpu_pct"]))

        out: Dict[str, Any] = {
            "session_id": self.session_id,
            "platform": self.platform,
            "gputaskman": self.gputaskman,
            "gpu_error": self.gpu_error,
            "path": str(self._path) if self._path else None,
            "embed_ms": by_name.get("embed_query"),
            "vec_ms": by_name.get("vector_search"),
            "fts_ms": by_name.get("fts_search"),
            "hybrid_ms": by_name.get("hybrid_search"),
            "retrieve_ms": by_name.get("retrieve"),
            "pack_ms": by_name.get("pack"),
            "llm_ms": by_name.get("llm"),
            "gpu_avg": round(sum(gpu_utils) / len(gpu_utils), 2) if gpu_utils else None,
            "gpu_max": round(max(gpu_utils), 2) if gpu_utils else None,
            "vram_peak_mib": round(max(vram) / MIB, 2) if vram else None,
            "cpu_avg": round(sum(cpu) / len(cpu), 2) if cpu else None,
            "sample_count": len(self.samples),
            "span_count": len(self.spans),
        }
        return out

    def summary_line(self) -> str:
        s = self.summary()
        bits: List[str] = ["profile"]
        for key, label in (
            ("embed_ms", "embed"),
            ("vec_ms", "vec"),
            ("fts_ms", "fts"),
            ("hybrid_ms", "hybrid"),
            ("pack_ms", "pack"),
            ("llm_ms", "llm"),
        ):
            val = s.get(key)
            if val is not None:
                bits.append(f"{label} {val:.0f}ms")
        if s.get("gpu_avg") is not None:
            bits.append(f"gpu~{s['gpu_avg']:.0f}%")
        elif not s.get("gputaskman"):
            bits.append("no-gputaskman")
        return " · ".join(bits)


def extract_sample_metrics(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    snap = snapshot or {}
    out: Dict[str, Any] = {}
    device = snap.get("device") if isinstance(snap.get("device"), dict) else {}
    system = snap.get("system") if isinstance(snap.get("system"), dict) else {}
    cpu = system.get("cpu") if isinstance(system.get("cpu"), dict) else {}
    ram = system.get("ram") if isinstance(system.get("ram"), dict) else {}

    if device.get("util_gpu") is not None:
        try:
            out["util_gpu"] = float(device["util_gpu"])
        except (TypeError, ValueError):
            pass
    if snap.get("vram_used") is not None:
        try:
            out["vram_used"] = float(snap["vram_used"])
        except (TypeError, ValueError):
            pass
    # Research script used system.cpu_pct; real gputaskman uses system.cpu.pct
    if cpu.get("pct") is not None:
        try:
            out["cpu_pct"] = float(cpu["pct"])
        except (TypeError, ValueError):
            pass
    elif system.get("cpu_pct") is not None:
        try:
            out["cpu_pct"] = float(system["cpu_pct"])
        except (TypeError, ValueError):
            pass
    if ram.get("used") is not None:
        try:
            out["ram_used"] = float(ram["used"])
        except (TypeError, ValueError):
            pass
    elif system.get("ram_used") is not None:
        try:
            out["ram_used"] = float(system["ram_used"])
        except (TypeError, ValueError):
            pass

    top = None
    for key in ("top_cpu", "top_ram"):
        rows = system.get(key)
        if isinstance(rows, list) and rows:
            row = rows[0]
            if isinstance(row, dict) and row.get("name"):
                top = {
                    "name": row.get("name"),
                    "pid": row.get("pid"),
                    "cpu_pct": row.get("cpu_pct"),
                    "rss": row.get("rss"),
                }
                break
    if top:
        out["top_process"] = top
    return out


def correlate_span_metrics(
    span: ProfileSpan, samples: List[ProfileSample]
) -> Dict[str, Any]:
    """Aggregate overlapping gputaskman samples for a span window."""
    if span.end_mono is None or span.start_mono is None:
        return {}
    overlapping = [
        s
        for s in samples
        if span.start_mono <= s.monotonic <= span.end_mono
    ]
    if not overlapping:
        before = [s for s in samples if s.monotonic < span.start_mono]
        after = [s for s in samples if s.monotonic > span.end_mono]
        if before:
            overlapping.append(before[-1])
        if after:
            overlapping.append(after[0])
    if not overlapping:
        return {}

    gpu_utils: List[float] = []
    vram: List[float] = []
    cpu: List[float] = []
    top = None
    for s in overlapping:
        m = extract_sample_metrics(s.snapshot)
        if m.get("util_gpu") is not None:
            gpu_utils.append(float(m["util_gpu"]))
        if m.get("vram_used") is not None:
            vram.append(float(m["vram_used"]))
        if m.get("cpu_pct") is not None:
            cpu.append(float(m["cpu_pct"]))
        if top is None and m.get("top_process"):
            top = m["top_process"]

    out: Dict[str, Any] = {
        "sample_count": len(overlapping),
        "avg_gpu_util_pct": round(sum(gpu_utils) / len(gpu_utils), 2) if gpu_utils else None,
        "max_gpu_util_pct": round(max(gpu_utils), 2) if gpu_utils else None,
        "avg_vram_used_mib": round((sum(vram) / len(vram)) / MIB, 2) if vram else None,
        "max_vram_used_mib": round(max(vram) / MIB, 2) if vram else None,
        "avg_cpu_util_pct": round(sum(cpu) / len(cpu), 2) if cpu else None,
    }
    if top:
        out["top_process"] = top
    return out


@contextmanager
def span(name: str, **meta: Any) -> Iterator[ProfileSpan]:
    """Record a named span on the active profile session (no-op if none)."""
    session = current_session()
    sp = ProfileSpan(
        name=name,
        start_mono=time.monotonic(),
        start_wall=time.time(),
        meta=dict(meta),
    )
    try:
        yield sp
    finally:
        sp.end_mono = time.monotonic()
        sp.end_wall = time.time()
        sp.duration_ms = round((sp.end_mono - sp.start_mono) * 1000.0, 3)
        if session is not None:
            session.record_span(sp)


def start_session(
    *,
    mode: str,
    question: str = "",
    filter_clause: str = "",
    ctx: Optional[Dict[str, Any]] = None,
    out_dir: Optional[Path] = None,
    enable_gpu: bool = True,
    sample_fn_factory: Optional[Callable[[], Any]] = None,
    warm_up: bool = True,
) -> Optional[ProfileSession]:
    """Start a profile session when ctx.profile_logging_enabled is true."""
    if not profile_enabled(ctx):
        return None
    # Avoid nesting: end prior session if any.
    prior = current_session()
    if prior is not None:
        try:
            prior.end()
        except Exception:
            pass
    session = ProfileSession(
        mode=mode,
        question=question,
        filter_clause=filter_clause,
        sample_interval=sample_interval_sec(ctx),
        out_dir=out_dir,
        enable_gpu=enable_gpu,
        sample_fn_factory=sample_fn_factory,
        warm_up=warm_up,
    )
    return session.start()


def end_session(session: Optional[ProfileSession]) -> Optional[Dict[str, Any]]:
    if session is None:
        return None
    try:
        return session.end()
    except Exception:
        return None


_STAGE_KEYS = (
    "retrieve_ms",
    "pack_ms",
    "llm_ms",
    "ttft_ms",
    "gen_ms",
    "gen_tps",
    "out_tokens",
    "total_ms",
)


def attach_profile_to_timing(
    timing: Optional[Dict[str, Any]],
    profile_summary: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Merge compact profile aggregates into a timing/stats dict."""
    out = dict(timing or {})
    stages = dict(out.get("stage_timings") or {})
    for key in _STAGE_KEYS:
        if key in out and key not in stages:
            stages[key] = out[key]
    if not profile_summary:
        if stages:
            out["stage_timings"] = stages
        return out
    profile = {
        k: v
        for k, v in profile_summary.items()
        if k
        in (
            "session_id",
            "platform",
            "gputaskman",
            "gpu_error",
            "path",
            "embed_ms",
            "vec_ms",
            "fts_ms",
            "hybrid_ms",
            "retrieve_ms",
            "pack_ms",
            "llm_ms",
            "gpu_avg",
            "gpu_max",
            "vram_peak_mib",
            "cpu_avg",
            "sample_count",
            "span_count",
        )
    }
    stages["profile"] = profile
    out["stage_timings"] = stages
    out["profile"] = profile
    # Prefer finer-grained pack from profile when Ask previously left pack_ms=0
    if out.get("pack_ms") in (None, 0) and profile.get("pack_ms") is not None:
        out["pack_ms"] = int(round(float(profile["pack_ms"])))
        stages["pack_ms"] = out["pack_ms"]
    return out


def format_profile_bits(profile_summary: Optional[Dict[str, Any]]) -> str:
    if not profile_summary:
        return ""
    # Reconstruct a short line without requiring a live session.
    bits: List[str] = ["profile"]
    for key, label in (
        ("embed_ms", "embed"),
        ("vec_ms", "vec"),
        ("fts_ms", "fts"),
        ("hybrid_ms", "hybrid"),
        ("pack_ms", "pack"),
        ("llm_ms", "llm"),
    ):
        val = profile_summary.get(key)
        if val is not None:
            try:
                bits.append(f"{label} {float(val):.0f}ms")
            except (TypeError, ValueError):
                pass
    if profile_summary.get("gpu_avg") is not None:
        try:
            bits.append(f"gpu~{float(profile_summary['gpu_avg']):.0f}%")
        except (TypeError, ValueError):
            pass
    elif not profile_summary.get("gputaskman"):
        bits.append("no-gputaskman")
    return " · ".join(bits) if len(bits) > 1 else ""
