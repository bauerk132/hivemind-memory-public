import json
import shutil

import pytest

from rc_search_gate import ROOT, gate


def fixture(tmp_path):
    shutil.copytree(ROOT / 'evals', tmp_path / 'evals')
    (tmp_path / 'tools').mkdir()
    shutil.copy(ROOT / 'tools/search_benchmark.py', tmp_path / 'tools')
    paths = {}
    for backend in ('hash', 'fastembed'):
        candidate = tmp_path / (backend + '.json')
        shutil.copy(tmp_path / 'evals' / f'search-v04-baseline-{backend}.json', candidate)
        paths[backend] = candidate
    return paths


def test_gate_accepts_frozen_reports_and_requires_both(tmp_path):
    paths = fixture(tmp_path)
    assert gate(paths, tmp_path)
    with pytest.raises(ValueError):
        gate({'hash': paths['hash']}, tmp_path)
    paths['fastembed'].unlink()
    with pytest.raises(OSError):
        gate(paths, tmp_path)


@pytest.mark.parametrize('mutation', ['backend', 'corpus', 'label', 'returned', 'aggregate', 'nan', 'missing', 'baseline'])
def test_gate_rejects_corrupt_or_mixed_evidence(tmp_path, mutation):
    paths = fixture(tmp_path)
    candidate = paths['hash']
    report = json.loads(candidate.read_text())
    if mutation == 'backend': report['actual_backend'] = 'fastembed:BAAI/bge-small-en-v1.5'
    if mutation == 'corpus': report['corpus_sha256'] = 'bad'
    if mutation == 'label': report['queries'][0]['expected'] = []
    if mutation == 'returned': report['queries'][0]['returned'] = ['nonexistent']
    if mutation == 'aggregate': report['false_answers'] = 0
    if mutation == 'nan': report['p95_ms'] = float('nan')
    if mutation == 'missing': del report['queries'][0]['answered']
    if mutation == 'baseline':
        baseline = tmp_path / 'evals/search-v04-baseline-hash.json'
        original = json.loads(baseline.read_text())
        original['p95_ms'] = 99
        baseline.write_text(json.dumps(original))
    candidate.write_text(json.dumps(report))
    with pytest.raises((ValueError, KeyError)):
        gate(paths, tmp_path)


def test_consistent_degraded_outcomes_rejected(tmp_path):
    paths = fixture(tmp_path)
    report = json.loads(paths['hash'].read_text())
    positive = next(q for q in report['queries'] if q['expected'] and q['top3'])
    positive.update(returned=[], answered=False, top1=False, top3=False)
    positives = [q for q in report['queries'] if q['expected']]
    report['top1'] = sum(q['top1'] for q in positives) / 10
    report['top3'] = sum(q['top3'] for q in positives) / 10
    report['wrong_top1'] = sum(q['answered'] and not q['top1'] for q in positives)
    paths['hash'].write_text(json.dumps(report))
    with pytest.raises(ValueError, match='quality regression'):
        gate(paths, tmp_path)


def test_increased_false_answers_rejected(tmp_path):
    paths = fixture(tmp_path)
    report = json.loads(paths['hash'].read_text())
    query = next(q for q in report['queries'] if not q['expected'] and not q['answered'])
    query.update(returned=['a'], answered=True, top1=False, top3=False)
    report['false_answers'] += 1
    report['abstentions'] -= 1
    paths['hash'].write_text(json.dumps(report))
    with pytest.raises(ValueError, match='quality regression'):
        gate(paths, tmp_path)
