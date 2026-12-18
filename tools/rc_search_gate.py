"""Non-regression gate for the frozen v0.4 synthetic search benchmark."""
import argparse
import hashlib
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORPUS_SHA = 'c9d0ad255445d43dd67c0231f5a6b668e9b658fb81169905dd78cec31e890970'
PROTOCOL_SHA = 'e5051bb6aefff9d42748d7761c5c25eafe7d48edf57cd7eae063049e06a87370'
BASELINES = {
    'hash': ('hash-v1-512', '85e9ce9a39ba48171d0a68816147e939030b86b2ea517ce09a1fc6cd9f01a523'),
    'fastembed': ('fastembed:BAAI/bge-small-en-v1.5', '6909ae2ca9b287a00511e31567e4b30da064218019f1e1e12184e9abfbad2b31'),
}


def digest_text(path):
    return hashlib.sha256(path.read_text(encoding='utf-8-sig').encode('utf-8')).hexdigest()


def canonical_digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def validate(report, backend, corpus):
    def require(condition, message):
        if not condition:
            raise ValueError(message)
    require(report.get('schema') == 1 and type(report.get('schema')) is int, 'invalid schema')
    require(report.get('backend') == backend and report.get('actual_backend') == BASELINES[backend][0], 'wrong backend')
    require(report.get('corpus_sha256') == CORPUS_SHA and report.get('protocol_sha256') == PROTOCOL_SHA, 'wrong identity')
    queries = report.get('queries')
    require(isinstance(queries, list) and len(queries) == 20, 'expected 20 queries')
    fixtures = corpus['queries']
    require(len(fixtures) == 20 and sum(bool(q[2]) for q in fixtures) == 10, 'invalid corpus labels')
    ids = {row[0] for row in corpus['documents']}
    outcomes = []
    for item, (project, query, expected) in zip(queries, fixtures, strict=True):
        require(isinstance(item, dict) and (item.get('project'), item.get('query'), item.get('expected')) ==
                (project, query, expected), 'query or labels differ from corpus')
        returned = item.get('returned')
        require(isinstance(returned, list) and len(returned) <= 3 and len(set(returned)) == len(returned)
                and all(isinstance(x, str) and x in ids for x in returned), 'invalid returned IDs')
        actual = (bool(returned), bool(returned and returned[0] in expected),
                  bool(expected) and set(expected).issubset(returned))
        require(all(type(item.get(k)) is bool for k in ('answered', 'top1', 'top3')) and
                tuple(item[k] for k in ('answered', 'top1', 'top3')) == actual, 'invalid query outcomes')
        outcomes.append((expected, *actual))
    pos = [x for x in outcomes if x[0]]
    neg = [x for x in outcomes if not x[0]]
    aggregates = {'top1': sum(x[2] for x in pos) / 10, 'top3': sum(x[3] for x in pos) / 10,
                  'wrong_top1': sum(x[1] and not x[2] for x in pos),
                  'false_answers': sum(x[1] for x in neg), 'abstentions': sum(not x[1] for x in neg)}
    for key, value in aggregates.items():
        require(type(report.get(key)) in (int, float) and report[key] == value, 'invalid aggregate ' + key)
    for key in ('p95_ms', 'peak_rss', 'context_bytes_max'):
        value = report.get(key)
        require(type(value) in (int, float) and math.isfinite(value) and value > 0, 'invalid metric ' + key)
    require(report.get('peak_rss_unit') in ('bytes', 'KiB'), 'invalid RSS unit')


def gate(candidate_paths, root=ROOT):
    corpus_path = root / 'evals/search-v04.json'
    protocol_path = root / 'tools/search_benchmark.py'
    if digest_text(corpus_path) != CORPUS_SHA or digest_text(protocol_path) != PROTOCOL_SHA:
        raise ValueError('frozen corpus or protocol changed')
    corpus = json.loads(corpus_path.read_text(encoding='utf-8-sig'))
    if set(candidate_paths) != set(BASELINES):
        raise ValueError('both local backend reports required')
    for backend in BASELINES:
        baseline_path = root / 'evals' / f'search-v04-baseline-{backend}.json'
        baseline = json.loads(baseline_path.read_text(encoding='utf-8-sig'))
        if canonical_digest(baseline) != BASELINES[backend][1]:
            raise ValueError('frozen M3 baseline changed: ' + backend)
        candidate = json.loads(Path(candidate_paths[backend]).read_text(encoding='utf-8-sig'))
        validate(baseline, backend, corpus)
        validate(candidate, backend, corpus)
        if candidate['top3'] < baseline['top3'] or candidate['false_answers'] > baseline['false_answers']:
            raise ValueError('quality regression: ' + backend)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hash-report', required=True)
    parser.add_argument('--fastembed-report', required=True)
    args = parser.parse_args()
    try:
        gate({'hash': args.hash_report, 'fastembed': args.fastembed_report})
    except (ValueError, KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
        parser.exit(1, f'RC search gate failed: {exc}\n')
    print('RC search gate passed for hash and FastEmbed')


if __name__ == '__main__':
    main()
