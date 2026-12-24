import concurrent.futures, io, json, os, pathlib, sys, tarfile, urllib.request
root=pathlib.Path.cwd()
def extract(url, dest):
    data=urllib.request.urlopen(url).read()
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:*') as t:
        t.extractall(dest, filter='data')
extract('https://nim-lang.org/download/nim-2.2.10-linux_x64.tar.xz','/tmp')
os.environ['PATH']='/tmp/nim-2.2.10/bin:'+os.environ['PATH']
deps=pathlib.Path('/tmp/deps'); deps.mkdir(exist_ok=True)
def dep(line):
    name, version, url, rev=line.split()
    extract(url.replace('https://github.com/','https://codeload.github.com/')+'/tar.gz/'+rev, deps)
    (deps/(url.rsplit('/',1)[1]+'-'+rev)).rename(deps/name)
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    list(pool.map(dep, root.joinpath('nimby.lock').read_text().splitlines()))
os.environ['POLYWORLD_DEPS']=str(deps)
sys.path.insert(0,str(root/'tests'))
import run_ci_shard as ci
assert ci.check_coverage(ci.load_manifest())
doc=json.loads(ci.DURATIONS.read_text()); seconds=doc['seconds']
commands=[c for c in ci.load_manifest() if c.command not in seconds]
print('Measuring',len(commands),'commands',flush=True)
os.environ['CI_NIMCACHE_ROOT']='/tmp/ci-cache'
def run(c):
    status, elapsed, output=ci.run_one(c,c.command,True)
    print(status,round(elapsed,1),c.command,flush=True)
    if status!='ok': print(output[-12000:],flush=True)
    return c,status,elapsed
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    results=list(pool.map(run,commands))
for c,status,elapsed in results:
    if status=='ok': seconds[c.command]=round(elapsed,1)
doc['_source'] += ' Missing entries refreshed on 2026-12-29 with Nim 2.2.10 and nimby.lock on the CAOS Linux builder, cold per-command caches, up to 4 concurrent commands (not comparable to the older warm GitHub measurements).'
ci.DURATIONS.write_text(json.dumps(doc,indent=2)+'\n')
raise SystemExit(any(status!='ok' for _,status,_ in results))
