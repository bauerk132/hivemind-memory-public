"""Synthetic vector strategies; outputs equivalence and timings, never changes retrieval."""
import json
import time
import numpy as np

rng = np.random.default_rng(20261217)
mat = rng.standard_normal((12000, 128)).astype('float32')
query = rng.standard_normal(128).astype('float32')
mask = rng.random(len(mat)) < .2
indices = np.flatnonzero(mask)

def measure(fn):
    samples = []
    for _ in range(20):
        start = time.perf_counter()
        result = fn()
        samples.append((time.perf_counter() - start) * 1000)
    return result, sorted(samples)[18]

def full():
    scores = mat @ query
    scores[~mask] = -np.inf
    return np.argsort(-scores)[:50]

def filtered():
    scores = mat[indices] @ query
    return indices[np.argsort(-scores)[:50]]

def partial():
    scores = mat[indices] @ query
    top = np.argpartition(-scores, 49)[:50]
    return indices[top[np.argsort(-scores[top])]]

reference, full_ms = measure(full)
filtered_ids, filtered_ms = measure(filtered)
partial_ids, partial_ms = measure(partial)
assert np.array_equal(reference, filtered_ids)
assert np.array_equal(reference, partial_ids)
# Illustrative cache generation experiment: same sequence, same vectors, independent
# project updates. Mixed invalidation rebuilds both; separate invalidation rebuilds one.
project_vectors = {'alpha': mat[:2000], 'beta': mat[2000:4000]}
def generations_run(separate):
    cache = {k: v.copy() for k, v in project_vectors.items()}
    for i in range(20):
        changed = 'alpha' if i % 2 == 0 else 'beta'
        keys = [changed] if separate else list(project_vectors)
        for key in keys:
            cache[key] = project_vectors[key].copy()
    return cache
mixed, mixed_ms = measure(lambda: generations_run(False))
separate, separate_ms = measure(lambda: generations_run(True))
assert all(np.array_equal(mixed[key], separate[key]) for key in mixed)
print(json.dumps({
    'experiment': 'illustrative synthetic vector and cache operations',
    'seed': 20261217,
    'rows': len(mat),
    'dimension': mat.shape[1],
    'full_p95_ms': full_ms,
    'prefilter_p95_ms': filtered_ms,
    'partial_p95_ms': partial_ms,
    'equivalent_top50': True,
    'mixed_cache_p95_ms': mixed_ms,
    'separate_cache_p95_ms': separate_ms,
    'equivalent_cached_vectors': True,
}, indent=2))
