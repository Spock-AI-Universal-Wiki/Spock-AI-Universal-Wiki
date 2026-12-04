"""Local pack tokenizer prefers in-process backends over HTTP /tokenize."""

from pathlib import Path
from unittest.mock import patch

from WarpCore.local_tokenize import (
    clear_tokenizer_cache,
    make_pack_token_measure,
    resolve_chat_gguf_path,
)


ROOT = Path(__file__).resolve().parent.parent


def test_resolve_chat_gguf_from_first_models():
    path = resolve_chat_gguf_path(root=ROOT)
    assert path is not None
    assert path.lower().endswith(".gguf")
    assert Path(path).is_file()


def test_local_measure_uses_toknroll_not_http():
    clear_tokenizer_cache()
    calls = {"n": 0}

    def _http(_text: str, _url: str):
        calls["n"] += 1
        return 7

    measure, meta = make_pack_token_measure(
        chat_url="http://127.0.0.1:8081",
        http_token_count=_http,
    )
    assert measure is not None
    assert meta.get("local") is True
    assert str(meta.get("backend") or "").startswith("toknroll")
    n = measure("hello world from Spock Deep Dive pack")
    assert isinstance(n, int) and n > 0
    assert measure("hello world from Spock Deep Dive pack") == n  # cache
    assert calls["n"] == 0


def test_http_fallback_when_no_gguf(tmp_path: Path):
    clear_tokenizer_cache()
    calls = {"n": 0}

    def _http(text: str, _url: str):
        calls["n"] += 1
        return 3 if text == "ok" else max(1, len(text) // 4)

    with patch(
        "WarpCore.local_tokenize.resolve_chat_tokenizer_source",
        return_value=None,
    ):
        measure, meta = make_pack_token_measure(
            chat_url="http://127.0.0.1:8081",
            http_token_count=_http,
        )
    assert measure is not None
    assert meta.get("local") is False
    assert meta.get("backend") == "llama-server-/tokenize"
    assert measure("abcd") == 1
    assert calls["n"] >= 2
