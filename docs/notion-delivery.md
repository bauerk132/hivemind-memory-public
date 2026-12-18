# Notion delivery and recovery

Nightly Notion delivery records each destination and row in
`log/notion-export.json`. It saves an intent before each remote write and
serializes local exporters using a SQLite lock under `index`. A successful
generation is read back before it is marked complete. Repeating identical
content does not append a new generation.

Existing page blocks and properties are never modified or deleted. Each new
generation contains the generated property values as well as its body. After
the generation is verified, a new notice identifying the superseded generation
is appended and verified. Older generations and human edits stay visible.
Page-level properties reflect their original creation values or human edits;
read the latest completed generation for the current generated values.

If an intent remains pending, delivery stops for that row and does not retry
the remote write. A timeout, a lost response, an incomplete response or an
interruption can mean that Notion applied the write. Preserve the state file and
inspect the destination and the recorded page, generation and batch before
deciding how to reconcile. For a pending create or first batch, after positively
establishing that no remote effect occurred, an operator can use the helper
below. For an ambiguous create known to have succeeded, use decision
`attach_created_page` and provide the exact empty page ID; the helper checks
its destination, icon and trash status using the Notion API. Substitute the
exact destination, row key, pending digest and, if applicable, page ID from
reviewed evidence. Do not paste credentials into the command.

```python
from hivemind.config import load_config
from hivemind.notion_push import Exporter, NotionClient
from hivemind.secrets import get_secret

cfg = load_config()
exporter = Exporter(cfg, NotionClient(get_secret("notion-token", cfg.home)))
exporter.resolve_pending("ROW_KEY", "PENDING_DIGEST", "confirmed_absent",
                         destination="DATA_SOURCE_ID", confirmed=True)
# For a verified successful create, use "attach_created_page" and also
# provide page_id="VERIFIED_PAGE_ID".
```

For partial multi-batch generations or later stages, preserve the state and
all remote blocks; the helper refuses to clear these cases. They require
case-specific reconciliation before delivery resumes. Do not clear pending
state merely to make a retry succeed. A 400, 403 or 404 does not cause
automatic creation of another page; 404 may mean the connection lost access.
Legacy mapped page IDs are used only after a read confirms their destination;
an inaccessible, trashed or unverifiable legacy page stops delivery. An
unmapped existing bee-marked page is not enough to establish row identity and
requires manual reconciliation. A mapped page moved to a different destination
also stops delivery for its original destination.

The SQLite lock coordinates exporters using the same local home. It does not
coordinate separate machines or Notion editors. Appending without changing old
blocks or properties prevents overwriting concurrent edits to existing content.
All testing uses mocked destinations; this document does not authorize live test deliveries.
