"""Fast local token counting for Deep Dive packing.

Prefer an in-process tokenizer (toknroll on the chat GGUF, or Hugging Face
``tokenizers``) over llama-server ``POST /tokenize``. Exact model tokens keep
pack budgets honest; avoiding HTTP round-trips removes the Deep Dive pack
bottleneck without shrinking ``n_ctx`` or excerpt knobs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

MeasureFn = Callable[[str], int]

_TOKENIZER_CACHE: Dict[str, Any] = {}
_BACKEND_CACHE: Dict[str, str] = {}


def resolve_chat_gguf_path(
    explicit: Optional[str] = None,
    *,
    root: Optional[Path] = None,
) -> Optional[str]:
    """Locate the active chat GGUF for local tokenize (header only)."""
    cand = (explicit or os.environ.get("SPOCK_CHAT_GGUF") or "").strip()
    if cand and Path(cand).is_file():
        return str(Path(cand).resolve())

    try:
        from spock_shell.paths import ROOT as SPOCK_ROOT

        base = Path(root) if root is not None else Path(SPOCK_ROOT)
    except Exception:
        base = Path(root) if root is not None else Path(__file__).resolve().parent.parent

    # first_models_last.json (bringup / Acquire)
    summary = base / "first_models_last.json"
    if summary.is_file():
        try:
            data = json.loads(summary.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict):
            path = str(data.get("chat_gguf_path") or "").strip()
            if path and Path(path).is_file():
                return str(Path(path).resolve())

    # ship_computer.db snapshot from overlay import
    try:
        from spock_shell.paths import SHIP_COMPUTER_DB
        from WarpCore.settings_store import get

        snap = get(SHIP_COMPUTER_DB, "onboarding.first_models", None)
        if isinstance(snap, dict):
            path = str(snap.get("chat_gguf_path") or "").strip()
            if path and Path(path).is_file():
                return str(Path(path).resolve())
    except Exception:
        pass

    return None


def resolve_chat_tokenizer_source(
    explicit_gguf: Optional[str] = None,
    *,
    root: Optional[Path] = None,
) -> Optional[str]:
    """GGUF path, local tokenizer.json dir, or Hub ``owner/repo`` for toknroll."""
    gguf = resolve_chat_gguf_path(explicit_gguf, root=root)
    if gguf:
        return gguf

    try:
        from spock_shell.paths import ROOT as SPOCK_ROOT

        base = Path(root) if root is not None else Path(SPOCK_ROOT)
    except Exception:
        base = Path(root) if root is not None else Path(__file__).resolve().parent.parent

    summary = base / "first_models_last.json"
    model_id = ""
    if summary.is_file():
        try:
            data = json.loads(summary.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                model_id = str(data.get("chat_model_id") or "").strip()
        except (OSError, json.JSONDecodeError):
            pass
    if model_id and "/" in model_id and not model_id.lower().endswith(".gguf"):
        # Official instruct tokenizer often lives on the non-GGUF sibling.
        # toknroll fetches tokenizer metadata only.
        return model_id
    return None


def _load_toknroll(source: str) -> Any:
    import toknroll

    return toknroll.load(source)


def _load_hf_tokenizers(source: str) -> Any:
    from tokenizers import Tokenizer

    path = Path(source)
    if path.is_file() and path.name == "tokenizer.json":
        return Tokenizer.from_file(str(path))
    if path.is_dir():
        tj = path / "tokenizer.json"
        if tj.is_file():
            return Tokenizer.from_file(str(tj))
    raise FileNotFoundError(f"no tokenizer.json for {source}")


def _count_with_backend(tok: Any, backend: str, text: str) -> int:
    if backend.startswith("toknroll"):
        return int(tok.count_tokens(text or ""))
    if backend.startswith("tokenizers"):
        return len(tok.encode(text or "").ids)
    raise RuntimeError(f"unknown tokenizer backend: {backend}")


def get_local_tokenizer(
    source: Optional[str] = None,
    *,
    root: Optional[Path] = None,
) -> Tuple[Optional[Any], str]:
    """Return ``(tokenizer, backend_label)`` or ``(None, "")``."""
    src = (source or resolve_chat_tokenizer_source(root=root) or "").strip()
    if not src:
        return None, ""
    cached = _TOKENIZER_CACHE.get(src)
    if cached is not None:
        return cached, _BACKEND_CACHE.get(src, "cached")

    errors: list[str] = []
    # 1) toknroll (GGUF header / Hub tokenizer metadata)
    try:
        tok = _load_toknroll(src)
        _TOKENIZER_CACHE[src] = tok
        _BACKEND_CACHE[src] = "toknroll"
        return tok, "toknroll"
    except Exception as e:  # pragma: no cover - import/load environment
        errors.append(f"toknroll:{e}")

    # 2) Hugging Face tokenizers (local tokenizer.json only)
    try:
        tok = _load_hf_tokenizers(src)
        _TOKENIZER_CACHE[src] = tok
        _BACKEND_CACHE[src] = "tokenizers"
        return tok, "tokenizers"
    except Exception as e:
        errors.append(f"tokenizers:{e}")

    return None, ""


def make_pack_token_measure(
    *,
    chat_url: str = "",
    gguf_path: Optional[str] = None,
    chars_per_token: float = 2.2,
    http_token_count: Optional[Callable[[str, str], Optional[int]]] = None,
) -> Tuple[Optional[MeasureFn], Dict[str, Any]]:
    """Build a cached ``text -> token_count`` for Deep Dive packing.

    Preference: local toknroll / tokenizers → llama-server ``/tokenize`` → None
    (caller falls back to char budgeting).
    """
    meta: Dict[str, Any] = {
        "backend": "",
        "source": "",
        "local": False,
    }
    source = resolve_chat_tokenizer_source(gguf_path)
    tok, backend = get_local_tokenizer(source)
    cache: Dict[str, int] = {}

    if tok is not None and backend:
        meta["backend"] = backend
        meta["source"] = source or ""
        meta["local"] = True

        def _local(text: str) -> int:
            key = text or ""
            hit = cache.get(key)
            if hit is not None:
                return hit
            n = max(0, int(_count_with_backend(tok, backend, key)))
            cache[key] = n
            return n

        return _local, meta

    # HTTP fallback (slow — same path as before). Caller should pass
    # ``http_token_count`` (typically ``deep_dive.llama_token_count``).
    root = (chat_url or "").rstrip("/")
    if root and callable(http_token_count):
        probe = http_token_count("ok", root)
        if probe is not None:

            def _http(text: str) -> int:
                key = text or ""
                hit = cache.get(key)
                if hit is not None:
                    return hit
                n = http_token_count(key, root)
                if n is None:
                    cpt = float(chars_per_token) if chars_per_token > 0 else 2.2
                    n = max(1, int(len(key) / cpt)) if key else 0
                n = int(n)
                cache[key] = n
                return n

            meta["backend"] = "llama-server-/tokenize"
            meta["source"] = root
            meta["local"] = False
            return _http, meta

    return None, meta


def clear_tokenizer_cache() -> None:
    """Drop process-wide tokenizer handles (tests / model switch)."""
    _TOKENIZER_CACHE.clear()
    _BACKEND_CACHE.clear()
