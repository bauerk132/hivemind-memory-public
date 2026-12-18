import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

CORPUS = Path(__file__).resolve().parents[1] / 'evals' / 'search-v04.json'

def run(args):
    sys.path.insert(0, str(Path(args.source).resolve()))
    os.environ.update(HIVEMIND_NO_KEYCHAIN='1', HIVEMIND_STRICT_EMBEDDER='1')
    import hivemind
    if Path(hivemind.__file__).resolve().parent != Path(args.source).resolve() / 'hivemind':
        raise SystemExit('loaded source does not match --source')
    from hivemind.config import load_config
    import hivemind.core as core
    from hivemind.core import Hivemind
    from hivemind.embed import get_embedder
    data = json.loads(CORPUS.read_text(encoding='utf-8-sig'))
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        cfg = load_config(root)
        cfg.embedder = args.backend
        if args.backend in ('ollama', 'voyage', 'openai') and not args.allow_external:
            raise SystemExit('external backend requires --allow-external')
        embed = get_embedder(cfg, local_files_only=True)
        hm = Hivemind(cfg, embedder=embed)
        counter = iter(range(1000))
        core.new_id = lambda prefix: f'{prefix}_{next(counter):026d}'
        core.now_iso = lambda: '2026-01-01T00:00:00+00:00'
        ids = {}
        for key, project, typ, title, body in data['documents']:
            result = hm.write_memory(type=typ, title=title, body=body, project=project, agent='codex', dedupe=False)
            ids[key] = result['id']
        hm.update_memory(ids['i'], expected_version=1, agent='codex', status='archived')
        latencies, details, context_bytes = [], [], []
        for project, query, labels in data['queries']:
            t = time.perf_counter()
            hits = hm.search(query, project=project, k=3)
            latencies.append((time.perf_counter()-t)*1000)
            found = [h['id'] for h in hits]
            relevant = [ids[x] for x in labels]
            ctx = hm.context(query, project=project, agent='codex')
            context_bytes.append(len(ctx['markdown'].encode()))
            details.append({'project':project,'query':query,'expected':labels,'top1':bool(found and found[0] in relevant),
                'top3':bool(relevant) and set(relevant).issubset(found), 'returned':[next((k for k,v in ids.items() if v == hit), None) for hit in found], 'answered':bool(found)})
        positives = [x for x in details if x['expected']]
        negatives = [x for x in details if not x['expected']]
        # Process peak RSS is recorded where resource is available; never substitute Python heap.
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_unit = 'bytes' if sys.platform == 'darwin' else 'KiB'
        except ImportError:
            import ctypes
            from ctypes import wintypes
            class Counters(ctypes.Structure):
                _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                            ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                            ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                            ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            ok = ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(),
                                                          ctypes.byref(counters), counters.cb)
            if not ok:
                raise OSError('Could not measure process peak working set')
            rss, rss_unit = counters.PeakWorkingSetSize, 'bytes'
        result = {'schema':1,'corpus_sha256':hashlib.sha256(CORPUS.read_text(encoding='utf-8-sig').encode('utf-8')).hexdigest(),
          'protocol_sha256':hashlib.sha256(Path(__file__).read_text(encoding='utf-8-sig').encode('utf-8')).hexdigest(),
          'backend':args.backend,'actual_backend':embed.name,'top1':sum(x['top1'] for x in positives)/len(positives),
          'top3':sum(x['top3'] for x in positives)/len(positives),
          'wrong_top1':sum(not x['top1'] and x['answered'] for x in positives), 'false_answers':sum(x['answered'] for x in negatives), 'abstentions':sum(not x['answered'] for x in negatives),
          'p95_ms':sorted(latencies)[math.ceil(len(latencies)*.95)-1], 'peak_rss':rss,'peak_rss_unit':rss_unit,
          'context_bytes_max':max(context_bytes),'queries':details}
        Path(args.output).write_text(json.dumps(result,indent=2),encoding='utf-8')
        hm.index.db.close()

def compare(args):
    a,b = [json.loads(Path(p).read_text(encoding='utf-8')) for p in (args.baseline,args.candidate)]
    required = {'schema','corpus_sha256','protocol_sha256','backend','actual_backend','top1','top3','false_answers','abstentions','p95_ms','peak_rss','peak_rss_unit','context_bytes_max','queries'}
    for obj in (a,b):
        if not required <= obj.keys() or obj['schema'] != 1 or len(obj['queries']) != 20:
            raise SystemExit('invalid benchmark data')
        positives = [x for x in obj['queries'] if x['expected']]
        negatives = [x for x in obj['queries'] if not x['expected']]
        for x in obj['queries']:
            returned, expected = x['returned'], x['expected']
            if x['answered'] != bool(returned) or x['top1'] != bool(returned and returned[0] in expected) or x['top3'] != (bool(expected) and set(expected).issubset(returned)):
                raise SystemExit('invalid per-query outcomes')
        if (obj['top1'] != sum(x['top1'] for x in positives) / len(positives) or
            obj['top3'] != sum(x['top3'] for x in positives) / len(positives) or
            obj['false_answers'] != sum(x['answered'] for x in negatives) or
            obj['abstentions'] != sum(not x['answered'] for x in negatives)):
            raise SystemExit('inconsistent aggregate outcomes')
        if not all(isinstance(obj[k], (int,float)) and 0 <= obj[k] <= 1 for k in ('top1','top3')):
            raise SystemExit('invalid recall')
        if any(not isinstance(obj[k], int) or obj[k] < 0 for k in ('false_answers','abstentions')):
            raise SystemExit('invalid outcomes')
    if [(x['project'],x['query'],x['expected']) for x in a['queries']] != [(x['project'],x['query'],x['expected']) for x in b['queries']]:
        raise SystemExit('incompatible queries')
    for key in ('schema','corpus_sha256','protocol_sha256','backend','actual_backend'):
        if a[key] != b[key]: raise SystemExit('incompatible '+key)
    if a['top3'] > b['top3'] or a['false_answers'] < b['false_answers']:
        raise SystemExit('benchmark regression')
    print('quality gates passed')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest='cmd', required=True)
    runner = subcommands.add_parser('run')
    runner.add_argument('--source', required=True)
    runner.add_argument('--backend', choices=['hash', 'fastembed', 'ollama', 'voyage', 'openai'], required=True)
    runner.add_argument('--output', required=True)
    runner.add_argument('--allow-external', action='store_true')
    comparison = subcommands.add_parser('compare')
    comparison.add_argument('baseline')
    comparison.add_argument('candidate')
    arguments = parser.parse_args()
    if arguments.cmd == 'run':
        run(arguments)
    else:
        compare(arguments)
