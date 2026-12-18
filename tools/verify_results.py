"""Verify recorded attempts and recompute load metrics without calling Ollama."""
import json
import sys
from pathlib import Path
from collections import Counter

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from experiment import stats, version

def read(path):
    return [json.loads(line) for line in (root / "results" / path).read_text().splitlines()]

for config, timestamp in [('baseline','1797586593595070000'), ('candidate','1797591893935688000')]:
    raw = read(f"eval-{config}-{timestamp}.jsonl")
    marked = read(f"review/{config}.jsonl")
    assert len(raw) == len(marked) == 72
    assert len({(r['case']['case_id'],r['attempt']) for r in raw}) == 72
    for a,b in zip(raw,marked):
        assert a['config']==config and a['version']==version
        assert b['review']['reason']
        assert dict(b,review=a['review'])==a
    print(config, '72 attempts verified')
for level, timestamp in [(1,'1797597129769812000'), (4,'1797599617183475000'), (8,'1797600910582559000')]:
    warmup,*rows,report = read(f'load-baseline-{timestamp}.jsonl')
    assert len(rows)==30 and 'warmup' in warmup and report['level']==level
    assert all(report[k]==v for k,v in stats(rows).items())
    counts=Counter(str(r.get('error') or r['end'].get('error') or r['end']['status']) for r in rows)
    print(level, counts, 'TTFT samples', sum(r.get('ttft') is not None for r in rows))
    for row in rows:
        if 'trace' in row:
            assert row['trace']['version']==version and row['trace']['config']=='baseline'
print('All recorded metrics verified except RPS, which requires the original wall clock.')
