from conftest import NOTION_TEST_ID
import json
import copy
import threading
import pytest

from hivemind.errors import HivemindError
from hivemind.notion_push import Exporter
from test_nightly import FakeNotion, client


def row():
    return {"Entry": "report", "date:Date:start": "2026-01-01", "What was done": "first"}


def test_identical_retry_is_noop_and_human_blocks_and_properties_survive(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    first = copy.deepcopy(fake.children[pid])
    ex.upsert("day|report", row(), "first")
    assert fake.children[pid] == first
    fake.children[pid].append({"id": "human", "type": "paragraph", "paragraph": {"rich_text": [{"text": {"content": "human"}}]}, "has_children": True})
    fake.pages[pid]["properties"]["What was done"]["rich_text"][0]["text"]["content"] = "human edit"
    changed = {**row(), "What was done": "second"}
    ex.upsert("day|report", changed, "second")
    assert any(b["id"] == "human" and b["has_children"] for b in fake.children[pid])
    assert fake.pages[pid]["properties"]["What was done"]["rich_text"][0]["text"]["content"] == "human edit"
    assert fake.children[pid][0] == first[0]
    assert "supersedes Hivemind generation" in str(fake.children[pid])
    assert "What was done: second" in str(fake.children[pid])


def test_ambiguous_create_records_intent_and_never_retries(hm):
    fake = FakeNotion()
    def lost(method, url, headers, body):
        result = fake(method, url, headers, body)
        if method == "POST" and url.endswith("/pages"):
            raise TimeoutError("response lost")
        return result
    from hivemind.notion_push import NotionClient
    ex = Exporter(hm.cfg, NotionClient("t", transport=lost, sleep=lambda _: None))
    with pytest.raises(TimeoutError):
        ex.upsert("day|report", row(), "body")
    assert len(fake.pages) == 1
    with pytest.raises(HivemindError, match="manual reconciliation"):
        Exporter(hm.cfg, client(fake)).upsert("day|report", row(), "body")
    assert len(fake.pages) == 1
    state = json.loads((hm.cfg.home / "log" / "notion-export.json").read_text())
    assert next(iter(state["deliveries"].values()))["pending"]["operation"] == "create_page"


@pytest.mark.parametrize('pending', [{}, None, False])
def test_malformed_pending_never_retries_notion_write(hm, pending):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    state = {'pages': {}, 'deliveries': {ex.delivery_key('day|report'): {'pending': pending}}}
    ex.state_path.parent.mkdir(parents=True, exist_ok=True)
    ex.state_path.write_text(json.dumps(state), encoding='utf-8')
    with pytest.raises(HivemindError, match='manual reconciliation'):
        ex.upsert('day|report', row(), 'body')
    assert not fake.pages


def test_ambiguous_second_batch_never_duplicates(hm):
    fake = FakeNotion()
    calls = 0
    def lost(method, url, headers, body):
        nonlocal calls
        result = fake(method, url, headers, body)
        if method == "PATCH" and url.endswith("/children"):
            calls += 1
            if calls == 2:
                raise TimeoutError("response lost")
        return result
    from hivemind.notion_push import NotionClient
    ex = Exporter(hm.cfg, NotionClient("t", transport=lost, sleep=lambda _: None))
    body = "\n".join("line " + str(i) for i in range(150))
    with pytest.raises(TimeoutError):
        ex.upsert("day|report", row(), body)
    pid = next(iter(fake.pages))
    count = len(fake.children[pid])
    assert count > 151
    with pytest.raises(HivemindError, match="manual reconciliation"):
        Exporter(hm.cfg, client(fake)).upsert("day|report", row(), body)
    assert len(fake.children[pid]) == count


def test_edited_previous_marker_is_not_modified(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    fake.children[pid][0]["paragraph"]["rich_text"][0]["text"]["content"] = "my edit"
    ex.upsert("day|report", row(), "second")
    assert fake.children[pid][0]["paragraph"]["rich_text"][0]["text"]["content"] == "my edit"


def test_human_edits_during_append_are_never_overwritten(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    marker = fake.children[pid][0]
    def human_race(method, url, headers, body):
        if method == "PATCH" and url.endswith("/children"):
            marker["paragraph"]["rich_text"][0]["text"]["content"] = "human marker"
            marker["has_children"] = True
            fake.pages[pid]["properties"]["What was done"]["rich_text"][0]["text"]["content"] = "human property"
        assert not (method == "PATCH" and (url.endswith('/pages/' + pid) or url.endswith('/blocks/' + marker['id'])))
        return fake(method, url, headers, body)
    from hivemind.notion_push import NotionClient
    Exporter(hm.cfg, NotionClient("t", transport=human_race, sleep=lambda _: None)).upsert(
        "day|report", {**row(), "What was done": "second"}, "second")
    assert marker["paragraph"]["rich_text"][0]["text"]["content"] == "human marker"
    assert marker["has_children"] is True
    assert fake.pages[pid]["properties"]["What was done"]["rich_text"][0]["text"]["content"] == "human property"


def test_lost_retirement_notice_response_blocks_duplicate(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    calls = 0
    def lose_notice(method, url, headers, body):
        nonlocal calls
        result = fake(method, url, headers, body)
        if method == 'PATCH' and url.endswith('/children'):
            calls += 1
            if calls == 2:
                raise TimeoutError('retirement response lost')
        return result
    from hivemind.notion_push import NotionClient
    with pytest.raises(TimeoutError):
        Exporter(hm.cfg, NotionClient('t', transport=lose_notice, sleep=lambda _: None)).upsert("day|report", row(), "second")
    count = len(fake.children[pid])
    with pytest.raises(HivemindError, match='manual reconciliation'):
        Exporter(hm.cfg, client(fake)).upsert("day|report", row(), "second")
    assert len(fake.children[pid]) == count


def test_retirement_notice_changed_before_readback_stays_pending(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    appends = 0
    def modify_notice(method, url, headers, body):
        nonlocal appends
        result = fake(method, url, headers, body)
        if method == 'PATCH' and url.endswith('/children'):
            appends += 1
            if appends == 2:
                fake.children[pid][-1]['has_children'] = True
        return result
    from hivemind.notion_push import NotionClient
    with pytest.raises(HivemindError, match='notice readback mismatch'):
        Exporter(hm.cfg, NotionClient('t', transport=modify_notice, sleep=lambda _: None)).upsert("day|report", row(), "second")
    count = len(fake.children[pid])
    with pytest.raises(HivemindError, match='manual reconciliation'):
        Exporter(hm.cfg, client(fake)).upsert("day|report", row(), "second")
    assert len(fake.children[pid]) == count


def test_definite_create_rejection_can_retry(hm):
    fake = FakeNotion()
    rejected = True
    def transport(method, url, headers, body):
        nonlocal rejected
        if rejected and method == "POST" and url.endswith("/pages"):
            rejected = False
            return 400, {}, b'{"message":"invalid"}'
        return fake(method, url, headers, body)
    from hivemind.notion_push import NotionClient
    ex = Exporter(hm.cfg, NotionClient("t", transport=transport, sleep=lambda _: None))
    with pytest.raises(HivemindError):
        ex.upsert("day|report", row(), "body")
    assert ex.upsert("day|report", row(), "body")[0] == "created"


def test_duplicate_returned_block_ids_are_uncertain(hm):
    fake = FakeNotion()
    def duplicate(method, url, headers, body):
        status, response_headers, raw = fake(method, url, headers, body)
        if method == "PATCH" and url.endswith("/children"):
            response = json.loads(raw)
            response["results"][1]["id"] = response["results"][0]["id"]
            return status, response_headers, json.dumps(response).encode()
        return status, response_headers, raw
    from hivemind.notion_push import NotionClient
    ex = Exporter(hm.cfg, NotionClient("t", transport=duplicate, sleep=lambda _: None))
    with pytest.raises(HivemindError, match="does not match"):
        ex.upsert("day|report", row(), "body")
    with pytest.raises(HivemindError, match="manual reconciliation"):
        Exporter(hm.cfg, client(fake)).upsert("day|report", row(), "body")


def test_200_trashed_page_never_creates_duplicate(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "body")
    fake.pages[pid]["in_trash"] = True
    with pytest.raises(HivemindError, match="trash"):
        ex.upsert("day|report", row(), "body")
    assert len(fake.pages) == 1


def test_human_property_edit_during_append_survives_later_generations(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    def human_race(method, url, headers, body):
        result = fake(method, url, headers, body)
        if method == "PATCH" and url.endswith("/children"):
            fake.pages[pid]["properties"]["What was done"]["rich_text"][0]["text"]["content"] = "human race"
        return result
    from hivemind.notion_push import NotionClient
    raced = Exporter(hm.cfg, NotionClient("t", transport=human_race, sleep=lambda _: None))
    raced.upsert("day|report", {**row(), "What was done": "second"}, "second")
    Exporter(hm.cfg, client(fake)).upsert("day|report", {**row(), "What was done": "third"}, "third")
    assert fake.pages[pid]["properties"]["What was done"]["rich_text"][0]["text"]["content"] == "human race"


def test_concurrent_exporters_share_one_page_and_generation(hm):
    fake = FakeNotion()
    exporters = [Exporter(hm.cfg, client(fake)) for _ in range(2)]
    barrier = threading.Barrier(2)
    results, errors = [], []
    def run(ex):
        try:
            barrier.wait()
            results.append(ex.upsert("day|report", row(), "body"))
        except BaseException as exc:
            errors.append(exc)
    threads = [threading.Thread(target=run, args=(ex,)) for ex in exporters]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not errors and len(results) == 2
    assert len(fake.pages) == 1
    assert len(next(iter(fake.children.values()))) > 2


def test_legacy_page_adopted_only_after_parent_verification(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    state_path = hm.cfg.home / "log" / "notion-export.json"
    state = json.loads(state_path.read_text())
    state.pop("deliveries")
    state_path.write_text(json.dumps(state))
    ex = Exporter(hm.cfg, client(fake))
    assert ex.upsert("day|report", row(), "second")[1] == pid
    assert len(fake.pages) == 1


def test_mapped_page_moved_to_different_destination_fails_closed(hm):
    fake = FakeNotion()
    ex = Exporter(hm.cfg, client(fake))
    _, pid = ex.upsert("day|report", row(), "first")
    fake.pages[pid]["parent"]["data_source_id"] = "different"
    with pytest.raises(HivemindError, match="no longer belongs"):
        ex.upsert("day|report", row(), "second")
    assert len(fake.pages) == 1


def test_resolve_ambiguous_create_requires_exact_intent_and_verified_page(hm):
    fake = FakeNotion()
    def lost(method, url, headers, body):
        result = fake(method, url, headers, body)
        if method == "POST" and url.endswith("/pages"):
            raise TimeoutError("response lost after remote create")
        return result
    from hivemind.notion_push import NotionClient
    ex = Exporter(hm.cfg, NotionClient("t", transport=lost, sleep=lambda _: None))
    with pytest.raises(TimeoutError):
        ex.upsert("day|report", row(), "body")
    ex = Exporter(hm.cfg, client(fake))
    state_path = hm.cfg.home / "log" / "notion-export.json"
    original = state_path.read_bytes()
    digest = next(iter(json.loads(original)["deliveries"].values()))["pending"]["digest"]
    pid = next(iter(fake.pages))
    with pytest.raises(HivemindError, match="digest"):
        ex.resolve_pending("day|report", "stale", "attach_created_page", destination=ex.ds, page_id=pid, confirmed=True)
    with pytest.raises(HivemindError):
        ex.resolve_pending("day|report", digest, "attach_created_page", destination=ex.ds, page_id="stale", confirmed=True)
    assert state_path.read_bytes() == original
    ex.resolve_pending("day|report", digest, "attach_created_page", destination=ex.ds, page_id=pid, confirmed=True)
    assert ex.upsert("day|report", row(), "body")[1] == pid
    assert len(fake.pages) == 1


def test_resolve_confirmed_absent_allows_retry_but_partial_refuses(hm):
    fake = FakeNotion()
    from hivemind.notion_push import NotionClient
    def disconnected(method, url, headers, body):
        if method == "POST" and url.endswith("/pages"):
            raise TimeoutError("not sent")
        return fake(method, url, headers, body)
    ex = Exporter(hm.cfg, NotionClient("t", transport=disconnected, sleep=lambda _: None))
    with pytest.raises(TimeoutError):
        ex.upsert("day|report", row(), "body")
    state = json.loads((hm.cfg.home / "log" / "notion-export.json").read_text())
    digest = next(iter(state["deliveries"].values()))["pending"]["digest"]
    ex.resolve_pending("day|report", digest, "confirmed_absent", destination=ex.ds, confirmed=True)
    assert Exporter(hm.cfg, client(fake)).upsert("day|report", row(), "body")[0] == "created"


def test_equivalent_destination_format_cannot_bypass_pending(hm):
    fake = FakeNotion()
    from hivemind.notion_push import NotionClient
    def lost(method, url, headers, body):
        result = fake(method, url, headers, body)
        if method == "POST" and url.endswith("/pages"):
            raise TimeoutError("lost response")
        return result
    with pytest.raises(TimeoutError):
        Exporter(hm.cfg, NotionClient("t", transport=lost, sleep=lambda _: None)).upsert("day|report", row(), "body")
    hm.cfg.notion["handoff_log"] = "collection://" + NOTION_TEST_ID.replace("-", "")
    with pytest.raises(HivemindError, match="manual reconciliation"):
        Exporter(hm.cfg, client(fake)).upsert("day|report", row(), "body")
    assert len(fake.pages) == 1
