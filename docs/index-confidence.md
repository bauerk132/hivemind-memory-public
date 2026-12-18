# Index confidence

`hivemind reindex --verify-clean` independently builds a temporary index from the current Markdown and compares document IDs, byte hashes, metadata, chunks, keyword-index coverage and vector dimensions with the existing index. It reports mismatches and exits nonzero without syncing, ingesting inbox files, recovering journals or repairing the original store. Retry if it reports concurrent changes. A pending write journal or index rebuild must be resolved by a normal writable sync first.

Verification uses the configured local embedder; it does not call the optional contextualization LLM. Remote embedders (OpenAI, Voyage and Ollama) are refused by this command to avoid network calls. A local fastembed model must already be available. Contextualized chunks are checked against their deterministic prefix, while the generated suffix cannot be independently reproduced without the LLM. Vector contents are not compared, only their dimensions.

The index records embedder and chunk settings per document. A sync retries records with missing or different settings, including records written during an interrupted model change. Older indexes acquire this information through sync; run `hivemind reindex` before clean verification if the settings table is absent.
