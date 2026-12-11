#!/usr/bin/env python3
"""
compare-datasets.py <A> <B> [options]

Compare two neuPrint instances and report whether they are data- and
function-identical.  Written for a parallel release, where the same dataset is
served by an old and a new stack at once and the question is whether anything
a user can reach has changed.

Each of A and B is `server[:dataset]`.  Omitting B's dataset reuses A's, which
is the parallel-release case:

    ./compare-datasets.py neuprint-pre:yakuba neuprint-test:yakuba
    ./compare-datasets.py neuprint-pre:yakuba neuprint-test          # same

The original two-datasets-on-one-server form still works:

    ./compare-datasets.py neuprint-pre wasp3:v0.8 wasp3:v0.0

Either side may instead be a SNAPSHOT DIRECTORY -- the conf/ data/ logs/
plugins/ tree flyem-snapshot writes, before anyone copies it to a server:

    ./compare-datasets.py /groups/.../wasp3-v0.0/neo4j neuprint-pre:wasp3:v1.0

neo4j is started on that directory in a container, queried, and stopped
again.  The point is to run the comparison BEFORE the copy: a count
discrepancy found now costs a re-export, found afterwards it costs the
transfer as well.  The data, connectivity, index and config layers ask
Cypher questions and work unchanged; the endpoint, timing and path-encoding
layers need neuPrintHTTP and are skipped, since nothing is serving the
directory.  Needs apptainer, so run it where the snapshot lives.

What it compares, in three layers:

  DATA      :Meta provenance, node counts per label, how many Neurons carry
            each searched annotation property, type-level differences, and
            per-ROI synapse totals from the roiInfo stored on :Meta.
            This is the original comparison.

            roiInfo earns its place here because it is the one body of data
            a store can disagree on while every other data check passes:
            counts, types and sampled connectivity can all match exactly
            while every ROI figure a user sees is different.  It is also
            stored rather than computed -- written as a JSON string at CSV
            import -- so a difference in it is always the pipeline that
            built the CSVs, never the server that serves them.

            The totals are read from the one :Meta node.  --roiinfo-rollup
            sums them out of every Segment instead, which also catches a
            difference confined to individual Segments, but it is a
            whole-graph query: see "On the roiInfo rollup" below before
            pointing it at a server other people are using.

  FUNCTION  Every read-only neuPrintHTTP endpoint the client actually calls,
            invoked on both instances with identical inputs and the responses
            compared.  This is the stronger test of the two: it exercises the
            whole stack rather than Cypher in isolation, and it does not
            depend on scraping queries out of JSX that may be assembled at
            runtime.  Inputs that need a value (a cell type, a bodyId, an ROI)
            are chosen from data present on BOTH instances, so a run is
            reproducible and a difference is never just a different input.

  TIMING    The same endpoints, timed.  Calls are interleaved A,B,A,B so that
            network or load drift hits both equally, the first repetition of
            each is discarded as warm-up, and the median is reported rather
            than the mean.  Ratios outside the tolerance band are flagged but
            do NOT fail the run -- see "On timing" below.

Exit codes: 0 everything compared is identical, 1 differences found,
2 the run could not complete (bad invocation, no token, unreachable server).
Timing differences alone never produce exit 1.

On timing
---------
A timing comparison between two machines is a measurement, not a verdict.
Page cache state, concurrent load, JIT warmth and host hardware all move these
numbers around by more than the thing you are usually looking for.  Treat a
flagged ratio as "go look at this", never as a regression on its own.

Note also that /api/cached/* sits behind a ~24h in-memory cache inside
neuPrintHTTP, so timing those endpoints measures the cache, not the database,
unless the process was recently restarted.  They are marked `cached` in the
report for that reason.

On the roiInfo rollup
---------------------
--roiinfo-rollup asks each side to parse the roiInfo JSON of every Segment
and sum it per ROI.  On a dataset of 21 million Segments that one query
filled a 31G heap.  A Neo4j container whose memory limit is exactly heap
plus page cache has nowhere to put that, and the kernel kills it: the
dataset is gone for every client until the container restarts, and comes
back with a cold page cache.  From here it looks like a query that failed
with a dropped connection.

So the rollup is off unless asked for.  Use it on a snapshot directory,
which this tool starts and stops itself, or on a server nobody else
depends on -- and remember that two front ends can share one Neo4j.

On index usage
--------------
Deliberately NOT asserted.  Whether a query uses an index seek or a label scan
is a planner cost decision, not a correctness property -- an earlier checker in
this project asserted a ROI query produces a NodeIndexSeek and was simply
wrong.  What IS compared is the index *inventory* (`SHOW INDEXES`): names,
properties, state and population.  A difference there is real; a different plan
for the same data is not necessarily anything.

Auth
----
NEUPRINT_JWT or NEUPRINT_TOKEN, sent in a request header only -- never printed,
never written to the report, never placed on a command line.  If a server needs
its own token, set NEUPRINT_JWT_<SERVER> with the hostname uppercased and
non-alphanumerics turned into underscores, e.g. NEUPRINT_JWT_NEUPRINT_PRE.

Everything here is read-only.
"""
import argparse
import atexit
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common.style import (Reporter, Style, add_baseline_argument,  # noqa: E402
                          add_color_argument, load_baseline, want_color)

HERE = Path(__file__).resolve().parent
RESULTS = HERE.parent / 'results'        # one results/ dir shared by every tool
TIMEOUT = 300

SEARCH_PROPS = [
    'type', 'instance', 'hemibrainType', 'flywireType', 'systematicType',
    'itoleeHl', 'trumanHl', 'synonyms', 'class', 'entryNerve', 'exitNerve',
]

# Rows whose order is not meaningful still have to compare equal, but an
# ordering change is worth saying out loud rather than hiding, so both the
# ordered and the unordered digest are kept.
FLOAT_PLACES = 6


# --------------------------------------------------------------------------
# plumbing
# --------------------------------------------------------------------------

# Terminal styling, the findings roll-up and plain-text report writing all
# live in common/style.py so that every tool in this repo reports the same
# way -- see that module for what each color means and why color codes
# must go at the end of a formatted line.

def normalize_server(arg):
    if arg.startswith(('http://', 'https://')):
        return arg.rstrip('/')
    if '.' in arg:
        return f'https://{arg}'
    return f'https://{arg}.janelia.org'


def server_label(server):
    host = urllib.parse.urlparse(server).hostname or server
    return host.split('.')[0]


def token_for(server):
    """Per-server token if set, else the shared one."""
    host = urllib.parse.urlparse(server).hostname or server
    key = 'NEUPRINT_JWT_' + re.sub(r'[^A-Za-z0-9]+', '_', host.split('.')[0]).upper()
    return (os.environ.get(key)
            or os.environ.get('NEUPRINT_JWT')
            or os.environ.get('NEUPRINT_TOKEN'))


class Instance:
    """One (server, dataset) pair, with its own credentials."""

    is_snapshot = False

    def __init__(self, server, dataset):
        self.server = normalize_server(server)
        self.dataset = dataset
        self.token = token_for(self.server)
        self.label = f'{server_label(self.server)}:{dataset}'

    def request(self, method, path, body=None, params=None):
        """Return (payload, seconds, error).  payload is parsed JSON when the
        response is JSON, raw bytes otherwise."""
        url = self.server + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method)
        if self.token:
            req.add_header('Authorization', f'Bearer {self.token}')
        if body is not None:
            req.add_header('Content-Type', 'application/json')
            req.data = json.dumps(body).encode()
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(
                    req, timeout=TIMEOUT,
                    context=ssl.create_default_context()) as r:
                raw = r.read()
                elapsed = time.perf_counter() - t0
                ctype = r.headers.get('Content-Type', '')
                cenc = r.headers.get('Content-Encoding', '')
            # /api/cached/dailytype sets Content-Encoding: gzip and serves a
            # gzipped body. urllib does not decompress, so without this the
            # payload arrives as bytes starting 0x1f 0x8b and json.loads --
            # or any attempt to read it -- fails with a decode error that
            # looks like a server fault rather than our own.
            if 'gzip' in cenc.lower():
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass            # not actually gzipped; use it as-is
            if 'json' in ctype:
                return json.loads(raw), elapsed, None
            return raw, elapsed, None
        except urllib.error.HTTPError as e:
            # neuPrintHTTP answers 400 for every Cypher error, including a lost
            # Bolt connection, so the body says more than the status does.
            detail = e.read().decode('utf-8', 'replace')[:160].replace('\n', ' ')
            return None, time.perf_counter() - t0, f'HTTP {e.code}: {detail}'
        except Exception as e:                      # noqa: BLE001
            return None, time.perf_counter() - t0, str(e)

    def cypher(self, q):
        payload, _, err = self.request(
            'POST', '/api/custom/custom',
            body={'dataset': self.dataset, 'cypher': q})
        if err:
            return None, err
        return (payload or {}).get('data') or [], None

    def scalar(self, q, default=None):
        rows, err = self.cypher(q)
        if err or not rows:
            return default
        return rows[0][0]



# --------------------------------------------------------------------------
# the snapshot backend
# --------------------------------------------------------------------------
#
# A snapshot is a built-but-not-yet-deployed database: the conf/ data/ logs/
# plugins/ directory flyem-snapshot writes, before anyone copies it to a
# server.  Nothing serves it, so none of the HTTP layers apply -- but the
# data, connectivity, index and config layers only ever ask Cypher
# questions, and those can be answered by starting neo4j on the directory.
#
# That makes the expensive half of this comparison runnable BEFORE the copy
# rather than after it, which is the point: a count discrepancy found now
# costs a re-export, found later it costs the transfer too.

SNAPSHOT_IMAGE = 'docker://neo4j:2026.08.1'
SNAPSHOT_START_TIMEOUT = 900

# Runs inside the container.  Quoted heredoc on the Python side too: nothing
# here is substituted by the host.
BOOT_SH = r'''#!/bin/bash
# Started by compare-datasets.py.  Runs neo4j in the FOREGROUND so the host
# has one process handle governing the server's lifetime -- `neo4j start`
# daemonizes and leaves nothing to wait on or terminate.
set -uo pipefail

cp /conf/neo4j.conf "${NEO4J_HOME}/conf/neo4j.conf"
ls /plugins/* > /dev/null 2>&1 && cp /plugins/* "${NEO4J_HOME}/plugins/"
CONF="${NEO4J_HOME}/conf/neo4j.conf"

# The snapshot's conf is sized for the machine that built it -- the stock
# template asks for a 31G heap and a 150G page cache.  A smaller host will
# refuse to start, so both are overridable.
if [[ -n "${HEAP_SIZE:-}" ]]; then
    sed -i -e "s|^server\.memory\.heap\.initial_size=.*|server.memory.heap.initial_size=${HEAP_SIZE}|" \
           -e "s|^server\.memory\.heap\.max_size=.*|server.memory.heap.max_size=${HEAP_SIZE}|" "${CONF}"
fi
if [[ -n "${PAGECACHE:-}" ]]; then
    sed -i -e "s|^server\.memory\.pagecache\.size=.*|server.memory.pagecache.size=${PAGECACHE}|" "${CONF}"
fi

# Listen on ports the host picked and confirmed free, loopback only.
# apptainer shares the host's network namespace, so the stock 7474/7687 would
# collide with anything already listening -- a production neo4j on the same
# node, or a second run of this tool.
sed -i -e '/^server\.http\.listen_address=/d' \
       -e '/^server\.bolt\.listen_address=/d' \
       -e '/^server\.https\.listen_address=/d' "${CONF}"
{
    echo "server.http.listen_address=127.0.0.1:${HTTP_PORT}"
    echo "server.bolt.listen_address=127.0.0.1:${BOLT_PORT}"
} >> "${CONF}"

# Logs go to a scratch directory on the host, never into the snapshot.
#
# The snapshot's own logs/ was written by whatever account built it, and is
# routinely not writable by whoever runs this -- neo4j then fails to start
# with twenty lines about log4j appenders and nothing about permissions.
# Beyond that, a check that runs BEFORE the copy has no business modifying
# the thing it is checking.
#
# Set as an absolute path rather than relying on the image symlinking
# ${NEO4J_HOME}/logs to /logs, which is true of the official image and is
# not a promise.
sed -i -e '/^server\.directories\.logs=/d' "${CONF}"
echo "server.directories.logs=/logs" >> "${CONF}"

# Breadcrumbs for the host.  This script's stdout is captured per run, so
# it is the one account of the start that cannot be stale or absent.
echo "boot: http=${HTTP_PORT} bolt=${BOLT_PORT} heap=${HEAP_SIZE:-<snapshot default>} pagecache=${PAGECACHE:-<snapshot default>}"
echo "boot: listen addresses and log dir in effect:"
grep -E '^server\.(http|bolt)\.listen_address=|^server\.directories\.logs=' "${CONF}" | sed 's/^/boot:   /'
# Prove the bind mounts actually landed.  If they were dropped, /data is the
# image's own empty directory owned by the neo4j user, and every later
# symptom -- permission denied on a log, a store with no databases in it --
# describes that one fact badly.
echo "boot: /data contains: $(ls /data 2>/dev/null | tr '\n' ' ' | head -c 120)"
if [[ -w /data ]]; then
    echo "boot: /data is writable"
else
    echo "boot: WARNING /data is NOT writable -- the bind was dropped, or it is not yours"
fi
if [[ -w /logs ]]; then
    echo "boot: /logs is writable"
else
    echo "boot: WARNING /logs is NOT writable -- the bind was dropped"
fi

exec neo4j console
'''


# apptainer was renamed from singularity, and a cluster may carry either --
# often only behind `module load`.  Both take the same exec/--writable-tmpfs
# arguments, so either will do.
CONTAINER_RUNTIMES = ('apptainer', 'singularity')


def find_container_runtime(explicit=None):
    """Path to apptainer, or to singularity under its older name.

    An explicit choice wins, then $APPTAINER_EXEC, then whatever is on PATH.
    Returns None if nothing was found, which the caller turns into advice
    rather than a traceback.
    """
    candidates = ([explicit] if explicit
                  else [os.environ.get('APPTAINER_EXEC')] + list(CONTAINER_RUNTIMES))
    for cand in candidates:
        if not cand:
            continue
        found = shutil.which(cand)
        if found:
            return found
        # An absolute path to a runtime that is installed but not on PATH,
        # which is the usual shape of this problem on a login node.
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def free_port():
    """A port nothing is listening on, as of now.

    Racy in principle -- something could take it between this call and neo4j
    binding it -- but the alternative is the fixed 7474/7687, which on a
    neuprint host is very likely already taken by the thing being compared
    against.
    """
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class SnapshotInstance:
    """One side of the comparison, backed by a snapshot directory rather than
    a running server.

    Presents the same surface the layers use -- cypher(), scalar(), label,
    dataset -- so nothing above has to know which kind of side it has.
    request() is the exception: it is how the endpoint layers reach
    neuPrintHTTP, and there is no neuPrintHTTP here.  It returns an error
    saying so rather than raising, in case a caller reaches it anyway.
    """

    is_snapshot = True

    def __init__(self, path, image=None, heap=None, pagecache=None,
                 db='data', runtime=None):
        self.path = Path(path).expanduser().resolve()
        self.image = image or os.environ.get('NEO4J_IMAGE') or SNAPSHOT_IMAGE
        self.heap = heap
        self.pagecache = pagecache
        self.db = db
        self.runtime_hint = runtime
        self.runtime = None             # resolved by check_layout()
        self.server = f'snapshot {self.path}'
        self.label = f'snapshot:{self.path.parent.name}'
        self.dataset = self.path.parent.name
        self.token = None               # nothing to authenticate to
        self.proc = None
        self.work = None
        self.http_port = None
        self.bolt_port = None
        self.launched_at = 0.0
        self._endpoint = None           # whichever query API answered first

    # -- lifecycle --------------------------------------------------------

    def check_layout(self):
        """Fail before starting a container rather than inside one."""
        if not self.path.is_dir():
            return f'no such directory: {self.path}'
        missing = [d for d in ('conf', 'data', 'logs', 'plugins')
                   if not (self.path / d).is_dir()]
        if missing:
            return (f'{self.path} is not a neo4j export directory -- missing '
                    f'{", ".join(missing)}/')
        if not (self.path / 'conf' / 'neo4j.conf').is_file():
            return f'{self.path}/conf/neo4j.conf does not exist'
        # Two apoc jars break startup with a classloading error that never
        # mentions plugins, so name the real problem here.
        jars = sorted((self.path / 'plugins').glob('apoc-*.jar'))
        if len(jars) > 1:
            return (f'{len(jars)} apoc jars in {self.path}/plugins -- only one '
                    f'may be present: {", ".join(j.name for j in jars)}')
        self.runtime = find_container_runtime(self.runtime_hint)
        if self.runtime is None:
            looked = ', '.join(CONTAINER_RUNTIMES)
            return (f'no container runtime found (looked for: {looked}). '
                    'A snapshot side needs one to start neo4j on the '
                    'directory. On a cluster it is usually installed but not '
                    'on PATH -- try `module avail apptainer` and load it, or '
                    'point at it with --container-exec /path/to/apptainer '
                    '(or $APPTAINER_EXEC).')
        return None

    def start(self, rep):
        """Start neo4j on the snapshot.  Returns True once it answers."""
        problem = self.check_layout()
        if problem:
            rep.fatal(f'{self.label}: {problem}')
            return False

        self.http_port, self.bolt_port = free_port(), free_port()
        self.work = Path(tempfile.mkdtemp(prefix='compare-snapshot-'))
        boot = self.work / 'boot.sh'
        boot.write_text(BOOT_SH)
        boot.chmod(0o755)
        self.console_log = self.work / 'console.log'

        env = os.environ.copy()
        # /logs is scratch on purpose -- see boot.sh.  The snapshot's own
        # logs/ is neither needed nor touched.
        scratch_logs = self.work / 'logs'
        scratch_logs.mkdir(exist_ok=True)
        self.binds = [
            f'{self.path}/conf:/conf',
            f'{self.path}/data:/data',
            f'{scratch_logs}:/logs',
            f'{self.path}/plugins:/plugins',
            f'{self.work}:/boot',
        ]
        binds = ','.join(self.binds)
        inner = {
            'HTTP_PORT': str(self.http_port),
            'BOLT_PORT': str(self.bolt_port),
            'HEAP_SIZE': self.heap or '',
            'PAGECACHE': self.pagecache or '',
            # neo4j sizes its GC and Netty pools from availableProcessors();
            # on a 128-core login node that is hundreds of threads it has no
            # use for, and the node is shared.
            'JAVA_OPTS': (os.environ.get('JAVA_OPTS', '')
                          + ' -XX:ActiveProcessorCount=4').strip(),
        }
        # Both prefixes, because the two runtimes read different ones and
        # setting the wrong one fails silently: the variable is simply absent
        # inside the container and boot.sh falls back to the snapshot's own
        # sizing, which is how you get a 31G heap request on an 8G ask.
        for prefix in ('APPTAINERENV_', 'SINGULARITYENV_'):
            for k, v in inner.items():
                env[prefix + k] = v
        env['APPTAINER_BIND'] = binds
        env['SINGULARITY_BIND'] = binds

        rep(f'  starting neo4j on {self.path}')
        rep(rep.s.dim(f'    image {self.image}, database {self.db}, '
                      f'http port {self.http_port}'))
        rep(rep.s.dim(f'    runtime {self.runtime}'))
        self.launched_at = time.time()
        with open(self.console_log, 'wb') as out:
            # Binds go on the command line as well as in the environment.
            # A site that sets `user bind control = no` in apptainer.conf
            # ignores the environment variable SILENTLY: /data and /logs are
            # then the image's own directories, owned by the neo4j user, and
            # the server fails on permissions with nothing saying a mount was
            # dropped.  An explicit --bind is refused out loud instead.
            bind_args = []
            for spec in self.binds:
                bind_args += ['--bind', spec]
            self.proc = subprocess.Popen(
                [self.runtime, 'exec', '--writable-tmpfs', *bind_args,
                 self.image, 'bash', '/boot/boot.sh'],
                stdout=out, stderr=subprocess.STDOUT, env=env,
                stdin=subprocess.DEVNULL)

        deadline = time.time() + SNAPSHOT_START_TIMEOUT
        while time.time() < deadline:
            if self.proc.poll() is not None:
                rep.fatal(f'{self.label}: neo4j exited during startup '
                          f'(status {self.proc.returncode})')
                self._report_log(rep)
                return False
            rows, err = self.cypher('RETURN 1')
            if not err and rows:
                break
            time.sleep(2)
        else:
            rep.fatal(f'{self.label}: neo4j did not answer within '
                      f'{SNAPSHOT_START_TIMEOUT}s')
            self._report_log(rep)
            self.stop()
            return False

        # Name this side the way neuPrintHTTP would serve it, so the report
        # reads against the other side rather than against a directory path.
        # This is also the first place a missing Meta.tag shows up: the
        # snapshot checker never reads it, and an empty one is what makes a
        # parallel release collide.
        ds = self.scalar('MATCH (m:Meta) RETURN m.dataset')
        tag = self.scalar('MATCH (m:Meta) RETURN m.tag')
        if ds:
            self.dataset = f'{ds}:{tag}' if tag else ds
            self.label = f'snapshot:{self.dataset}'
        rep(f'  {rep.s.green("ready")} -- serves as '
            f'{self.dataset}'
            + ('' if tag else rep.s.yellow('   <-- no Meta.tag')))
        return True

    def _report_log(self, rep):
        """Show what THIS run produced.

        The container's own stdout is captured per run and cannot be stale.
        logs/neo4j.log can be: it lives in the snapshot directory and
        survives every run anyone has made against it, including
        check-neuprint-snapshot's.  Reading that one first hid a startup
        failure behind an hour-old success -- the file said "Started." and
        the process had exited 1 -- so it is dated before it is believed.
        """
        def read(path):
            try:
                return path.read_text(errors='replace').strip()
            except OSError:
                return ''

        console = read(self.console_log)
        lines = console.splitlines()
        # boot.sh's own lines come first and are the ones that say what this
        # run was configured to do, so they are never elided -- a tail-only
        # view dropped them behind twenty lines of log4j and left the report
        # saying nothing about the ports or the log directory.
        boot = [ln for ln in lines if ln.startswith('boot:')]
        rest = [ln for ln in lines if not ln.startswith('boot:')]
        if boot:
            rep(rep.s.dim('    --- boot (this run) ---'))
            for ln in boot:
                rep(rep.s.dim(f'    {ln}'))
        if rest:
            rep(rep.s.dim('    --- container output (this run) ---'))
            # Head and tail: a startup failure states its cause in the first
            # lines and its conclusion in the last, and fills the middle with
            # repetition of the same complaint.
            head, tail = rest[:8], rest[-8:]
            for ln in head:
                rep(rep.s.dim(f'    {ln}'))
            if len(rest) > len(head) + len(tail):
                rep(rep.s.dim(f'    ... {len(rest) - len(head) - len(tail)} '
                              'more lines ...'))
            for ln in tail[max(0, len(head) + len(tail) - len(rest)):]:
                rep(rep.s.dim(f'    {ln}'))

        # Our own scratch copy, created fresh per run, so it cannot be a
        # leftover the way the snapshot's logs/neo4j.log can.
        server_log = read(self.work / 'logs' / 'neo4j.log') if self.work else ''
        if server_log:
            rep(rep.s.dim('    --- neo4j.log (this run) ---'))
            for ln in server_log.splitlines()[-15:]:
                rep(rep.s.dim(f'    {ln}'))
        if not (console or server_log):
            rep(rep.s.dim('    (nothing captured -- the runtime produced no '
                          'output at all)'))

        blob = console + server_log
        if 'OutOfMemoryError' in blob or 'Could not create the Java' in blob:
            rep(rep.s.yellow('    This looks like memory. The snapshot conf '
                             'asks for a 31G heap and a 150G'))
            rep(rep.s.yellow('    page cache by default, and under LSF the '
                             'job has to be allowed that much.'))
            rep(rep.s.yellow('    Try --snapshot-heap 4G --snapshot-pagecache '
                             '4G, and bsub -R "rusage[mem=...]".'))
        elif 'Permission denied' in blob or '/data is NOT writable' in blob:
            rep(rep.s.yellow('    This looks like permissions on the snapshot '
                             'itself.'))
            rep(rep.s.yellow('    neo4j takes a lock and writes transaction '
                             'logs even when only read from,'))
            rep(rep.s.yellow('    so data/ has to be writable by you. Check '
                             'who owns it; if it belongs to'))
            rep(rep.s.yellow('    the build account, work from a copy.'))

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=90)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=30)
        self.proc = None
        if self.work is not None:
            shutil.rmtree(self.work, ignore_errors=True)
            self.work = None

    # -- querying ---------------------------------------------------------

    def _post(self, path, body):
        """Returns (payload, http_status, transport_error).

        The status is kept apart from the payload because neo4j answers a
        rejected query with a status too: a 400 carrying {"errors": [...]}
        is a Cypher problem, while a 404 means this server has no such
        endpoint.  Collapsing the two would make a missing query API look
        like a syntax error and defeat the fallback below.
        """
        url = f'http://127.0.0.1:{self.http_port}{path}'
        req = urllib.request.Request(url, method='POST',
                                     data=json.dumps(body).encode())
        req.add_header('Content-Type', 'application/json')
        req.add_header('Accept', 'application/json')
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read()), r.status, None
        except urllib.error.HTTPError as e:
            detail = e.read().decode('utf-8', 'replace')
            try:
                return json.loads(detail), e.code, None
            except ValueError:
                return None, e.code, f'HTTP {e.code}: {detail[:160]}'
        except Exception as e:                       # noqa: BLE001
            return None, None, str(e)

    # A server that does not implement an endpoint, as opposed to one that
    # does and disliked the query.
    NO_SUCH_ENDPOINT = (404, 405, 501)

    def cypher(self, q):
        """Same contract as Instance.cypher: (rows, error).

        Two wire formats.  The query API that returns typed JSON directly
        (/query/v2) arrived in 5.23; the transactional endpoint predates it
        and is still there.  Whichever answers is remembered, so the probe
        costs one extra request per run rather than one per query.
        """
        if self._endpoint in (None, 'v2'):
            payload, status, err = self._post(f'/db/{self.db}/query/v2',
                                              {'statement': q})
            if status in self.NO_SUCH_ENDPOINT and self._endpoint is None:
                pass                            # older server; try the legacy API
            elif payload is not None and 'data' in payload:
                self._endpoint = 'v2'
                return (payload['data'] or {}).get('values') or [], None
            elif payload is not None and payload.get('errors'):
                self._endpoint = 'v2'
                return None, self._error_text(payload['errors'])
            else:
                return None, err or 'no data in response'

        payload, status, err = self._post(
            f'/db/{self.db}/tx/commit',
            {'statements': [{'statement': q}]})
        if payload is None:
            return None, err or 'no response'
        if payload.get('errors'):
            return None, self._error_text(payload['errors'])
        self._endpoint = 'tx'
        results = payload.get('results') or [{}]
        rows = (results[0] or {}).get('data') or []
        return [r.get('row') for r in rows], None

    @staticmethod
    def _error_text(errors):
        first = errors[0] if errors else {}
        return (first.get('message') or first.get('error')
                or first.get('code') or str(first))[:200]

    def scalar(self, q, default=None):
        rows, err = self.cypher(q)
        if err or not rows:
            return default
        return rows[0][0]

    def request(self, method, path, body=None, params=None):
        """There is no neuPrintHTTP in front of a snapshot."""
        return (None, 0.0,
                'not served: this side is a snapshot directory, not a server')


# --------------------------------------------------------------------------
# normalizing and comparing payloads
# --------------------------------------------------------------------------

def canon(obj):
    """Recursively round floats so that two servers' float formatting cannot
    masquerade as a data difference."""
    if isinstance(obj, float):
        return round(obj, FLOAT_PLACES)
    if isinstance(obj, dict):
        return {k: canon(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [canon(v) for v in obj]
    return obj


def digest(obj):
    if isinstance(obj, (bytes, bytearray)):
        return hashlib.sha256(obj).hexdigest()[:16]
    blob = json.dumps(canon(obj), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def rows_of(payload):
    """The row list, for payloads shaped like neuPrintHTTP's {columns, data}."""
    if isinstance(payload, dict) and isinstance(payload.get('data'), list):
        return payload['data']
    return None


def unordered_digest(payload):
    rows = rows_of(payload)
    if rows is None:
        return None
    keyed = sorted(json.dumps(canon(r), sort_keys=True, default=str) for r in rows)
    return hashlib.sha256('\n'.join(keyed).encode()).hexdigest()[:16]


def sorted_deep(obj):
    """Every list sorted by its canonical form, recursively.

    Lets "same content, different order" be told apart from a real difference
    even when the list is buried inside a dict.  Needed because several
    neuPrintHTTP fields are built by ranging over a Go map -- see the ROIs
    list in storage/neuprintbolt -- and Go randomizes map iteration order, so
    those arrive in a different order on every call, including two calls to
    the same server.
    """
    if isinstance(obj, dict):
        return {k: sorted_deep(v) for k, v in obj.items()}
    if isinstance(obj, list):
        items = [sorted_deep(v) for v in obj]
        return sorted(items, key=lambda v: json.dumps(canon(v), sort_keys=True,
                                                      default=str))
    return obj


def shape(obj, depth=0):
    """Structure without values -- for responses that are legitimately
    non-deterministic, where only the shape can be compared."""
    if depth > 6:
        return '...'
    if isinstance(obj, dict):
        return {k: shape(v, depth + 1) for k, v in sorted(obj.items())}
    if isinstance(obj, list):
        return [shape(obj[0], depth + 1), f'xN={len(obj)}'] if obj else []
    return type(obj).__name__


def size_of(payload):
    if payload is None:
        return 0
    if isinstance(payload, (bytes, bytearray)):
        return len(payload)
    return len(json.dumps(payload, default=str))


# --------------------------------------------------------------------------
# endpoint catalog
# --------------------------------------------------------------------------
# Built from the handlers in neuPrintHTTP api/: the request shapes come from
# the *Params structs in api/npexplorer/storageapi.go, the cached and
# path-parameter endpoints from their own handlers.  `volatile` marks a
# response that is non-deterministic by design, so only its shape is compared.

FILTER = {'statuses': [], 'pre_threshold': 0, 'post_threshold': 0}


def endpoint_catalog(inputs):
    """inputs: the deterministic values chosen from both instances."""
    ds = '{dataset}'
    cat = [
        # --- dbmeta -----------------------------------------------------
        # ROIs and SuperLevelROIs are built by ranging over a Go map, so their
        # order is randomized per call and means nothing.
        dict(name='dbmeta/datasets', client='both', method='GET',
             path='/api/dbmeta/datasets', pick_dataset=True,
             unordered_lists=True),

        # --- cached (behind a ~24h in-process cache) --------------------
        dict(name='cached/roiconnectivity', client='explorer', method='GET',
             path='/api/cached/roiconnectivity', query={'dataset': ds},
             cached=True),
        dict(name='cached/roicompleteness', client='explorer', method='GET',
             path='/api/cached/roicompleteness', query={'dataset': ds},
             cached=True),
        dict(name='cached/dailytype', client='explorer', method='GET',
             path='/api/cached/dailytype', query={'dataset': ds},
             cached=True, volatile=True),

        # --- npexplorer, dataset-only bodies ----------------------------
        dict(name='npexplorer/roiconnectivity', client='explorer', method='POST',
             path='/api/npexplorer/roiconnectivity', body={'dataset': ds}),
        dict(name='npexplorer/neuronmeta', client='explorer', method='POST',
             path='/api/npexplorer/neuronmeta', body={'dataset': ds}),
        dict(name='npexplorer/completeness', client='explorer', method='POST',
             path='/api/npexplorer/completeness',
             body={'dataset': ds, **FILTER}),
        dict(name='npexplorer/autapses', client='explorer', method='POST',
             path='/api/npexplorer/autapses', body={'dataset': ds, **FILTER}),
        dict(name='npexplorer/neuronmetavals', client='explorer', method='POST',
             path='/api/npexplorer/neuronmetavals',
             body={'dataset': ds, 'key_name': 'type'}),

        # Registered in main.go rather than the api package, so it is easy to
        # miss when enumerating routes.  Drives the Neuroglancer layer setup.
        dict(name='npexplorer/nglayers', client='explorer', method='GET',
             path=f'/api/npexplorer/nglayers/{ds}', path_param=True),
    ]

    if inputs.get('roi'):
        cat.append(dict(
            name='npexplorer/distribution', client='explorer', method='POST',
            path='/api/npexplorer/distribution',
            body={'dataset': ds, 'ROI': inputs['roi'], 'is_pre': True}))

    # One spec per sampled ROI.  The ROI goes in the endpoint name so a
    # failure says which one, and so the baseline can accept a single ROI
    # without accepting the endpoint; `endpoint / roimeshes/mesh` still
    # matches every one of them as a substring, deliberately.
    for roi in inputs.get('rois', []):
        cat.append(dict(
            name=f'roimeshes/mesh[{roi}]', client='both', method='GET',
            path=f'/api/roimeshes/mesh/{ds}/{urllib.parse.quote(roi, safe="")}',
            path_param=True))

    if inputs.get('body_id') is not None:
        bid = inputs['body_id']
        cat.append(dict(
            name='npexplorer/simpleconnections', client='explorer', method='POST',
            path='/api/npexplorer/simpleconnections',
            body={'dataset': ds, 'neuron_id': str(bid), 'find_inputs': False,
                  **FILTER}))
        cat.append(dict(
            name='npexplorer/rankedtable', client='explorer', method='POST',
            path='/api/npexplorer/rankedtable',
            body={'dataset': ds, 'neuron_id': str(bid), 'find_inputs': False,
                  **FILTER}))
        cat.append(dict(
            name='npexplorer/roisinneuron', client='explorer', method='POST',
            path='/api/npexplorer/roisinneuron',
            body={'dataset': ds, 'neuron_id': str(bid)}))
        cat.append(dict(
            name='npexplorer/commonconnectivity', client='explorer', method='POST',
            path='/api/npexplorer/commonconnectivity',
            body={'dataset': ds, 'neuron_ids': [bid], 'find_inputs': False,
                  **FILTER}))

    for body in inputs.get('body_ids', []):
        cat.append(dict(
            name=f'skeletons/skeleton[{body}]', client='both', method='GET',
            path=f'/api/skeletons/skeleton/{ds}/{body}', path_param=True))

    if inputs.get('cell_type'):
        t = urllib.parse.quote(inputs['cell_type'], safe='')
        cat.append(dict(name='npexplorer/celltype', client='explorer', method='GET',
                        path=f'/api/npexplorer/celltype/{ds}/{t}', path_param=True))
        cat.append(dict(
            name='npexplorer/findneurons', client='explorer', method='POST',
            path='/api/npexplorer/findneurons',
            body={'dataset': ds, 'neuron_name': inputs['cell_type'],
                  'input_ROIs': [], 'output_ROIs': [], **FILTER}))

    return cat


def one_per_route(specs):
    """Keep the first spec of each route, dropping the extra sampled keys.

    --samples fans roimeshes/mesh and skeletons/skeleton out over several
    ROIs and bodies, named `route[key]`. That is right for the response
    comparison, which is asking whether each key is served. It is waste
    anywhere the question is about the route itself -- latency, or whether
    the server decodes the dataset in the path -- where the extra keys buy
    nothing and meshes cost megabytes apiece.
    """
    out, seen = [], set()
    for s in specs:
        route = s['name'].split('[', 1)[0]
        if route not in seen:
            seen.add(route)
            out.append(s)
    return out


def materialize(spec, inst, encode_dataset=False):
    """Substitute this instance's dataset into a spec.

    encode_dataset percent-encodes the name as a browser would when building
    a URL path -- `yakuba-vnc:v0.0` becomes `yakuba-vnc%3Av0.0`. See
    layer_path_encoding() for why that is worth testing separately.
    """
    name = (urllib.parse.quote(inst.dataset, safe='') if encode_dataset
            else inst.dataset)

    def sub(v):
        if isinstance(v, str):
            return v.replace('{dataset}', name)
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        if isinstance(v, list):
            return [sub(x) for x in v]
        return v
    return sub(spec.get('path')), sub(spec.get('body')), sub(spec.get('query'))


def call(spec, inst, encode_dataset=False):
    path, body, query = materialize(spec, inst, encode_dataset)
    return inst.request(spec['method'], path, body=body, params=query)


def needs_encoding(name):
    """True when percent-encoding the name as a URL path segment changes it.

    Only tagged dataset names do, since the tag separator is a colon:
    'yakuba-vnc' is unchanged, 'yakuba-vnc:v0.0' becomes 'yakuba-vnc%3Av0.0'.
    """
    return urllib.parse.quote(name, safe='') != name


# --------------------------------------------------------------------------
# choosing deterministic inputs present on both sides
# --------------------------------------------------------------------------

def choose_inputs(a, b, rep, samples=1):
    """Pick a cell type, bodyId and ROI that exist on BOTH instances, so a
    difference in a response is never just a difference in the input.

    Most endpoints take one input and one is enough: they run the same query
    whatever you pass. Meshes and skeletons do not -- each ROI and each body
    is a separate key in a separate dvidkv store, so one of each proves only
    that one of each is served. That is the failure this missed on yakuba
    v0.0, where a store answered for the dataset it was wired to and silently
    for nothing else. So those two collect `samples` values rather than one.
    """
    inputs = {}

    types_a, _ = a.cypher(
        'MATCH (n:Neuron) WHERE n.type IS NOT NULL '
        'RETURN DISTINCT n.type ORDER BY n.type LIMIT 2000')
    types_b, _ = b.cypher(
        'MATCH (n:Neuron) WHERE n.type IS NOT NULL '
        'RETURN DISTINCT n.type ORDER BY n.type LIMIT 2000')
    common_types = sorted({r[0] for r in (types_a or [])}
                          & {r[0] for r in (types_b or [])})
    if common_types:
        inputs['cell_type'] = common_types[0]

    q_body = ('MATCH (n:Neuron) WHERE n.type IS NOT NULL '
              f'RETURN n.bodyId ORDER BY n.bodyId LIMIT {int(samples)}')
    rows_a, _ = a.cypher(q_body)
    rows_b, _ = b.cypher(q_body)
    bodies_a = [r[0] for r in (rows_a or [])]
    bodies_b = [r[0] for r in (rows_b or [])]
    if bodies_a and bodies_a == bodies_b:
        inputs['body_ids'] = bodies_a
    elif bodies_a and bodies_b:
        # The two disagree on the lowest few, so fall back to a wider scan
        # and take the lowest the two have in common.
        rows_a, _ = a.cypher('MATCH (n:Neuron) RETURN n.bodyId '
                             'ORDER BY n.bodyId LIMIT 5000')
        rows_b, _ = b.cypher('MATCH (n:Neuron) RETURN n.bodyId '
                             'ORDER BY n.bodyId LIMIT 5000')
        common = sorted({r[0] for r in (rows_a or [])}
                        & {r[0] for r in (rows_b or [])})
        if common:
            inputs['body_ids'] = common[:samples]
    if inputs.get('body_ids'):
        inputs['body_id'] = inputs['body_ids'][0]

    rois_a = a.scalar("MATCH (m:Meta) RETURN m.primaryRois") or []
    rois_b = b.scalar("MATCH (m:Meta) RETURN m.primaryRois") or []
    common_rois = sorted(set(rois_a) & set(rois_b))
    if common_rois:
        inputs['roi'] = common_rois[0]
        inputs['rois'] = common_rois[:samples]

    rep('  inputs chosen (present on both):')
    for k in ('cell_type', 'body_id', 'roi'):
        rep(f'    {k:<10} {inputs.get(k, "-- none in common --")}')
    for k in ('rois', 'body_ids'):
        extra = inputs.get(k, [])[1:]
        if extra:
            rep(rep.s.dim(f'    {k:<10} also sampled for meshes/skeletons: '
                          f'{", ".join(str(v) for v in extra)}'))
    return inputs


# --------------------------------------------------------------------------
# layers
# --------------------------------------------------------------------------

def row(rep, label, va, vb, note='', cat='data'):
    """One side-by-side line.  Color codes go only at the end of the line, so
    they never disturb the column alignment above."""
    same = str(va) == str(vb)
    mark = '' if same else rep.s.red('   <-- differs')
    if not same:
        rep.diff(f'{cat} / {label}: {va} vs {vb}')
    rep(f'  {label:<24} {str(va):>20} {str(vb):>20}{mark}{note}')
    return same


# One component of a lastDatabaseEdit: a timestamp, optional fractional
# seconds, optional timezone, and an optional trailing annotation such as
# "(segment property update)".
EDIT_PART_RE = re.compile(
    r'^\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})'     # to the second
    r'(?:\.\d+)?'                                        # fractional seconds
    r'(Z|[+-]\d{2}:?\d{2})?'                             # timezone offset
    r'\s*(.*?)\s*$')                                     # annotation


def normalize_edit(s):
    """A lastDatabaseEdit with ONLY the noise removed.

    Drops fractional seconds, which are an artifact of how each build wrote
    the field and differ between two runs of the same pipeline.  Keeps the
    timezone, which is meaningful, and keeps every appended update, which is
    the part that matters -- see compare_edit_history.
    """
    if s is None or str(s) == '':
        return ''
    out = []
    for part in str(s).split(' / '):
        mo = EDIT_PART_RE.match(part)
        if not mo:
            out.append(part.strip())
            continue
        stamp, tz, note = mo.group(1), mo.group(2) or '', mo.group(3)
        out.append(f'{stamp}{tz} {note}'.strip())
    return ' / '.join(out)


def edit_head(s):
    """The first timestamp, to second precision, for the side-by-side column."""
    return normalize_edit(s).split(' / ')[0][:19] if s else '--'


def compare_edit_history(rep, va, vb):
    """Compare lastDatabaseEdit on its whole normalized form; display it short.

    This field is not a single timestamp.  A store that has had updates
    applied after its build carries them appended:

        2026-11-04 22:42:42.207467481-05:00 / 2026-11-05T11:15:52-05:00 (segment property update)

    The field used to be truncated to 19 characters to drop sub-second
    precision -- which also dropped that history, so two stores with different
    update histories printed as identical.  Found on yakuba 2026-11-05, on a
    run where the suffix was the leading candidate explanation for the only
    structural difference in the report.

    Normalizing instead of truncating keeps both properties: fractional
    seconds still do not register (they are an artifact of how each build
    wrote the field), and an appended update does.

    An appended update is NOT evidence that the node set reflects it: a
    property update rewrites existing nodes and creates none, so this field
    can claim an edit the data does not contain.

    Whenever the two differ, both raw strings are printed in full.  The
    compacted column cannot show where two histories diverge, and a line that
    says "differs" above two identical-looking values is worse than no line.
    """
    sa = '' if va is None else str(va)
    sb = '' if vb is None else str(vb)
    same = normalize_edit(sa) == normalize_edit(sb)

    # Columns stay 19 wide so the table keeps its alignment; the appended
    # history goes in the trailing note, where it cannot push anything out.
    na = len(sa.split(' / ')) - 1 if sa else 0
    nb = len(sb.split(' / ')) - 1 if sb else 0
    note = ''
    if na or nb:
        note = (f'   ({na} appended update(s), both sides)' if na == nb
                else f'   ({na} vs {nb} appended updates)')

    mark = '' if same else rep.s.red('   <-- differs')
    if not same:
        rep.diff(f'meta / lastDatabaseEdit: {edit_head(sa)} vs {edit_head(sb)}')
    rep(f'  {"lastDatabaseEdit":<24} {edit_head(sa):>20} '
        f'{edit_head(sb):>20}{mark}{note}')
    if not same:
        rep(rep.s.dim(f'      A: {sa or "--"}'))
        rep(rep.s.dim(f'      B: {sb or "--"}'))
    return same


def check_baseline_applies(a, b, rep):
    """Drop the baseline when the two stores are not the same source data.

    A baseline encodes a judgment -- "these differences are expected between
    these two things" -- and that judgment rests on an assumption the file
    cannot state for itself: that both stores were built from the same
    segmentation, and so differ only in build time and pipeline.

    When Meta.uuid differs, the segmentation itself has moved. Bodies merge
    and split, counts change, connectivity changes, and entries written for
    annotation drift start silently absorbing real divergence. Observed on
    yakuba 2026-10-23: the nightly 4.4 build advanced a week to a new uuid
    while the frozen CalVer store did not, and the baseline went on accepting
    "45 types changed body count" as though nothing had happened.

    So a mismatch disables the baseline rather than warning about it: a run
    that cannot be trusted should not be able to report OK.

    MATCHING uuids are necessary but NOT sufficient, and this function says so
    rather than implying otherwise.  A uuid names a DVID node, and an UNLOCKED
    node keeps being written to under that same name -- so two builds citing
    one uuid read the same pointer at different times, not the same data.
    Verified on yakuba 2026-11-05: `5572acf8fd5d` was the only unlocked node
    of ~132 in the repo, and the nightly pins to it.  Ten real bodies (108k to
    1.77M voxels, all present in DVID) appeared between the nightly's build
    and a CalVer ingest the next day, with both stores reporting that uuid and
    an identical lastDatabaseEdit.  Nothing here can detect that -- it would
    take a DVID call -- so the run reports the limit instead of asserting a
    guarantee it has not checked.
    """
    if not rep.baseline:
        return
    ua = a.scalar('MATCH (m:Meta) RETURN m.uuid')
    ub = b.scalar('MATCH (m:Meta) RETURN m.uuid')
    if not ua or not ub or ua == ub:
        if ua and ub:
            # One dim line, on every baselined run: the alternative is a
            # reader taking "uuid matches" for "same source data", which is
            # exactly the inference that cost a day on yakuba.
            rep(rep.s.dim(
                f'\n  baseline applies -- Meta.uuid matches '
                f'({str(ua)[:12]}...). Note this means both stores cite the\n'
                f'  same DVID node, not that they read it at the same time: an '
                f'unlocked node keeps\n  changing under its own name. Check '
                f'DAG.Nodes[uuid].Locked before trusting a\n  structural '
                f'difference, or build both sides from a locked uuid.'))
        return
    rep.heading('--- baseline IGNORED ---')
    rep(f'  {rep.s.red("Meta.uuid differs")}: {str(ua)[:12]}... vs '
        f'{str(ub)[:12]}...')
    rep('  A baseline says which differences are expected between two builds '
        'of the SAME')
    rep('  segmentation. These are different segmentations, so its entries '
        'would absorb')
    rep('  real divergence -- bodies merged or split, connectivity changed '
        '-- as though')
    rep('  it were build-time drift. All '
        f'{len(rep.baseline)} entries are ignored for this run.')
    rep(rep.s.dim('  To compare these meaningfully, rebuild one store from '
                  'the other\'s uuid.'))
    rep.baseline = []
    rep.warn('baseline ignored: the two stores have different Meta.uuid, so '
             'accepted differences would hide real ones')


def layer_identity(a, b, rep):
    """Server and Neo4j versions.  These are EXPECTED to differ during a
    parallel release, so they are reported and never counted as failures."""
    rep('\n--- instance identity (differences here are expected) ---')
    for inst, side in ((a, 'A'), (b, 'B')):
        neo = inst.scalar('CALL dbms.components() YIELD versions '
                          'RETURN versions[0]')
        if inst.is_snapshot:
            # Width matches 'neuPrintHTTP <version>' so the neo4j column
            # still lines up against the served side.
            rep(f'  {side}  {inst.label:<28} {"not served":<23} neo4j {neo}')
            continue
        ver, _, _ = inst.request('GET', '/api/version')
        v = (ver or {}).get('Version', '?') if isinstance(ver, dict) else '?'
        rep(f'  {side}  {inst.label:<28} neuPrintHTTP {v:<10} neo4j {neo}')


def layer_data(a, b, rep, ev=None):
    """The original comparison: provenance, counts, coverage, types."""
    same = True
    rep('\n--- data ---')
    rep(f'  {"":<24} {a.label:>20} {b.label:>20}')

    rep('\n  :Meta')
    meta_q = ('MATCH (m:Meta) RETURN m.uuid, m.lastDatabaseEdit, '
              'm.latestMutationId, m.totalPreCount, m.totalPostCount')
    ma, ea = a.cypher(meta_q)
    mb, eb = b.cypher(meta_q)
    if ea or eb:
        rep(rep.s.red(f'  ERROR reading :Meta -- {ea or eb}'))
        rep.fatal(f'cannot read :Meta from '
                  f'{a.label if ea else b.label} -- {ea or eb}')
        return False
    ma = (ma or [[None] * 5])[0]
    mb = (mb or [[None] * 5])[0]
    for i, name in enumerate(['uuid', 'lastDatabaseEdit', 'latestMutationId',
                              'totalPreCount', 'totalPostCount']):
        if name == 'latestMutationId' and ma[i] is None and mb[i] is None:
            continue
        va, vb = ma[i], mb[i]
        if name == 'uuid':
            va, vb = str(va)[:12] + '...', str(vb)[:12] + '...'
        if name == 'lastDatabaseEdit':
            # Compared in full -- the appended update history is semantic,
            # and truncating it hid a real difference.  See the function.
            edit_same = compare_edit_history(rep, va, vb)
            if ev is not None:
                ev.edit_same, ev.edit_a, ev.edit_b = edit_same, va, vb
            same &= edit_same
            continue
        same &= row(rep, name, va, vb, cat='meta')

    # What uuid and latestMutationId license TOGETHER -- see the function.
    report_source_state(rep, ma[0], mb[0], ma[2], mb[2])
    if ev is not None:
        ev.uuid_same = str(ma[0]) == str(mb[0])
        if ma[2] is not None and mb[2] is not None:
            ev.mutation_same = str(ma[2]) == str(mb[2])

    rep('\n  node counts')
    for label in ['Segment', 'Neuron', 'Synapse', 'SynapseSet']:
        q = f'MATCH (n:{label}) RETURN count(n)'
        ca, cb = a.scalar(q, 0), b.scalar(q, 0)
        delta = f'  ({cb - ca:+d})' if ca != cb else ''
        if ev is not None and ca != cb:
            ev.node_moves[label] = (ca, cb)
        same &= row(rep, label, ca, f'{cb}{delta}', cat='nodes')

    rep('\n  Neurons carrying each searched property')
    counts = ', '.join(f'count(n.`{p}`)' for p in SEARCH_PROPS)
    pa, _ = a.cypher(f'MATCH (n:Neuron) RETURN {counts}')
    pb, _ = b.cypher(f'MATCH (n:Neuron) RETURN {counts}')
    if pa and pb:
        pa, pb = pa[0], pb[0]
        for i, p in enumerate(SEARCH_PROPS):
            if pa[i] or pb[i]:
                if ev is not None and pa[i] != pb[i]:
                    ev.property_moves[p] = (pa[i], pb[i])
                same &= row(rep, p, pa[i], pb[i], cat='property')
        empty = [p for i, p in enumerate(SEARCH_PROPS) if not pa[i] and not pb[i]]
        if empty:
            rep(rep.s.dim(f'  (null in both: {", ".join(empty)})'))

    rep('\n  types')
    q = ('MATCH (n:Neuron) WHERE n.type IS NOT NULL '
         'RETURN n.type, count(*) ORDER BY n.type')
    ta, _ = a.cypher(q)
    tb, _ = b.cypher(q)
    da = {r[0]: r[1] for r in (ta or [])}
    db = {r[0]: r[1] for r in (tb or [])}
    only_a = sorted(set(da) - set(db))
    only_b = sorted(set(db) - set(da))
    moved = sorted(t for t in set(da) & set(db) if da[t] != db[t])
    same &= row(rep, 'distinct types', len(da), len(db), cat='types')
    same &= row(rep, 'bodies with a type', sum(da.values()), sum(db.values()),
                cat='types')
    for title, items, src, side in ((f'only in {a.label}', only_a, da, a.label),
                                    (f'only in {b.label}', only_b, db, b.label)):
        count = rep.s.red(str(len(items))) if items else rep.s.green('0')
        rep(f'  {title}: {count}')
        if items:
            rep.diff(f'types / only in {side}: {len(items)}')
        for t in items[:12]:
            rep(f'      {t}  ({src[t]} bodies)')
        if len(items) > 12:
            rep(f'      ... and {len(items) - 12} more')
    moved_n = rep.s.red(str(len(moved))) if moved else rep.s.green('0')
    rep(f'  body count changed: {moved_n}')
    if moved:
        rep.diff(f'types / types changed body count: {len(moved)}')
    for t in moved[:12]:
        rep(f'      {t}  {da[t]} -> {db[t]}')
    if len(moved) > 12:
        rep(f'      ... and {len(moved) - 12} more')
    same &= not (only_a or only_b or moved)
    if ev is not None:
        ev.types_only_a, ev.types_only_b = len(only_a), len(only_b)
    return same


# One node per side: the per-ROI totals the pipeline stored on :Meta.
META_ROIINFO_Q = 'MATCH (m:Meta) RETURN m.roiInfo'

# One whole-graph query per side: every Segment's roiInfo, parsed and
# summed server-side.  Opt-in -- see "On the roiInfo rollup" at the top.
ROIINFO_ROLLUP_Q = (
    'MATCH (n:Segment) WHERE n.roiInfo IS NOT NULL '
    'WITH apoc.convert.fromJsonMap(n.roiInfo) AS m '
    'UNWIND keys(m) AS roi '
    'WITH roi, m[roi] AS v '
    'RETURN roi, sum(coalesce(v.pre, 0)) AS pre, '
    'sum(coalesce(v.post, 0)) AS post ORDER BY roi'
)

# What a query error looks like when the server went away underneath it.
SERVER_GONE_RE = re.compile(
    r'EOF|ConnectivityError|connection (reset|refused|closed)|'
    r'HTTP 50[234]', re.I)


def roiinfo_from_meta(inst):
    """({roi: (pre, post)}, None) from Meta.roiInfo, or (None, error)."""
    rows, err = inst.cypher(META_ROIINFO_Q)
    if err:
        return None, err
    raw = rows[0][0] if rows and rows[0] else None
    if raw is None:
        return {}, None
    try:
        info = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as e:
        return None, f'Meta.roiInfo is not valid JSON ({e})'
    if not isinstance(info, dict):
        return None, 'Meta.roiInfo is not a JSON object'
    # Entries also carry display fields (parent, isPrimary, description...)
    # that differ between pipeline versions and are not synapse totals.
    return {roi: (v.get('pre') or 0, v.get('post') or 0)
            for roi, v in info.items() if isinstance(v, dict)}, None


def roiinfo_from_segments(inst):
    """({roi: (pre, post)}, None) summed over every Segment, or (None, error)."""
    rows, err = inst.cypher(ROIINFO_ROLLUP_Q)
    if err:
        return None, err
    return {r[0]: (r[1] or 0, r[2] or 0) for r in rows}, None


def layer_roiinfo(a, b, rep, ev=None, rollup=False):
    """Per-ROI synapse totals, from the roiInfo the pipeline stored.

    roiInfo is a JSON STRING property written at CSV import.  No server
    computes it, so a difference here is never a Neo4j difference -- it comes
    from the pipeline run that produced the CSVs.  That is exactly why it
    belongs in the data layer: it is data, and reporting it among the
    endpoints invites the wrong conclusion.

    Without this check a store can pass every other data comparison -- node
    counts, types, sampled connectivity edge-by-edge, index inventory -- and
    still disagree on every ROI figure a user can see.  Observed on wasp3
    2026-11-04: all 95 ROIs differed while the data layer reported identical,
    because two different Phase 1 runs assign synapses to ROIs slightly
    differently.  Eight endpoints flagged it; none of them said "data".

    By default the totals come from the :Meta node, which the same export
    writes from the same ROI assignment: one node read per side.  With
    `rollup` they are summed out of every Segment instead.  That also sees a
    difference confined to individual Segments, but it is one whole-graph
    query per side, it needs APOC for the JSON parse
    (apoc.convert.fromJsonMap), and on a large dataset it can fill the heap
    and get the server killed -- see "On the roiInfo rollup" at the top.

    Returns True or False for a comparison that ran and None for one that
    did not, so that the summary cannot say "identical" about a check that
    never happened.  A side that cannot answer is a warning rather than a
    failed run: an absent plugin or a dropped connection is not evidence
    that two stores disagree.
    """
    rep('\n--- roiInfo totals per ROI ---')
    if rollup:
        read, source = roiinfo_from_segments, 'the Segment rollup'
        rep(rep.s.dim('  Summed from every Segment. Stored at import, so a '
                      'difference here is the pipeline, not the server.'))
    else:
        read, source = roiinfo_from_meta, 'Meta.roiInfo'
        rep(rep.s.dim('  Read from :Meta. Stored at import, so a difference '
                      'here is the pipeline, not the server.'))
        rep(rep.s.dim('  (--roiinfo-rollup sums every Segment instead; '
                      'read its help first.)'))

    da, ea = read(a)
    # B is not asked once A has failed: there is nothing to compare its
    # answer with, and the rollup is not a query to run for no reason.
    db, eb = (None, None) if ea else read(b)
    if ea or eb:
        side = a.label if ea else b.label
        rep(rep.s.yellow(f'  not compared -- {side}: {ea or eb}'))
        if rollup and SERVER_GONE_RE.search(ea or eb):
            rep(rep.s.yellow(
                '  The server went away during the rollup. Check whether '
                'that Neo4j restarted:'))
            rep(rep.s.yellow(
                '  with no memory above heap plus page cache, this query '
                'gets it killed.'))
        rep.warn(f'roiInfo / not compared: {side} could not read {source} '
                 f'({ea or eb})')
        return None

    if not da and not db:
        rep(rep.s.dim('  no roiInfo on either side -- nothing to compare'))
        return None

    same = row(rep, 'ROIs with roiInfo', len(da), len(db), cat='roiInfo')

    only_a = sorted(set(da) - set(db))
    only_b = sorted(set(db) - set(da))
    for items, side in ((only_a, a.label), (only_b, b.label)):
        count = rep.s.red(str(len(items))) if items else rep.s.green('0')
        rep(f'  only in {side}: {count}')
        if items:
            # A renamed ROI lands here, not in the count comparison -- this is
            # what a property-name change looks like from the outside.
            rep.diff(f'roiInfo / ROIs only in {side}: {len(items)}')
            for roi in items[:12]:
                rep(f'      {roi}')
            if len(items) > 12:
                rep(f'      ... and {len(items) - 12} more')
    same &= not (only_a or only_b)

    shared = sorted(set(da) & set(db))
    moved = [roi for roi in shared if da[roi] != db[roi]]
    n = rep.s.red(f'{len(moved)} of {len(shared)}') if moved \
        else rep.s.green(f'0 of {len(shared)}')
    rep(f'  ROIs with different totals: {n}')
    if moved:
        rep.diff(f'roiInfo / ROIs with different synapse totals: '
                 f'{len(moved)} of {len(shared)}')
        # Rank by absolute movement, not alphabetically: when most of the set
        # moves a little, what matters is which moved most.
        worst = sorted(moved, key=lambda r: -(abs(db[r][0] - da[r][0])
                                              + abs(db[r][1] - da[r][1])))
        rep(rep.s.dim('      largest movers (pre, post):'))
        for roi in worst[:12]:
            dpre = db[roi][0] - da[roi][0]
            dpost = db[roi][1] - da[roi][1]
            # Percentages keep a big absolute delta on a big ROI from reading
            # as worse than a small one that moved most of its synapses.
            pct = ''
            if da[roi][0] or da[roi][1]:
                pct = (f'   ({pcts(dpre, da[roi][0])} pre, '
                       f'{pcts(dpost, da[roi][1])} post)')
            rep(f'      {roi:<18} pre {dpre:+d}   post {dpost:+d}{pct}')
        if len(worst) > 12:
            rep(f'      ... and {len(worst) - 12} more')
    same &= not moved
    if ev is not None:
        ev.roiinfo_same = same

    # Totals across every ROI. Hierarchical ROIs overlap, so this does NOT
    # equal Meta.totalPreCount and is not meant to -- it is a single number
    # that moves when anything underneath it does.
    ta = (sum(v[0] for v in da.values()), sum(v[1] for v in da.values()))
    tb = (sum(v[0] for v in db.values()), sum(v[1] for v in db.values()))
    same &= row(rep, 'summed over all ROIs (pre)', ta[0], tb[0], cat='roiInfo')
    same &= row(rep, 'summed over all ROIs (post)', ta[1], tb[1], cat='roiInfo')
    return same


def pcts(delta, base):
    """A signed percentage, or '--' when there is no base to divide by."""
    if not base:
        return '--'
    return f'{100.0 * delta / base:+.1f}%'


def report_source_state(rep, uuid_a, uuid_b, mut_a, mut_b):
    """Say what Meta.uuid and Meta.latestMutationId together license.

    uuid names a DVID node.  latestMutationId is DVID's monotonic counter over
    segmentation mutations, so it records the STATE that node was in when each
    store was built.  Together they answer a question neither answers alone:
    did these two stores read the same segmentation?

    This matters because an UNLOCKED DVID node keeps being written to under
    its own name, so a shared uuid does not mean a shared read.  On yakuba
    2026-11-05 both stores reported uuid 5572acf8fd5d and the CalVer store had
    ten more Segments; the uuid alone could not distinguish read timing from a
    defect, and settling it took a DVID call and a body-by-body diff.  A
    mutation id answers it here, in the first section, with no new dependency.

    The reading that earns this its place is the NEGATIVE one: matching
    mutation ids mean a structural difference CANNOT be read timing, so a node
    count or connectivity difference is real and should be chased rather than
    waved at drift.  Verified on wasp3, where both stores read 1000342155 and
    every ROI total still differed -- which placed that squarely on the
    pipeline rather than on the source data.
    """
    if mut_a is None and mut_b is None:
        return True                      # neither store records it
    if mut_a is None or mut_b is None:
        side = 'A' if mut_a is None else 'B'
        rep(rep.s.dim(f'      {side} records no latestMutationId -- '
                      'segmentation state cannot be compared'))
        rep.warn('meta / latestMutationId: present on one side only, so '
                 'segmentation state was not compared')
        return True

    if str(uuid_a) != str(uuid_b):
        # The uuid mismatch is the headline; the mutation id adds nothing.
        return True

    if str(mut_a) == str(mut_b):
        rep(rep.s.dim(
            '      same uuid AND same latestMutationId -- both stores read '
            'the same segmentation.\n'
            '      A node-count or connectivity difference here is NOT read '
            'timing; it is real.'))
        return True

    delta = ''
    try:
        delta = f', {int(mut_b) - int(mut_a):+d}'
    except (TypeError, ValueError):
        pass
    rep(rep.s.yellow(
        f'      same uuid but latestMutationId DIFFERS{delta} -- the '
        'segmentation moved between these builds.'))
    rep(rep.s.dim(
        '      Expected where a store pins to an unlocked DVID node. '
        'Structural differences\n'
        '      below may be read timing rather than defects -- check whether '
        'the extra bodies\n'
        '      are inert before chasing them. Build both sides from a locked '
        'uuid to remove this.'))
    return True


def layer_indexes(a, b, rep):
    """Index INVENTORY, not index usage.  See the module docstring."""
    rep('\n--- index inventory ---')
    q = ('SHOW INDEXES YIELD name, labelsOrTypes, properties, state, type '
         'RETURN name, labelsOrTypes, properties, state, type ORDER BY name')
    ia, ea = a.cypher(q)
    ib, eb = b.cypher(q)
    if ea or eb:
        rep(rep.s.yellow(f'  skipped -- SHOW INDEXES unavailable ({ea or eb})'))
        rep.warn('indexes / SHOW INDEXES unavailable, inventory not compared')
        return True

    # Neo4j renamed the ordinary index type between generations: 4.4 reports
    # BTREE, 5+ and CalVer report RANGE. They are the same index. Comparing
    # the raw type name makes every index look unique to one side on any
    # 4.4-vs-CalVer comparison -- 128 phantom differences each way -- which is
    # precisely the comparison this tool exists to make.
    EQUIVALENT_TYPES = {'BTREE': 'RANGE'}

    def key(r):
        idx_type = str(r[4]).upper()
        return (str(r[1]), str(r[2]), EQUIVALENT_TYPES.get(idx_type, idx_type))

    ka = {key(r): r for r in (ia or [])}
    kb = {key(r): r for r in (ib or [])}
    row(rep, 'total indexes', len(ka), len(kb), cat='indexes')

    only_a = sorted(set(ka) - set(kb))
    only_b = sorted(set(kb) - set(ka))
    not_online_a = [r[0] for r in (ia or []) if r[3] != 'ONLINE']
    not_online_b = [r[0] for r in (ib or []) if r[3] != 'ONLINE']
    for title, items, side in ((f'only on {a.label}', only_a, a.label),
                               (f'only on {b.label}', only_b, b.label)):
        if items:
            rep(f'  {title}: {rep.s.red(str(len(items)))}')
            rep.diff(f'indexes / only on {side}: {len(items)}')
            for k in items[:10]:
                rep(f'      {k[0]} {k[1]} ({k[2]})')
            if len(items) > 10:
                rep(f'      ... and {len(items) - 10} more')
    for lbl, items in ((a.label, not_online_a), (b.label, not_online_b)):
        if items:
            rep(rep.s.red(f'  NOT ONLINE on {lbl}: {len(items)} -- {items[:5]}'))
            rep.diff(f'indexes / not ONLINE on {lbl}: {len(items)}')
    if not (only_a or only_b or not_online_a or not_online_b):
        rep(rep.s.green('  identical inventory, all ONLINE'))
    return not (only_a or only_b or not_online_a or not_online_b)


SETTINGS_OF_INTEREST = [
    # (label, candidate names newest-first -- 5.x renamed dbms.* to server.*)
    ('cypher language', ['db.query.default_language']),
    ('heap max', ['server.memory.heap.max_size', 'dbms.memory.heap.max_size']),
    ('page cache', ['server.memory.pagecache.size',
                    'dbms.memory.pagecache.size']),
    ('tx timeout', ['db.transaction.timeout', 'dbms.transaction.timeout']),
    ('read only', ['server.databases.default_to_read_only',
                   'dbms.databases.default_to_read_only']),
]


def read_settings(inst):
    """SHOW SETTINGS on 5.x and later, dbms.listConfig() before that."""
    rows, err = inst.cypher('SHOW SETTINGS YIELD name, value '
                            'RETURN name, value')
    if err:
        rows, err = inst.cypher('CALL dbms.listConfig() YIELD name, value '
                                'RETURN name, value')
    if err:
        return {}, err
    return {r[0]: r[1] for r in (rows or [])}, None


def layer_config(a, b, rep):
    """Server settings that can change answers without changing data.

    Reported, not asserted.  During a parallel release the two stacks are
    different Neo4j generations by design, so most of these differ for good
    reasons -- 4.4 does not even have the settings 5.x renamed.  The one that
    earns a warning is the Cypher language, because it changes query
    semantics rather than just resourcing.
    """
    rep('\n--- server configuration (reported, not asserted) ---')
    sa, ea = read_settings(a)
    sb, eb = read_settings(b)
    if ea and eb:
        rep(rep.s.yellow(f'  skipped -- settings unreadable ({ea})'))
        rep.warn('config / server settings could not be read on either side')
        return

    def lookup(settings, names):
        for n in names:
            if n in settings:
                return settings[n], n
        return None, None

    rep(f'  {"":<24} {a.label:>20} {b.label:>20}')
    for label, names in SETTINGS_OF_INTEREST:
        va, na = lookup(sa, names)
        vb, nb = lookup(sb, names)
        shown_a = '-- not set --' if va is None else str(va)
        shown_b = '-- not set --' if vb is None else str(vb)
        note = ''
        if na and nb and na != nb:
            # Same setting under its old and new name: not a difference.
            note = rep.s.dim(f'   ({na} vs {nb})')
        mark = '' if shown_a == shown_b else rep.s.yellow('   <-- differs')
        rep(f'  {label:<24} {shown_a:>20} {shown_b:>20}{mark}{note}')

    # APOC, which must match the server on its first two version numbers.
    apoc_a = a.scalar('RETURN apoc.version()') or '-- unavailable --'
    apoc_b = b.scalar('RETURN apoc.version()') or '-- unavailable --'
    mark = '' if apoc_a == apoc_b else rep.s.dim('   (expected to differ)')
    rep(f'  {"apoc":<24} {str(apoc_a):>20} {str(apoc_b):>20}{mark}')

    # The one that changes answers rather than resourcing.
    la, _ = lookup(sa, ['db.query.default_language'])
    lb, _ = lookup(sb, ['db.query.default_language'])
    for inst, lang in ((a, la), (b, lb)):
        if lang and 'CYPHER_5' not in str(lang):
            rep(rep.s.yellow(
                f'  NOTE {inst.label} serves {lang}, not CYPHER_5 -- the '
                f'pipeline pins CYPHER_5 and'))
            rep(rep.s.yellow(
                '       check-neuprint-snapshot asserts it, so the store was '
                'built and validated'))
            rep(rep.s.yellow('       under a different language than it is '
                             'being served under.'))
            rep.warn(f'config / {inst.label} serves {lang}, not CYPHER_5')
    if la and lb and la != lb:
        rep.warn(f'config / Cypher language differs: {la} vs {lb}')


def layer_connectivity(a, b, sample, rep):
    """Compare actual edges, not just how many there are.

    Node counts agreeing proves nothing about which bodies are joined to
    which, or at what weight: two databases can report the same relationship
    total while every edge in it differs.  This samples a deterministic set of
    bodies present on BOTH instances and compares their properties and their
    outgoing ConnectsTo edges, weights included.
    """
    rep(f'\n--- connectivity sample ({sample} bodies) ---')
    q = ('MATCH (n:Neuron) WHERE n.type IS NOT NULL '
         f'RETURN n.bodyId ORDER BY n.bodyId LIMIT {max(sample * 20, 500)}')
    ra, era = a.cypher(q)
    rb, erb = b.cypher(q)
    if era or erb:
        rep(rep.s.yellow(f'  skipped -- {era or erb}'))
        rep.warn('connectivity / body sample could not be drawn')
        return True

    common = sorted({r[0] for r in (ra or [])} & {r[0] for r in (rb or [])})
    bodies = common[:sample]
    if not bodies:
        rep(rep.s.yellow('  skipped -- no bodyIds in common'))
        rep.warn('connectivity / no bodyIds common to both instances')
        return True
    rep(rep.s.dim(f'  sampled bodyIds {bodies[0]} .. {bodies[-1]} '
                  f'({len(common)} candidates in common)'))

    idlist = '[' + ','.join(str(int(x)) for x in bodies) + ']'
    same = True

    # Per-body properties.
    pq = (f'MATCH (n:Neuron) WHERE n.bodyId IN {idlist} '
          'RETURN n.bodyId, n.type, n.status, n.pre, n.post ORDER BY n.bodyId')
    pa, _ = a.cypher(pq)
    pb, _ = b.cypher(pq)
    if digest(pa) == digest(pb):
        rep(f'  {"body properties":<24} {rep.s.green("identical")}  '
            f'({len(pa or [])} bodies)')
    else:
        same = False
        rep(f'  {"body properties":<24} {rep.s.red("DIFFERS")}')
        rep.diff('connectivity / sampled body properties differ')
        describe_difference({'data': pa}, {'data': pb}, rep)

    # Outgoing edges with weights.
    cq = (f'MATCH (n:Neuron)-[c:ConnectsTo]->(m) WHERE n.bodyId IN {idlist} '
          'RETURN n.bodyId, m.bodyId, c.weight '
          'ORDER BY n.bodyId, m.bodyId LIMIT 20000')
    ca, eca = a.cypher(cq)
    cb, ecb = b.cypher(cq)
    if eca or ecb:
        rep(rep.s.yellow(f'  edges skipped -- {eca or ecb}'))
        rep.warn('connectivity / ConnectsTo sample could not be read')
        return same

    wa = sum(r[2] or 0 for r in (ca or []))
    wb = sum(r[2] or 0 for r in (cb or []))
    row(rep, 'edges in sample', len(ca or []), len(cb or []),
        cat='connectivity')
    row(rep, 'summed weight', wa, wb, cat='connectivity')
    if digest(ca) == digest(cb):
        rep(f'  {"edge-by-edge":<24} {rep.s.green("identical")}')
    else:
        same = False
        rep(f'  {"edge-by-edge":<24} {rep.s.red("DIFFERS")}')
        rep.diff('connectivity / sampled ConnectsTo edges differ')
        describe_difference({'data': ca}, {'data': cb}, rep)
    return same


def layer_path_encoding(a, b, catalog, rep):
    """Do the path-parameter endpoints accept a correctly-encoded dataset name?

    Four endpoints put the dataset in the URL PATH rather than a query string.
    A browser building such a URL percent-encodes a colon, so a tagged dataset
    arrives as `yakuba-vnc%3Av0.0`. neuPrintHTTP reads the parameter with
    c.Param("dataset") and does not url.PathUnescape it, so the encoded form
    is treated as a literal dataset name that does not exist.

    Measured on neuprint-yakuba, 2026-10-21:
        /api/roimeshes/mesh/yakuba-vnc:v0.0/ANm     -> 200, 2,555,002 bytes
        /api/roimeshes/mesh/yakuba-vnc%3Av0.0/ANm   -> 400

    This is NOT a comparison between the two instances -- it is a property of
    each deployment -- but it belongs here because this is the tool that knows
    which endpoints take the dataset in the path. The rest of this tool sends
    the raw form, so without this check it reports those endpoints healthy
    while they are broken for any client that encodes correctly.

    Silent for untagged dataset names, where encoding changes nothing.
    """
    # Whether the server decodes the dataset in a path is a property of the
    # route, not of the key after it, so one spec per route is the whole
    # answer -- and meshes run to megabytes, fetched twice each here.
    targets = one_per_route(s for s in catalog if s.get('path_param'))
    instances = [i for i in (a, b) if needs_encoding(i.dataset)]
    if not targets or not instances:
        return
    rep.heading('--- dataset name in the URL path: raw vs encoded ---')
    rep(rep.s.dim('  A browser percent-encodes the colon in a tagged dataset '
                  'name. These endpoints'))
    rep(rep.s.dim('  take the dataset in the path, so both forms should '
                  'behave identically.'))
    for inst in instances:
        encoded = urllib.parse.quote(inst.dataset, safe='')
        rep(f'\n  {inst.label}   {inst.dataset} -> {encoded}')
        for spec in targets:
            _, _, raw_err = call(spec, inst)
            _, _, enc_err = call(spec, inst, encode_dataset=True)
            raw_s = raw_err.split(':')[0] if raw_err else 'ok'
            enc_s = enc_err.split(':')[0] if enc_err else 'ok'
            if raw_s == enc_s:
                rep(f'    {spec["name"]:<28} raw {raw_s:<10} '
                    f'encoded {enc_s:<10} {rep.s.green("same")}')
            else:
                rep(f'    {spec["name"]:<28} raw {raw_s:<10} '
                    f'encoded {enc_s:<10} {rep.s.yellow("DIFFERS")}')
                rep.warn(f'encoding / {spec["name"]} on {inst.label}: raw '
                         f'{raw_s}, encoded {enc_s} -- breaks clients that '
                         f'encode the path correctly')


def layer_endpoints(a, b, catalog, rep):
    """Call every endpoint on both and compare the responses."""
    rep('\n--- function: endpoint responses ---')
    rep(rep.s.dim('  client: E = neuPrintExplorer only, P = neuprint-python '
                  'only, EP = both'))
    rep(f'  {"endpoint":<30} {"cl":<3} {"A":>10} {"B":>10}  verdict')
    all_same = True
    results = {}
    for spec in catalog:
        name = spec['name']
        pa, _, ea = call(spec, a)
        pb, _, eb = call(spec, b)
        results[name] = (pa, pb, ea, eb)

        sa = f'{size_of(pa)}B' if ea is None else 'ERR'
        sb = f'{size_of(pb)}B' if eb is None else 'ERR'
        tag = ' [cached]' if spec.get('cached') else ''
        # Which client drives this endpoint, so a difference can be
        # traced to the thing that will actually break.
        cl = {'explorer': 'E', 'python': 'P',
              'both': 'EP'}.get(spec.get('client', ''), '?')

        if ea or eb:
            # Both sides failing the same way is not a difference between
            # them -- it usually means the endpoint is unconfigured here, or
            # broken for both.  Worth saying, not worth calling a divergence.
            if ea and eb and error_class(ea) == error_class(eb):
                rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  '
                    f'{rep.s.yellow("both failed identically")}{tag}')
                rep.warn(f'endpoint / {name}: fails on BOTH -- {ea[:70]}')
                rep(rep.s.dim(f'      {ea[:150]}'))
                continue
            all_same = False
            rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  {rep.s.red("ERROR")}{tag}')
            rep.diff(f'endpoint / {name}: '
                     + ('failed on BOTH sides differently' if ea and eb
                        else f'failed on {a.label if ea else b.label} only'))
            if ea:
                rep(rep.s.red(f'      A: {ea}'))
            if eb:
                rep(rep.s.red(f'      B: {eb}'))
            continue

        if spec.get('pick_dataset'):
            pa = pick_dataset_entry(pa, a.dataset)
            pb = pick_dataset_entry(pb, b.dataset)

        pa, dropped = strip_volatile_columns(pa)
        pb, _ = strip_volatile_columns(pb)
        if dropped:
            tag += rep.s.dim(f' [ignoring {", ".join(dropped)}]')

        if spec.get('volatile'):
            ok = digest(shape(pa)) == digest(shape(pb))
            verdict = (rep.s.green('same shape') if ok
                       else rep.s.red('SHAPE DIFFERS'))
            all_same &= ok
            if not ok:
                rep.diff(f'endpoint / {name}: response shape differs')
            rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  {verdict} '
                f'{rep.s.dim("(values vary by design)")}{tag}')
            continue

        if digest(pa) == digest(pb):
            if looks_empty(pa):
                rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  '
                    f'{rep.s.yellow("identical, but EMPTY on both")}{tag}')
                rep.warn(f'endpoint / {name}: both sides returned an empty '
                         f'response -- agreement here is not reassurance')
                continue
            rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  '
                f'{rep.s.green("identical")}{tag}')
            continue

        ua, ub = unordered_digest(pa), unordered_digest(pb)
        if ua is not None and ua == ub:
            rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  '
                f'{rep.s.yellow("same rows, DIFFERENT ORDER")}{tag}')
            rep.warn(f'endpoint / {name}: same rows in a different order')
            all_same = False
            continue

        # Same content with some list reordered.  For an endpoint whose order
        # is known to be arbitrary this is not a finding at all; elsewhere it
        # is worth a warning but not a failure.
        if digest(sorted_deep(pa)) == digest(sorted_deep(pb)):
            if spec.get('unordered_lists'):
                rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  '
                    f'{rep.s.green("identical")} '
                    f'{rep.s.dim("(list order is arbitrary here)")}{tag}')
                continue
            rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  '
                f'{rep.s.yellow("same content, DIFFERENT LIST ORDER")}{tag}')
            rep.warn(f'endpoint / {name}: same content, a list reordered')
            all_same = False
            continue

        all_same = False
        rep(f'  {name:<30} {cl:<3} {sa:>10} {sb:>10}  {rep.s.red("DIFFERS")}{tag}')
        rep.diff(f'endpoint / {name}: response content differs')
        describe_difference(pa, pb, rep)
    return all_same, results


# Columns carrying Neo4j internal node ids.  neuPrintHTTP's RankedTableQuery
# returns `id(m) AS m_id, id(n) AS n_id, id(startNode(e)) AS pre_id`, and an
# internal id is assigned at import time from insertion order -- so two
# separately built databases disagree on them however identical their data.
# Comparing them would report a difference on every parallel release.
VOLATILE_COLUMNS = {'m_id', 'n_id', 'pre_id'}


def strip_volatile_columns(payload):
    """Drop internal-id columns from a {columns, data} payload."""
    if not (isinstance(payload, dict) and isinstance(payload.get('data'), list)
            and isinstance(payload.get('columns'), list)):
        return payload, []
    cols = payload['columns']
    drop = [i for i, c in enumerate(cols) if c in VOLATILE_COLUMNS]
    if not drop:
        return payload, []
    keep = [i for i in range(len(cols)) if i not in drop]
    out = dict(payload)
    out['columns'] = [cols[i] for i in keep]
    out['data'] = [[r[i] for i in keep if i < len(r)]
                   if isinstance(r, list) else r
                   for r in payload['data']]
    return out, [cols[i] for i in drop]


def error_class(err):
    """Two errors are 'the same failure' if they share a status code and the
    same leading message.  Bodies can carry a dataset name or a node id that
    legitimately differs between instances, so compare the kind, not the text.
    """
    status = re.match(r'HTTP (\d+)', err or '')
    head = re.sub(r'[0-9]+', 'N', (err or ''))[:90]
    return (status.group(1) if status else '?', head)


def looks_empty(payload):
    """True when a response carries no actual content.

    Two instances returning the same empty answer compare as identical, which
    is correct but can read as reassurance when it is the opposite -- the
    overviewRois defect made /api/cached/roiconnectivity return an empty ROI
    list on every CalVer server, so two of them agreed perfectly while both
    were broken.
    """
    if payload is None:
        return True
    if isinstance(payload, (bytes, bytearray)):
        return len(payload) == 0
    if isinstance(payload, dict):
        inner = [v for k, v in payload.items() if k != 'columns']
        return bool(inner) and all(
            v in (None, [], {}, '') for v in inner)
    if isinstance(payload, list):
        return not payload
    return False


def pick_dataset_entry(payload, dataset):
    """/api/dbmeta/datasets returns every dataset; compare only ours.

    Return the entry's *contents*, not `{name: contents}`.  Keeping the name
    as a key makes the comparison fail whenever the two sides are different
    datasets -- which is the whole point of the legacy same-server mode -- so
    it would report a difference that is only ever the key itself.
    """
    if isinstance(payload, dict) and dataset in payload:
        return payload[dataset]
    return payload


def abridge(value, width=48):
    """A short, readable stand-in for a value in a difference line.

    Collections report their size rather than their contents: a Cypher
    `collect(...)` column can hold thousands of entries, and the useful fact
    is usually that it changed and by how much, not every element. The full
    payload is in the saved report's byte counts and digests if needed.
    """
    if isinstance(value, (list, tuple)):
        return f'<{len(value)} items>'
    if isinstance(value, dict):
        return f'<{len(value)} keys>'
    s = str(value)
    return s if len(s) <= width else s[:width - 3] + '...'


def describe_difference(pa, pb, rep, limit=4):
    ra, rb = rows_of(pa), rows_of(pb)
    if ra is not None and rb is not None:
        rep(f'      rows: {len(ra)} vs {len(rb)}')
        # Name the columns that moved.  A bare list of eleven values tells you
        # something differs but not what, which is the part you need.
        cols = pa.get('columns') if isinstance(pa, dict) else None
        shown = 0
        for i, (x, y) in enumerate(zip(ra, rb)):
            if canon(x) == canon(y):
                continue
            if cols and isinstance(x, list) and isinstance(y, list):
                moved = [(cols[j] if j < len(cols) else f'col{j}', u, v)
                         for j, (u, v) in enumerate(zip(x, y))
                         if canon(u) != canon(v)]
                # Truncate every value. A "column" is not always a scalar:
                # commonconnectivity returns a single collect(...) column
                # holding thousands of entries, and printing it whole buries
                # the report in one row.
                line = ', '.join(f'{c}: {abridge(u)} -> {abridge(v)}'
                                 for c, u, v in moved[:6])
                rep(f'      row {i}: {line[:220]}'
                    + (' ...' if len(line) > 220 else ''))
            else:
                rep(f'      row {i} A: {str(x)[:90]}')
                rep(f'      row {i} B: {str(y)[:90]}')
            shown += 1
            if shown >= limit:
                rep('      ...')
                break
        return
    if isinstance(pa, dict) and isinstance(pb, dict):
        keys = sorted(set(pa) | set(pb))
        shown = 0
        for k in keys:
            if canon(pa.get(k)) != canon(pb.get(k)):
                rep(f'      key {k!r} A: {str(pa.get(k))[:80]}')
                rep(f'      key {k!r} B: {str(pb.get(k))[:80]}')
                shown += 1
                if shown >= limit:
                    rep('      ...')
                    break
        return
    rep(f'      A digest {digest(pa)}  B digest {digest(pb)}  '
        f'({size_of(pa)}B vs {size_of(pb)}B)')


def layer_timing(a, b, catalog, reps, tolerance, rep):
    """Interleaved A,B,A,B with the first repetition discarded."""
    rep(f'\n--- timing ({reps} reps, first discarded, median reported) ---')
    rep(f'  {"endpoint":<30} {"A med":>9} {"B med":>9} {"B/A":>7}')
    flagged = []
    for spec in one_per_route(catalog):
        ta, tb = [], []
        failed = False
        for _ in range(reps):
            _, sa, ea = call(spec, a)
            _, sb, eb = call(spec, b)
            if ea or eb:
                failed = True
                break
            ta.append(sa)
            tb.append(sb)
        if failed or len(ta) < 2:
            why = 'error' if failed else 'too few samples'
            rep(f'  {spec["name"]:<30} {"--":>9} {"--":>9} {"--":>7}  '
                f'{rep.s.yellow(why)}')
            continue
        ma, mb = statistics.median(ta[1:]), statistics.median(tb[1:])
        ratio = (mb / ma) if ma > 0 else float('inf')
        mark = ''
        if ratio > tolerance or ratio < 1 / tolerance:
            mark = rep.s.yellow('   <-- outside tolerance')
            flagged.append((spec['name'], ratio))
            rep.warn(f'timing / {spec["name"]}: B/A {ratio:.2f}x'
                     + (' [cached]' if spec.get('cached') else ''))
        tag = rep.s.dim(' [cached]') if spec.get('cached') else ''
        rep(f'  {spec["name"]:<30} {ma * 1000:>7.0f}ms {mb * 1000:>7.0f}ms '
            f'{ratio:>7.2f}{mark}{tag}')
    if flagged:
        rep(rep.s.yellow(
            f'\n  {len(flagged)} endpoint(s) outside the {tolerance}x band.') +
            ' This is a measurement, not a verdict --')
        rep('  page cache, host load and hardware move these more than most '
            'regressions do.')
    return flagged


# --------------------------------------------------------------------------

def looks_like_snapshot(arg):
    """A target naming a directory on disk rather than a served dataset.

    Deliberately syntactic: a leading /, ./, ../ or ~, or a name that is
    already a directory here.  A server target never looks like any of
    those, and deciding by shape means a typo in a path reports "no such
    directory" rather than being resolved as a hostname.
    """
    return (arg.startswith(('/', './', '../', '~'))
            or Path(arg).expanduser().is_dir())


def parse_endpoints(argv_rest, snapshot_opts=None):
    """Accept `A B` with server[:dataset], the legacy `server ds-a ds-b`
    three-argument form, or a snapshot directory in place of either side."""
    opts = snapshot_opts or {}

    def side(arg, default_dataset=None):
        if looks_like_snapshot(arg):
            return SnapshotInstance(arg, **opts)
        if ':' in arg:
            server, dataset = arg.split(':', 1)
            return Instance(server, dataset)
        if default_dataset is None:
            raise SystemExit(f'ERROR: {arg!r} must be server:dataset, or a '
                             'path to a snapshot directory. Run with --help.')
        return Instance(arg, default_dataset)

    if (len(argv_rest) == 3 and ':' not in argv_rest[0]
            and not looks_like_snapshot(argv_rest[0])):
        server, ds_a, ds_b = argv_rest
        return Instance(server, ds_a), Instance(server, ds_b)
    if len(argv_rest) == 2:
        first, second = argv_rest
        a = side(first)
        # `server ds` on the B side reuses A's dataset, but only when A has
        # one to lend -- a snapshot's is not known until neo4j is running.
        return a, side(second, None if a.is_snapshot else a.dataset)
    raise SystemExit('ERROR: expected "A B", "server ds-a ds-b", or a '
                     'snapshot directory in place of either side. '
                     'Run with --help.')


# --------------------------------------------------------------------------
# attribution
# --------------------------------------------------------------------------
#
# Grouping findings by the evidence that explains them, so a report whose
# differences are all expected reads as such without any of them being
# hidden.
#
# This is deliberately NOT a confidence score.  There is no labelled corpus
# of drift-versus-regression to calibrate a percentage against, so a number
# would be a guess wearing a lab coat -- and worse, it would invite the
# skimming that the findings roll-up exists to prevent.  The failure that
# costs you is a real regression labelled "92% drift".
#
# What the run can do honestly is say which signal it measured, what that
# signal licenses, and what it does not rule out.

class Evidence:
    """What the run observed that might explain a finding.

    Filled in by the layers as they go and read once at the end.  Everything
    stored here is an OBSERVATION; attribute() is what turns observations
    into claims, and it names which claim rests on what.
    """

    def __init__(self):
        self.uuid_same = None           # None means "not checked"
        self.mutation_same = None
        self.edit_same = None
        self.edit_a = None
        self.edit_b = None
        self.roiinfo_same = None
        self.property_moves = {}        # 'type' -> (14272, 14271)
        self.node_moves = {}            # 'Segment' -> (22239857, 22239867)
        self.types_only_a = 0           # type names present on one side only
        self.types_only_b = 0

    @property
    def source_frozen(self):
        """Both stores read the same segmentation IN THE SAME STATE.

        Needs both signals. A shared uuid says they cite one DVID node; a
        shared latestMutationId says that node had not been written to in
        between. Either alone is insufficient -- see report_source_state.
        """
        return self.uuid_same is True and self.mutation_same is True

    @property
    def source_moved(self):
        """Same node, different state: the segmentation moved underneath."""
        return self.uuid_same is True and self.mutation_same is False

    @property
    def annotations_moved(self):
        """The two stores fetched annotations at different times.

        Annotations are read live from DVID at build time rather than pinned
        to the uuid, so a differing lastDatabaseEdit history is direct
        evidence of a different fetch -- and it is dated, which is why this
        counts as explained rather than merely consistent.
        """
        return self.edit_same is False

    @property
    def property_direction(self):
        """'A', 'B', 'mixed', or None -- which side carries more annotations.

        Curation is additive, so if drift is the explanation every differing
        property should move the same way. A mixed direction means something
        other than "a curator added some" and must not be waved through.
        """
        ups = downs = 0
        for va, vb in self.property_moves.values():
            try:
                va, vb = int(va), int(vb)
            except (TypeError, ValueError):
                return None
            ups += va > vb
            downs += vb > va
        if ups and downs:
            return 'mixed'
        return 'A' if ups else ('B' if downs else None)


# Which upstream data each endpoint reads. An endpoint difference whose
# upstream field ALSO differs is a symptom rather than an independent
# finding, and saying so once beats listing eight of them -- which is what
# the wasp3 run did, where seven endpoint diffs were all roiInfo.
ENDPOINT_READS = {
    'dbmeta/datasets': ('meta',),
    'cached/roiconnectivity': ('roiinfo',),
    'cached/roicompleteness': ('roiinfo',),
    'npexplorer/roiconnectivity': ('roiinfo',),
    'npexplorer/completeness': ('roiinfo',),
    'npexplorer/distribution': ('roiinfo',),
    'npexplorer/roisinneuron': ('roiinfo',),
    'npexplorer/simpleconnections': ('roiinfo', 'annotation'),
    'npexplorer/findneurons': ('roiinfo', 'annotation'),
    'npexplorer/celltype': ('annotation',),
    'npexplorer/autapses': ('annotation',),
    'npexplorer/neuronmeta': ('annotation',),
    'npexplorer/neuronmetavals': ('annotation',),
    'npexplorer/rankedtable': ('annotation',),
    'npexplorer/commonconnectivity': ('annotation',),
}

# Unattributed first, deliberately: it is the group a reader must not skip.
CAUSE_ORDER = [
    'unattributed', 'segmentation-drift', 'pipeline', 'annotation-drift',
    'server-generation', 'pre-existing', 'by-design', 'measurement',
]
CAUSE_TITLE = {
    'unattributed': 'UNATTRIBUTED',
    'segmentation-drift': 'SEGMENTATION DRIFT',
    'pipeline': 'PIPELINE',
    'annotation-drift': 'ANNOTATION DRIFT',
    'server-generation': 'SERVER GENERATION',
    'pre-existing': 'PRE-EXISTING ON BOTH SIDES',
    'by-design': 'BY DESIGN',
    'measurement': 'MEASUREMENT',
}
UNRULED = {
    'annotation-drift':
        'a correction rather than an addition -- this compares how many '
        'bodies carry\n                   each property, not what the values '
        'are.',
    'segmentation-drift':
        'a pipeline change that happens to coincide with the segmentation '
        'moving.',
    'pipeline':
        'which pipeline difference -- a code change and a non-reproducible '
        'run\n                   look the same from here.',
    'pre-existing':
        'that the defect matters. Failing on both sides makes it not a '
        'MIGRATION\n                   finding, not a non-problem.',
    'by-design':
        'a real difference hiding behind a reordering -- the row sets are\n'
        '                   compared, but only as sets.',
}


def attribute(text, ev):
    """Classify one finding. Returns (cause, verdict, note).

    `verdict` is 'explained' where direct, dated evidence covers the finding,
    and 'consistent with' where only the shape matches. Anything with neither
    stays 'unattributed', which is the default and is never reached by
    elimination: a finding moves out of it only on a signal that was actually
    measured.
    """
    key = text.split(': ', 1)[0].strip()
    detail = text.split(': ', 1)[1] if ': ' in text else ''
    cat, _, name = key.partition(' / ')

    if cat == 'timing':
        return 'measurement', 'explained', 'timing is a measurement, not a verdict'
    if cat == 'encoding':
        return 'pre-existing', 'explained', 'same behavior on both server generations'
    if cat == 'config':
        return 'server-generation', 'explained', '4.4 and CalVer name settings differently'

    if cat == 'endpoint':
        if 'fails on BOTH' in detail:
            return 'pre-existing', 'explained', 'fails identically on both sides'
        if 'different order' in detail or 'reordered' in detail:
            return 'by-design', 'explained', 'Go map iteration order, randomized per call'
        if name == 'cached/dailytype':
            return 'by-design', 'explained', 'picks a type at random on every call'
        reads = ENDPOINT_READS.get(name, ())
        if 'roiinfo' in reads and ev.roiinfo_same is False:
            cause = 'segmentation-drift' if ev.source_moved else 'pipeline'
            return cause, 'explained', 'downstream of roiInfo, which differs'
        if 'annotation' in reads and ev.annotations_moved:
            return 'annotation-drift', 'explained', 'downstream of annotations, which differ'
        if 'meta' in reads and ev.annotations_moved:
            return 'annotation-drift', 'explained', 'reports Meta.lastDatabaseEdit, which differs'
        if 'meta' in reads and ev.uuid_same is False:
            return 'segmentation-drift', 'explained', 'reports Meta.uuid, which differs'
        return 'unattributed', None, ''

    if cat == 'roiInfo':
        if ev.source_moved:
            return 'segmentation-drift', 'consistent with', \
                'the segmentation moved, so ROI membership can move with it'
        return 'pipeline', 'explained', \
            'roiInfo is stored at CSV import; no server computes it'

    if cat == 'meta':
        if name == 'uuid':
            return 'segmentation-drift', 'explained', 'a different DVID node'
        if name == 'latestMutationId':
            return 'segmentation-drift', 'explained', 'the node was in a different state'
        if name == 'lastDatabaseEdit':
            return 'annotation-drift', 'explained', \
                'this field IS the evidence -- the update histories differ'
        if ev.source_moved:
            return 'segmentation-drift', 'consistent with', 'the segmentation moved'
        return 'unattributed', None, ''

    if cat in ('property', 'types'):
        if not ev.annotations_moved:
            return 'unattributed', None, \
                'lastDatabaseEdit matches, so build timing does not explain this'
        if ev.property_direction == 'mixed':
            return 'unattributed', None, \
                'properties move in BOTH directions, which addition cannot explain'
        if ev.source_frozen:
            return 'annotation-drift', 'explained', ''
        return 'annotation-drift', 'consistent with', \
            'segmentation state was not confirmed, so bodies may have moved too'

    if cat == 'nodes':
        if ev.source_moved:
            return 'segmentation-drift', 'explained', 'the segmentation moved between builds'
        if ev.source_frozen:
            return 'unattributed', None, \
                'latestMutationId matches, so the segmentation did NOT move: ' \
                'this is not read timing'
        return 'unattributed', None, ''

    return 'unattributed', None, ''


def evidence_lines(cause, ev):
    """The measured signals supporting a cause, as display lines."""
    out = []
    if cause == 'annotation-drift':
        out.append('lastDatabaseEdit histories differ:')
        out.append(f'  A: {ev.edit_a}')
        out.append(f'  B: {ev.edit_b}')
        if ev.source_frozen:
            out.append('latestMutationId identical -- the segmentation did not move')
        d = ev.property_direction
        if d in ('A', 'B'):
            # Counts moving one way look like pure addition. The type SETS
            # can say otherwise: a type present only on the lower side means
            # a body was re-typed away from it, which is a change rather than
            # an addition. Say so -- the run has the data, and claiming
            # "addition" while holding evidence of a reassignment is the
            # overstatement this whole section exists to avoid.
            lost = ev.types_only_b if d == 'A' else ev.types_only_a
            if lost:
                out.append(f'every differing property is higher on {d}, but '
                           f'{lost} type(s) exist only on the other side --')
                out.append('  at least one body was RE-typed, not newly typed')
            else:
                out.append(f'every differing property is higher on {d}, and no '
                           'type exists only on the other')
                out.append('  side -- consistent with addition alone')
    elif cause == 'segmentation-drift':
        if ev.uuid_same is False:
            out.append('Meta.uuid differs -- a different DVID node entirely')
        elif ev.mutation_same is False:
            out.append('same uuid but latestMutationId differs -- the node was '
                       'written to in between')
    elif cause == 'pipeline':
        out.append('roiInfo is a JSON string written at CSV import, so no '
                   'server computes it')
        if ev.source_frozen:
            out.append('uuid and latestMutationId both match, so the source '
                       'data was identical')
    return out


def layer_attribution(rep, ev):
    """Group the findings by the evidence that explains them.

    Three rules keep this from becoming a confidence score by another name:

      1.  It never changes the exit code and never removes a finding from the
          roll-up above.  It adds evidence; it does not subtract findings.
      2.  Every group states what it could NOT rule out.
      3.  Attribution requires positive evidence.  "No other explanation
          comes to mind" is not evidence, so unattributed is the default and
          is printed first.

    Rule 3 is the one that matters.  The failure worth guarding against is a
    real regression grouped under drift, and the guard is that a finding only
    leaves UNATTRIBUTED on a signal the run actually measured -- a differing
    mutation id, a dated edit history -- never on the absence of an
    alternative.
    """
    if not rep.findings:
        return
    groups = {}
    for sev, text in rep.findings:
        cause, verdict, note = attribute(text, ev)
        groups.setdefault((cause, verdict), []).append((sev, text, note))
    if list(groups) == [('unattributed', None)]:
        return                      # nothing explained: the roll-up says it all

    rep('\n--- attribution ---')
    rep(rep.s.dim('  Findings grouped by the evidence that explains them. '
                  'This adds evidence; it\n  removes no finding above and '
                  'changes no verdict. UNATTRIBUTED comes first.'))

    # UNATTRIBUTED prints even at zero. That zero is the headline of a
    # passing run -- "everything here is explained" -- and a group that
    # appears only when non-empty cannot say it.
    if not any(c == 'unattributed' for c, _ in groups):
        rep(f"\n  {rep.s.green('UNATTRIBUTED')} (0)")
        rep(rep.s.dim('      every finding above has measured evidence behind it'))

    for cause in CAUSE_ORDER:
        for (c, verdict), items in sorted(groups.items(), key=lambda kv: str(kv[0][1])):
            if c != cause:
                continue
            head = CAUSE_TITLE[cause]
            if verdict:
                head += f' -- {verdict}'
            colored = (rep.s.red(head) if cause == 'unattributed'
                       else rep.s.yellow(head))
            rep(f'\n  {colored} ({len(items)})')
            for i, line in enumerate(evidence_lines(cause, ev)):
                label = '    evidence: ' if i == 0 else '              '
                rep(rep.s.dim(label + line))
            unruled = UNRULED.get(cause)
            if unruled:
                rep(rep.s.dim(f'    NOT ruled out: {unruled}'))
            for sev, text, note in items:
                tag = rep.s.red('DIFF') if sev == 'DIFF' else rep.s.yellow('WARN')
                key = text.split(': ', 1)[0].strip()
                rep(f'      {tag}  {key}')
                if note:
                    rep(rep.s.dim(f'            {note}'))


def main(argv):
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('targets', nargs='*', metavar='TARGET')
    p.add_argument('--reps', type=int, default=4,
                   help='timing repetitions per endpoint (default 4; the '
                        'first is discarded as warm-up)')
    p.add_argument('--tolerance', type=float, default=2.0,
                   help='flag timing ratios outside this band (default 2.0)')
    p.add_argument('--no-timing', action='store_true')
    p.add_argument('--no-endpoints', action='store_true')
    p.add_argument('--no-indexes', action='store_true')
    p.add_argument('--no-config', action='store_true')
    p.add_argument('--no-connectivity', action='store_true')
    roiinfo = p.add_mutually_exclusive_group()
    roiinfo.add_argument(
        '--no-roiinfo', action='store_true',
        help='skip the per-ROI roiInfo comparison.')
    roiinfo.add_argument(
        '--roiinfo-rollup', action='store_true',
        help='sum the per-ROI totals out of every Segment\'s roiInfo instead '
             'of reading them from :Meta. This also catches a difference '
             'confined to individual Segments, but it is one whole-graph '
             'query per side that can fill the heap on a large dataset, and '
             'a Neo4j with no memory above heap plus page cache is killed '
             'when it does. For a snapshot side, or a server nobody else '
             'depends on.')
    p.add_argument(
        '--no-attribution', action='store_true',
        help='skip the attribution section, which groups the findings by the '
             'evidence that explains them. The findings themselves are '
             'unaffected: attribution never removes one, never changes the '
             'verdict, and never affects the exit code.')
    p.add_argument('--sample', type=int, default=25, metavar='N',
                   help='bodies to sample for the connectivity comparison '
                        '(default 25; chosen from bodyIds present on both). '
                        'Not --samples, below.')
    p.add_argument('--samples', type=int, default=3, metavar='N',
                   help='how many ROIs and bodies to fetch meshes and '
                        'skeletons for (default 3). Every other endpoint '
                        'runs one query whatever input you give it, but '
                        'these two read a per-key store, so one ROI and one '
                        'body prove only that those are served. Raise it to '
                        'widen that check; 1 restores the old behavior. '
                        'Not --sample, above.')
    p.add_argument('--snapshot-image', metavar='IMAGE',
                   help='container image used to start a snapshot side '
                        f'(default {SNAPSHOT_IMAGE}, or $NEO4J_IMAGE)')
    p.add_argument('--snapshot-heap', metavar='SIZE',
                   help='override the snapshot conf\'s heap size, e.g. 8G. '
                        'The stock template asks for 31G, which a smaller '
                        'host will refuse to start with.')
    p.add_argument('--snapshot-pagecache', metavar='SIZE',
                   help='override the snapshot conf\'s page cache, e.g. 8G '
                        '(the stock template asks for 150G)')
    p.add_argument('--container-exec', metavar='PATH',
                   help='apptainer/singularity to start a snapshot side with. '
                        'Default: whichever of '
                        + ', '.join(CONTAINER_RUNTIMES) + ' is on PATH, or '
                        '$APPTAINER_EXEC. Give a full path when it is '
                        'installed but not on PATH.')
    p.add_argument('--snapshot-db', metavar='NAME', default='data',
                   help='database inside the snapshot (default data, which '
                        'is what the CalVer import pipeline builds)')
    p.add_argument('--no-report', action='store_true',
                   help='do not write results/<a>-vs-<b>-<stamp>.txt')
    add_color_argument(p)
    add_baseline_argument(p)
    args = p.parse_args(argv[1:])

    if not args.targets:
        print(__doc__)
        return 2

    a, b = parse_endpoints(args.targets, snapshot_opts=dict(
        image=args.snapshot_image, heap=args.snapshot_heap,
        pagecache=args.snapshot_pagecache, db=args.snapshot_db,
        runtime=args.container_exec))
    # Only a served side needs a token; a snapshot authenticates to nothing.
    if any(not s.token for s in (a, b) if not s.is_snapshot):
        print('ERROR: set NEUPRINT_JWT (or NEUPRINT_TOKEN). An anonymous '
              'client is shown fewer datasets and may not see these at all.',
              file=sys.stderr)
        return 2

    rep = Reporter(Style(want_color(args.color)),
                   baseline=load_baseline(args.baseline))
    started = datetime.now(timezone.utc)
    rep(f'compare-datasets  {started.strftime("%Y-%m-%d %H:%M:%SZ")}')

    snapshots = [s for s in (a, b) if s.is_snapshot]
    if snapshots:
        rep('\n--- starting snapshot side(s) ---')
        for s in snapshots:
            # Registered before the start attempt, not after: a start that
            # times out may still have left a server running, and that one
            # has to be stopped too.
            atexit.register(s.stop)
            if not s.start(rep):
                rep.print_fatals()
                rep(f'\nRESULT: {rep.s.red("INCOMPLETE -- nothing was compared")}')
                return 2
        # Every remaining HTTP layer asks neuPrintHTTP, and nothing is
        # serving this directory.  Turn them off here rather than letting
        # them fail a row at a time against an error that says the same
        # thing twenty times.
        if not (args.no_endpoints and args.no_timing):
            rep(rep.s.dim('  endpoint, timing and path-encoding layers '
                          'skipped: they need neuPrintHTTP,'))
            rep(rep.s.dim('  which does not serve a snapshot directory. '
                          'Data, connectivity, indexes and'))
            rep(rep.s.dim('  config are Cypher-only and run normally.'))
        args.no_endpoints = args.no_timing = True

    rep(f'  A  {a.server}  dataset {a.dataset}')
    rep(f'  B  {b.server}  dataset {b.dataset}')

    # Before anything is compared: a baseline is only meaningful when
    # both stores come from the same segmentation.
    check_baseline_applies(a, b, rep)

    layer_identity(a, b, rep)

    # Collected by the layers as they go, read once by layer_attribution.
    ev = Evidence()
    data_same = layer_data(a, b, rep, ev)

    # If the data layer could not even read :Meta, one side is unreachable or
    # the dataset is not served there.  Calling eighteen endpoints against it
    # would bury the real reason under a wall of identical failures.
    if rep.fatals:
        rep(rep.s.yellow('\n  remaining layers skipped -- see "could not '
                         'complete" below'))
        args.no_indexes = args.no_endpoints = args.no_timing = True
        args.no_config = args.no_connectivity = True
        args.no_roiinfo = True

    roiinfo_same = None if args.no_roiinfo else layer_roiinfo(
        a, b, rep, ev, rollup=args.roiinfo_rollup)
    conn_same = True if args.no_connectivity else layer_connectivity(
        a, b, args.sample, rep)
    index_same = True if args.no_indexes else layer_indexes(a, b, rep)
    if not args.no_config:
        layer_config(a, b, rep)

    endpoints_same = True
    if not args.no_endpoints or not args.no_timing:
        rep('\n--- choosing comparison inputs ---')
        inputs = choose_inputs(a, b, rep, samples=max(1, args.samples))
        catalog = endpoint_catalog(inputs)
    if not args.no_endpoints:
        endpoints_same, _ = layer_endpoints(a, b, catalog, rep)
        # Only runs when a dataset name actually needs encoding.
        layer_path_encoding(a, b, catalog, rep)
    if not args.no_timing:
        layer_timing(a, b, catalog, args.reps, args.tolerance, rep)

    rep('\n=== summary ===')
    for name, enabled, good in (('data', True, data_same),
                                ('roiInfo per ROI',
                                 not args.no_roiinfo, roiinfo_same),
                                ('connectivity sample',
                                 not args.no_connectivity, conn_same),
                                ('index inventory', not args.no_indexes,
                                 index_same),
                                ('endpoint responses', not args.no_endpoints,
                                 endpoints_same)):
        if rep.fatals:
            rep(f'  {name:<22} {rep.s.yellow("not compared")}')
            continue
        if not enabled:
            rep(f'  {name:<22} {rep.s.dim("skipped")}')
            continue
        # A layer that ran but could not compare says so. Reporting it as
        # "identical" would claim a check that did not happen.
        if good is None:
            rep(f'  {name:<22} {rep.s.yellow("not compared")}')
            continue
        # Neutral wording on purpose: whether a flagged layer is a failure is
        # decided by the findings below -- it may be only warnings, or a
        # difference the baseline accepts -- and RESULT says which.
        rep(f'  {name:<22} '
            f'{rep.s.green("identical") if good else rep.s.yellow("see findings")}')

    # Shared, so the roll-up, the baseline and the "how to accept this"
    # hint behave identically in every tool that reports findings.
    n_diff, n_warn = rep.print_findings()

    # After the roll-up on purpose: the roll-up is the authoritative list
    # of what was found, and this is commentary on it -- never the other
    # way round.
    if not args.no_attribution:
        layer_attribution(rep, ev)

    if rep.fatals:
        rep(f'\n--- could not complete ({len(rep.fatals)}) ---')
        for text in rep.fatals:
            rep(f'  {rep.s.red("ABORT")}  {text}')
        rep(f'\nRESULT: {rep.s.red("INCOMPLETE -- nothing was compared")}')
        rep(rep.s.dim('This is not evidence that the instances differ.'))
        exit_code = 2
    else:
        # The verdict follows the findings, not the per-layer booleans.
        # Two consequences, both intended:
        #   * a difference accepted by the baseline does not fail the run,
        #     which is the whole point of having one;
        #   * a WARNING no longer fails it either, so the WARN/DIFF
        #     distinction finally means something. "Same rows, different
        #     order" is not a difference in the data, and failing on it
        #     trains you to ignore a red verdict.
        ok = n_diff == 0
        verdict = (rep.s.green('OK -- instances look equivalent') if ok
                   else rep.s.red('DIFFERENCES FOUND -- see findings above'))
        rep(f'\nRESULT: {verdict}')
        rep(rep.s.dim('(Timing differences are reported as warnings but never '
                      'change this verdict.)'))
        exit_code = 0 if ok else 1

    if not args.no_report:
        stamp = started.strftime('%Y%m%d-%H%M%S')
        path = RESULTS / f'{a.label}-vs-{b.label}-{stamp}.txt'.replace('/', '_')
        rep.write(path)
        print(f'\nreport: {path}')

    # Explicit, so the container is gone before this returns rather than
    # whenever the interpreter gets round to its atexit handlers. stop() is
    # idempotent, so the registered copy is a safety net for the paths that
    # do not reach here.
    for s in snapshots:
        s.stop()
    return exit_code


if __name__ == '__main__':
    sys.exit(main(sys.argv))
