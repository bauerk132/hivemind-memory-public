import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).with_name('search_benchmark.py')

def test_compare_rejects_incompatible_or_regressed(tmp_path):
    obj = {'schema': 1, 'corpus_sha256': 'corpus', 'protocol_sha256': 'protocol', 'backend': 'hash',
           'actual_backend': 'hash-v1-512', 'top1': 1.0, 'top3': 1.0, 'false_answers': 0, 'abstentions': 10,
           'p95_ms': 1, 'peak_rss': 1, 'peak_rss_unit': 'bytes', 'context_bytes_max': 1,
           'queries': [{'project': 'alpha', 'query': str(i), 'expected': ['a'] if i < 10 else [], 'returned': ['a'] if i < 10 else [], 'answered': i < 10, 'top1': i < 10, 'top3': i < 10} for i in range(20)]}
    a, b = tmp_path / 'a.json', tmp_path / 'b.json'
    a.write_text(json.dumps(obj))
    def compare():
        return subprocess.run([sys.executable, str(SCRIPT), 'compare', str(a), str(b)], capture_output=True)
    b.write_text(json.dumps(obj))
    assert compare().returncode == 0
    for field, value in [('corpus_sha256', 'other'), ('actual_backend', 'different'), ('top3', .8),
                         ('false_answers', 2)]:
        changed = dict(obj, **{field: value})
        b.write_text(json.dumps(changed))
        assert compare().returncode != 0
