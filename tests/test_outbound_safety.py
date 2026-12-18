import json
import pytest

from hivemind.config import Config
from hivemind.errors import HivemindError
from hivemind.llm import LLM
from hivemind.outbound import models_allowed, scrub
from hivemind import embed


SECRET = 'sk-ant-' + 'a' * 32


def test_policy_fails_closed_for_unknown_and_invalid(tmp_path):
    cfg = Config(home=tmp_path, projects={'private': {'external_models': False}, 'allowed': {'external_models': True}})
    assert not models_allowed(cfg, None)
    assert not models_allowed(cfg, 'missing')
    assert not models_allowed(cfg, 'private')
    assert models_allowed(cfg, 'allowed')
    cfg.projects = {'bad': {'external_models': 'false'}}
    assert not models_allowed(cfg, 'bad') and not models_allowed(cfg, None)
    cfg.projects = {}
    assert models_allowed(cfg, None)


def test_llm_policy_and_redaction_before_truncation(tmp_path):
    cfg = Config(home=tmp_path, llm_enabled=True, projects={'private': {'external_models': False}, 'allowed': {'external_models': True}})
    payloads = []
    model = LLM(cfg, transport=lambda payload: payloads.append(payload) or {'content': [{'type': 'text', 'text': 'ok'}]})
    with pytest.raises(HivemindError):
        model.complete('scribe', 'system', SECRET, project='private')
    with pytest.raises(HivemindError):
        model.complete('scribe', 'system', SECRET)
    assert not payloads
    model.contextualize('title', 'x' * 11990 + SECRET, 'text', project='allowed')
    assert SECRET not in json.dumps(payloads)
    assert 'sk-ant-' not in json.dumps(payloads)


def test_remote_embeddings_scrub_inputs(monkeypatch):
    payloads = []
    monkeypatch.setenv('OPENAI_API_KEY', 'dummy')
    monkeypatch.setattr(embed, '_post_json', lambda url, payload, headers: payloads.append(payload) or {'data': [{'index': 0, 'embedding': [1.0, 2.0]}]})
    embed.OpenAIEmbedder().embed(['prefix ' + SECRET])
    assert SECRET not in json.dumps(payloads)
    assert '[REDACTED:' in json.dumps(payloads)


def test_restricted_remote_embedder_falls_back_without_network(make_hm, monkeypatch):
    from hivemind.core import Hivemind
    cfg = make_hm().cfg
    cfg.embedder = 'openai'
    cfg.projects['demo']['external_models'] = False
    monkeypatch.setattr(embed, '_post_json', lambda *a, **k: pytest.fail('network call'))
    hm = Hivemind(cfg)
    assert hm.embedder.name.startswith('hash')
    result = hm.write_memory(type='fact', title='local', body='safe local content', project='demo', agent='codex')
    assert hm.get(result['id'])['body'] == 'safe local content'
    assert hm.search('safe local content', project='demo')
    hm.index.db.close()


def test_injected_remote_embedder_cannot_bypass_policy(make_hm, monkeypatch):
    from hivemind.core import Hivemind
    cfg = make_hm().cfg
    cfg.projects['demo']['external_models'] = False
    monkeypatch.setenv('OPENAI_API_KEY', 'dummy')
    monkeypatch.setattr(embed, '_post_json', lambda *a, **k: pytest.fail('unexpected provider call'))
    hm = Hivemind(cfg, embedder=embed.OpenAIEmbedder(), auto_sync=False)
    item = hm.write_memory(type='fact', title='local evidence', body='use local search', project='demo', agent='codex')
    assert hm.search('local evidence', project='demo')
    assert hm.get(item['id'])['body'] == 'use local search'
    assert hm.embedder.name.startswith('hash')
    hm.index.db.close()


def test_mixed_search_does_not_send_query_or_results(make_hm):
    hm = make_hm()
    hm.cfg.projects['secret'] = {'external_models': False}
    hm.cfg.projects['demo']['external_models'] = True
    hm.cfg.features.update(query_expansion=True, rerank=True)
    class Forbidden:
        enabled = True
        def expand(self, *a, **k):
            pytest.fail('query leaked to model')
        def rerank(self, *a, **k):
            pytest.fail('results leaked to model')
    hm.llm = Forbidden()
    for i in range(3):
        hm.write_memory(type='fact', title=f'Example {i}', body='mixed search evidence', project='demo', agent='codex')
    assert hm.search('mixed search evidence', project='demo')
    hm.index.db.close()


def test_clean_verify_refuses_injected_remote_provider(make_hm, monkeypatch):
    hm = make_hm()
    monkeypatch.setenv('OPENAI_API_KEY', 'dummy')
    monkeypatch.setattr(embed, '_post_json', lambda *a, **k: pytest.fail('verification used network'))
    hm.embedder = embed.OpenAIEmbedder()
    result = hm.verify_clean()
    assert not result['ok'] and 'remote' in result['errors'][0]
    hm.index.db.close()


def test_rerank_multichunk_results_never_send_fragments(make_hm):
    hm = make_hm()
    hm.cfg.chunk_chars = 64
    hm.cfg.chunk_overlap = 0
    hm.cfg.features['rerank'] = True
    received = []
    class Reranker:
        enabled = True
        def rerank(self, query, results, **kwargs):
            received.extend(results)
            return []
    hm.llm = Reranker()
    for i in range(3):
        hm.write_memory(type='fact', title=f'Needle {i}', body='needle ' * 50, project='demo', agent='codex')
    assert hm.search('needle', project='demo')
    assert len(received) == 3 and all(row['snippet'] == '' for row in received)
    hm.index.db.close()


def test_remote_paths_removed_from_nested_and_markdown():
    from hivemind.server import _remote_value
    value = {'path': 'C:\\Users\\person\\x', 'nested': {'home': '/home/alice', 'body': 'see /home/alice/private/file.md'}, 'text': 'C:\\Users\\alice\\file.txt'}
    output = json.dumps(_remote_value(value))
    assert 'alice' not in output and 'person' not in output and '"path"' not in output and '"home"' not in output


@pytest.mark.parametrize('path', ['file:///C:/Users/Alice/private.txt', '~/private/file', '/etc/private/file',
                                  'C:\\Users\\My Name\\private.txt', '\\\\server\\share\\private.txt',
                                  './private/file', '../private/file', '.env', 'src/private.py',
                                  'docs/coordination/private.md', r'..\private\file'])
def test_remote_path_variants_are_omitted(path):
    from hivemind.server import _remote_value
    output = _remote_value('source ' + path)
    assert 'private' not in output and path not in output


def test_remote_sanitization_preserves_digest_schema_and_urls():
    from hivemind.server import _remote_value
    data = {'Assistant / Account': 'Sample project', 'notes': 'pass / fail', 'url': 'https://example.com/path'}
    assert _remote_value(data) == data


def test_remote_url_with_local_looking_path_is_preserved():
    from hivemind.server import _remote_value
    url = 'https://example.com/src/private.py'
    assert _remote_value(url) == url


def test_document_embedding_scrubs_before_chunking(make_hm, monkeypatch):
    import numpy as np
    hm = make_hm()
    hm.cfg.chunk_chars = 64
    hm.cfg.chunk_overlap = 0
    received = []
    monkeypatch.setenv('OPENAI_API_KEY', 'dummy')
    model = embed.OpenAIEmbedder()
    monkeypatch.setattr(model, 'embed', lambda texts, **kwargs: received.extend(texts) or np.ones((len(texts), 2), dtype=np.float32))
    hm.embedder = model
    hm._chunks({'title': 'title', 'kind': 'memory', 'type': 'fact', 'project': 'demo'}, 'a ' * 20 + SECRET + ' b' * 100)
    assert received and 'sk-ant-' not in json.dumps(received)
    hm.index.db.close()


def test_cached_token_retires_without_mismatch_and_errors_fail_closed(monkeypatch):
    from hivemind import server
    now = [0.0]
    token = ['old']
    monkeypatch.setattr(server, '_monotonic', lambda: now[0])
    def provider():
        if token[0] == 'error':
            raise RuntimeError('secret store unavailable')
        return token[0]
    live = server._LiveToken(provider)
    token[0] = 'new'
    now[0] = 4.9
    assert live.accepts(lambda value: value == 'old')
    now[0] = 5.0
    assert not live.accepts(lambda value: value == 'old')
    assert live.accepts(lambda value: value == 'new')
    token[0] = 'error'
    now[0] = 10.0
    assert not live.accepts(lambda value: value == 'new')
    now[0] = 11.0
    assert not live.accepts(lambda value: value == 'new')
