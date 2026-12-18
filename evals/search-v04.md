# Search benchmark v0.4

The synthetic corpus and harness are evaluation fixtures, not production quality estimates. Run from the checkout with the same Python environment for both measurements. Use the reference and candidate `src` paths; both runs use isolated temporary homes and fixed fixture IDs/timestamps. The harness checks the imported module path and records the corpus, protocol and actual backend identities. Freeze these files before measurement.

```
python tools/search_benchmark.py run --source <baseline-src> --backend hash --output <baseline.json>
python tools/search_benchmark.py run --source <candidate-src> --backend hash --output <candidate.json>
python tools/search_benchmark.py compare <baseline.json> <candidate.json>
```

Repeat with `fastembed`; its model must already be cached, and missing models fail rather than falling back. Ollama, Voyage and OpenAI are optional and require `--allow-external`; they send synthetic fixture text to the selected provider. Their results remain unmeasured until separately run. Compare each backend only with its own baseline.

Top-3 requires every expected source for a multi-source query; false answers count unrelated queries with any result. Wrong top-1 on answerable queries is reported separately. p95 is nearest-rank query latency; peak RSS is process lifetime peak, and context size is the largest rendered UTF-8 context. These operational metrics depend on machine and cache conditions. The quality gate requires no loss in top-3 or increase in unrelated false answers, and rejects incompatible identities. Run `python tools/search_microbench.py` for illustrative synthetic matrix and cache-generation experiments, which do not modify product ranking or predict real workload performance.

The checked-in frozen reference reports were measured on Windows ARM64 with Python 3.12 and cached BAAI/bge-small-en-v1.5. The committed reports record the exact corpus and harness hashes. The baseline has not yet been agreed as the project quality standard. This is a small, synthetic set, and the process peak includes model loading and other benchmark activity. Latencies are single-run observations, not budgets. External providers are unmeasured.

A historical pre-sanitization candidate on the same host matched the reference top-1, top-3 and false-answer counts: hash 0.7, 1.0 and 5/10; FastEmbed 0.7, 0.8 and 7/10. That historical candidate p95 was 0.52 ms and 5.75 ms respectively; peak working set was 44.0 MB and 208.0 MB; maximum context size was 953 and 1,238 bytes. These high false-answer counts limit the practical meaning of a non-regression pass.

The frozen reports provide a non-regression reference, not a production quality standard. `python tools/rc_search_gate.py --hash-report <hash.json> --fastembed-report <fastembed.json>` requires both local backend runs, verifies the frozen corpus, protocol and frozen report identities, checks per-query labels and outcomes, and rejects lower top-three recall or more unrelated false answers. Reported timings and memory are observations, not budgets. The dataset is small and synthetic; optional external providers are unmeasured.
