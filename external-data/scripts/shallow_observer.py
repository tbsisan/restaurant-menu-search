"""Read-only sampling of supervised inventory jobs and local resource pressure."""
from collections import Counter
from pathlib import Path
import json
import shutil
import threading
from urllib.parse import urlsplit

import requests

import menu_challenge_watch as access
from menu_capture_storage import atomic_json

# Separate from the worker classifier. Never send document text or a URL to the log.
_DOMAINS = {"doordash": ("doordash.com",), "ubereats": ("ubereats.com", "def.uber.com"),
            "grubhub": ("grubhub.com",), "toast": ("toast.app", "toasttab.com"),
            "clover": ("clover.com", "cloveronline.com"), "beyondmenu": ("beyondmenu.com",)}
PROBE = r"""(() => {
 const body = (document.body?.innerText || '').slice(0,3500);
 const doc = document.title+' '+body;
 return {host: location.hostname, content: body.length>50,
  prompt: location.hostname==='def.uber.com' ||
   /verify.{0,25}human|press and hold|automated security check|checking your browser|complete the security check|just a moment\.\.\./i.test(doc),
  refused: /^(access denied|request blocked|too many requests|403 forbidden)/i.test(body.trim()),
  menu: /\$\d|pickup|pick up|popular items|add to (cart|bag)/i.test(body)};
})()"""


def allowed(host, provider):
    return bool(host) and any(host == d or host.endswith('.'+d) for d in _DOMAINS[provider])


def local_session():
    session = requests.Session()
    session.trust_env = False
    return session


def pool(session, server):
    result = session.get(server+'/health', timeout=2, allow_redirects=False).json()
    if result.get('backend') != 'official-camoufox':
        raise ValueError("Unrecognized browser service")
    return {k: result[k] for k in ('sessions', 'tabs')}


def sample(session, job):
    """Only read a worker's existing public provider tab on the verified local service."""
    server = access.HEADED if job['access']['headed'] else access.NORMAL
    user = dict(userId=job['profile_id'])
    tabs = session.get(server+'/tabs', params=user, timeout=2, allow_redirects=False).json()['tabs']
    for tab in tabs:
        if not allowed(urlsplit(tab.get('url') or '').hostname, job['provider']):
            continue
        endpoint = server+'/tabs/'+tab['tabId']+'/evaluate'
        response = session.post(endpoint, json=dict(user, expression=PROBE, timeout=2000),
                                timeout=3, allow_redirects=False)
        response.raise_for_status()
        result = response.json()['result']
        if allowed(result.get('host'), job['provider']):
            return {k: result.get(k) is True for k in ('content', 'prompt', 'refused', 'menu')}
    return {}


def inspect(root, job, stop):
    path = root/'observations'/(job['job_id']+'.jsonl')
    path.parent.mkdir(exist_ok=True)
    with local_session() as session, path.open('a') as out:
        try:
            pool(session, access.HEADED if job['access']['headed'] else access.NORMAL)
            while not stop.is_set() and not Path(job['done_file']).exists():
                if job['job_id'] not in json.loads((root/'shallow/state.json').read_text())['jobs']:
                    break
                try:
                    row = sample(session, job)
                except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                    row = dict(error=type(exc).__name__)
                print(json.dumps(dict(at=access.timestamp(), **row)), file=out, flush=True)
                stop.wait(3)
        except Exception as exc:
            print(json.dumps(dict(at=access.timestamp(), observer_failure=type(exc).__name__)), file=out)


def evidence(root, jid):
    counts = Counter()
    path = root/'observations'/(jid+'.jsonl')
    if path.is_file():
        for line in path.read_text().splitlines():
            try:
                data = json.loads(line)
                counts.update(k for k, v in data.items() if v and k != 'at')
            except ValueError:
                counts['error'] += 1
    return dict(counts)


def memory_mb():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1])//1024
    raise RuntimeError('No available memory reading')


def cpu_ticks():
    fields = list(map(int, Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    return sum(fields), fields[3]+fields[4]


def observe_resources(root, stop):
    """Read CPU and memory twice a second. Save 10s summaries and aggregate pool counts."""
    previous = cpu_ticks()
    with local_session() as session, (root/'health.jsonl').open('a') as log:
        while not stop.is_set():
            peak, minimum, count, total = 0, memory_mb(), 0, 0
            for _ in range(20):
                if stop.wait(.5):
                    break
                current = cpu_ticks()
                busy = 100*(1-(current[1]-previous[1])/max(1,current[0]-previous[0]))
                previous = current
                total += busy
                peak = max(peak, busy)
                count += 1
                minimum = min(minimum, memory_mb())
            state = root/'shallow/state.json'
            jobs = len(json.loads(state.read_text())['jobs']) if state.exists() else 0
            row = dict(at=access.timestamp(), jobs=jobs, min_available_mb=minimum,
                       disk_free_mb=shutil.disk_usage(root).free // 2**20,
                       cpu_mean_pct=round(total/max(1,count),1), cpu_peak_pct=round(peak,1))
            for mode, server in [('normal', access.NORMAL), ('headed', access.HEADED)]:
                try:
                    row[mode] = pool(session, server)
                except (requests.RequestException, KeyError, ValueError):
                    row[mode] = None
            print(json.dumps(row), file=log, flush=True)
            atomic_json(root/'health.json', row)
