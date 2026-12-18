"""Pluggable embedders. Default `hash` needs nothing; `fastembed` is the recommended local upgrade."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

from .errors import HivemindError
from .outbound import scrub


def _normalize_rows(arr: np.ndarray) -> np.ndarray:
    arr = np.asarray(arr, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return arr / norms


def _post_json(url: str, payload: dict, headers: dict, timeout: float = 60) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"content-type": "application/json", **headers}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise HivemindError(f"Embedding request to {url} failed: HTTP {e.code} {detail}") from e
    except urllib.error.URLError as e:
        raise HivemindError(f"Embedding request to {url} failed: {e.reason}") from e


class HashEmbedder:
    min_similarity = 0.1  # cosine floor below which a vector hit is noise
    related_similarity = 0.65  # same-topic threshold used to flag possible conflicts
    """Feature-hashed bag of words + bigrams + char trigrams.

    Deterministic, offline, zero-dependency. Captures lexical overlap and morphology
    (deploy/deployment), not true synonyms. Swap to fastembed for semantic recall.
    """

    def __init__(self, dim: int = 512):
        self.dim = dim
        self.name = f"hash-v1-{dim}"

    @staticmethod
    def _features(text: str):
        words = re.findall(r"[a-z0-9]+", text.lower())
        for w in words:
            yield w, 1.0
            if len(w) > 3:
                padded = f"^{w}$"
                for i in range(len(padded) - 2):
                    yield "#" + padded[i:i + 3], 0.25
        for a, b in zip(words, words[1:]):
            yield f"{a} {b}", 0.6

    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            for feat, weight in self._features(text or ""):
                h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "little")
                out[i, h % self.dim] += weight if (h >> 63) & 1 else -weight
        return _normalize_rows(out)


class FastEmbedEmbedder:
    min_similarity = 0.55  # cosine floor below which a vector hit is noise
    related_similarity = 0.85  # same-topic threshold used to flag possible conflicts
    def __init__(self, model: str = "", cache_dir: str | None = None, *, local_files_only: bool = False):
        try:
            from fastembed import TextEmbedding
        except ImportError as e:
            raise HivemindError("fastembed is not installed: pip install 'hivemind-memory[local-embeddings]'") from e
        self.model_name = model or "BAAI/bge-small-en-v1.5"
        # fastembed defaults to a temp dir that the OS clears; keep the model somewhere stable so it works offline.
        cache = cache_dir or os.environ.get("FASTEMBED_CACHE_PATH") or str(Path.home() / ".cache" / "hivemind" / "fastembed")
        try:
            kwargs = {"local_files_only": True} if local_files_only else {}
            self._model = TextEmbedding(model_name=self.model_name, cache_dir=cache, **kwargs)
        except Exception as e:  # noqa: BLE001 - e.g. first run offline, model not downloaded yet
            raise HivemindError(f"fastembed could not load {self.model_name} from {cache}: {e}") from e
        self.name = f"fastembed:{self.model_name}"

    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray:
        fn = getattr(self._model, "query_embed" if kind == "query" else "passage_embed", None) or self._model.embed
        return _normalize_rows(np.array(list(fn(list(texts))), dtype=np.float32))


class OllamaEmbedder:
    min_similarity = 0.4  # cosine floor below which a vector hit is noise
    related_similarity = 0.8  # same-topic threshold used to flag possible conflicts
    def __init__(self, model: str = ""):
        self.model = model or "nomic-embed-text"
        self.host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
        self.name = f"ollama:{self.model}"

    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray:
        data = _post_json(f"{self.host}/api/embed", {"model": self.model, "input": [scrub(t) for t in texts]}, {})
        return _normalize_rows(np.array(data["embeddings"], dtype=np.float32))


class VoyageEmbedder:
    min_similarity = 0.3  # cosine floor below which a vector hit is noise
    related_similarity = 0.75  # same-topic threshold used to flag possible conflicts
    def __init__(self, model: str = ""):
        self.key = os.environ.get("VOYAGE_API_KEY")
        if not self.key:
            raise HivemindError("VOYAGE_API_KEY is not set")
        self.model = model or "voyage-3.5-lite"
        self.name = f"voyage:{self.model}"

    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray:
        payload = {"model": self.model, "input": [scrub(t) for t in texts], "input_type": "query" if kind == "query" else "document"}
        data = _post_json("https://api.voyageai.com/v1/embeddings", payload, {"authorization": f"Bearer {self.key}"})
        rows = sorted(data["data"], key=lambda d: d["index"])
        return _normalize_rows(np.array([r["embedding"] for r in rows], dtype=np.float32))


class OpenAIEmbedder:
    min_similarity = 0.25  # cosine floor below which a vector hit is noise
    related_similarity = 0.7  # same-topic threshold used to flag possible conflicts
    def __init__(self, model: str = ""):
        self.key = os.environ.get("OPENAI_API_KEY")
        if not self.key:
            raise HivemindError("OPENAI_API_KEY is not set")
        self.model = model or "text-embedding-3-small"
        self.name = f"openai:{self.model}"

    def embed(self, texts: list[str], kind: str = "document") -> np.ndarray:
        data = _post_json(
            "https://api.openai.com/v1/embeddings",
            {"model": self.model, "input": [scrub(t) for t in texts]},
            {"authorization": f"Bearer {self.key}"},
        )
        rows = sorted(data["data"], key=lambda d: d["index"])
        return _normalize_rows(np.array([r["embedding"] for r in rows], dtype=np.float32))


def get_embedder(cfg, *, local_files_only: bool = False):
    kind = (cfg.embedder or "hash").lower()
    if kind == "hash":
        return HashEmbedder()
    if kind == "fastembed":
        try:
            return FastEmbedEmbedder(cfg.embed_model, local_files_only=local_files_only)
        except HivemindError as e:
            if local_files_only or os.environ.get("HIVEMIND_STRICT_EMBEDDER"):
                raise
            # Keep memory usable; sync re-embeds automatically once fastembed is back. `doctor` flags this.
            print(f"hivemind: {e}; falling back to the offline hash embedder.", file=sys.stderr)
            fb = HashEmbedder()
            fb.fallback_from = "fastembed"
            return fb
    if kind == "ollama":
        return OllamaEmbedder(cfg.embed_model)
    if kind == "voyage":
        return VoyageEmbedder(cfg.embed_model)
    if kind == "openai":
        return OpenAIEmbedder(cfg.embed_model)
    raise HivemindError(f"Unknown embedder '{cfg.embedder}'. Use hash, fastembed, ollama, voyage or openai.")
