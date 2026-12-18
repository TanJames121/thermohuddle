"""Summarize aggregate metrics from tools/pi_inference.py JSONL."""
import json
from pathlib import Path
import sys
import numpy as np


def summarize(path, rows):
    def col(key):
        return np.array([x[key] for x in rows])
    scored = [x for x in rows if x['count'] is not None and x['truth'] is not None]
    err = np.array([abs(x['count']-x['truth']) for x in scored])
    first, end = rows[0], rows[-1]
    values = dict(run=path.stem, samples=len(rows), elapsed=end['elapsed'],
                  dropped=int(end['i']+1-len(rows)), unavailable=sum(x['count'] is None for x in rows),
                  scored=len(err), mae=float(err.mean()) if len(err) else None,
                  exact=int((err==0).sum()), process_cpu_pct=100*end['process_cpu_s']/end['elapsed'],
                  system_cpu_avg=float(col('system_cpu')[1:].mean()) if len(rows)>1 else None,
                  rss_first=first['rss_mib'], rss_last=end['rss_mib'], peak_mib=max(max(col('peak_mib')),max(col('rss_mib'))),
                  rss_delta=end['rss_mib']-first['rss_mib'], swap_max=max(col('swap_mib')),
                  temp_max=max(col('temp')), flags=hex(int(np.bitwise_or.reduce(col('flags')))))
    for key in ('vision','audio'):
        values[key+'_load_ms'] = first.get(key+'_load_ms')
        values[key+'_first_ms'] = first[key+'_ms']
    for key in ('vision_ms','audio_ms','mfcc_ms'):
        if len(rows)>1:
            values[key+'_warm_median'],values[key+'_warm_p95'] = np.percentile(col(key)[1:],[50,95])
    return {k:round(float(v),3) if isinstance(v,(float,np.floating)) else v for k,v in values.items()}


if __name__=='__main__':
    for arg in sys.argv[1:]:
        path = Path(arg)
        print(json.dumps(summarize(path,[json.loads(line) for line in path.read_text().splitlines()])))
