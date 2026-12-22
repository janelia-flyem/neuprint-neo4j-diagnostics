# neuprint-neo4j-diagnostics

Read-only diagnostics for the Neo4j databases behind neuPrint, and for the
clients that query them.

These were written while upgrading [`flyem-snapshot`][fs]'s Neo4j dependency
from 4.4.16 to the CalVer line ([PR #71][pr]), and they are kept out of that
repo on purpose: they probe **live servers** rather than a built snapshot, so
they do not belong in the ingestion pipeline's package. Nothing here writes to
a database.

Each one exists because a question came up that `SHOW INDEXES` and the usual
health metrics could not answer.

[fs]: https://github.com/janelia-flyem/flyem-snapshot
[pr]: https://github.com/janelia-flyem/flyem-snapshot/pull/71

## Running

Every tool runs directly (`./compare/compare-datasets.py ...`): they are
stdlib Python, bash and curl. [pixi](https://pixi.sh) adds a pinned
interpreter and a memorable name for each one, and `pixi task list` is the
menu:

```bash
pixi install                        # the default environment: python + curl, small
pixi task list                      # one task per tool, with a one-line description
pixi run fleet --no-meta            # any task; arguments pass through unchanged
pixi run compare neuprint-pre wasp3:v0.8 wasp3:v0.0
pixi run rollout neuprint-pre       # umbrella: the three checks after a neuPrintHTTP deploy
```

Task names are the verb and the thing: `fleet`, `compare`, `cypher-diff`,
`audit-indexes`, `audit-indexes-bolt`, `demo-inert-index`, `check-explorer`,
`check-python`, `check-r`, `refresh-queries`, `verify-cached`,
`verify-isnull`, `compare-fastquery`, `index-coverage`, `served-vs-complete`,
`term-loss`, `find-demo-case`, `gen-index-fix`, `extract-queries`. Each
section below shows the task next to the direct invocation.

Two more environments exist, installed only when asked for because of their
size. `pixi install -e clients` adds neuprint-python and node, for
`check-python` and `extract-queries`; pixi picks that environment by itself
when you run those tasks. `pixi install -e r && pixi run setup-r` builds the
R toolchain for `check-r` (see [Requirements](#requirements)). The two
umbrella tasks, `rollout SERVER` and `clients SERVER "DATASET ..."`, take
exactly the arguments shown; put `--` before anything you want passed through
to the tools underneath. Like `&&`, an umbrella stops at the first check that
fails, so a FAILED result names the first failing tool, not necessarily the
only one.

### Cookbook

By the question you are asking. Every example is a real command against this
fleet; set `NEUPRINT_JWT` once in the shell first.

**Did the deploy work?**

```bash
pixi run rollout neuprint-pre              # after a neuPrintHTTP deploy: Explorer queries + both regression checks
pixi run rollout neuprint-fish2            # same, any server; datasets are discovered
pixi run check-explorer neuprint-pre       # just the Explorer check, default search terms
pixi run check-explorer neuprint-fish2 "(Bc1)" SNpp         # your own terms, for a dataset the defaults miss
pixi run verify-cached neuprint-pre hemibrain wasp3:v0.8   # cached.go fixes on named datasets only
pixi run verify-isnull neuprint-cns        # IS NULL vs exists() on everything cns serves
pixi run refresh-queries ~/path/to/neuPrintExplorer v1.72.3   # before a new Explorer release: test what it will send
```

**Where is everything, and does it agree?**

```bash
pixi run fleet                             # swarm, configs, endpoints, :Meta; writes results/*.txt and *.csv
pixi run fleet --no-meta                   # 15 seconds, no container anywhere; enough for "is it Up and referenced"
pixi run fleet --notes-from results/fleet-<stamp>.csv   # carry the notes column forward
pixi run fleet --baseline fleet/baseline.txt            # once you have written one for the intended differences
```

**Are these two stores the same?**

```bash
pixi run compare neuprint-pre wasp3:v0.8 wasp3:v0.0        # two datasets on one server
pixi run compare neuprint-pre:yakuba neuprint-test         # the same dataset name on two servers
pixi run compare neuprint-pre:yakuba neuprint-test --no-timing   # skip the slow timing pass
pixi run compare /path/to/snapshot/neo4j neuprint-pre:wasp3:v1.0 # a built snapshot against what is served
pixi run compare neuprint-pre wasp3:v0.8 wasp3:v0.0 --baseline compare/baseline-wasp3.txt   # accept known differences
pixi run cypher-diff neuprint-pre wasp3:v0.0               # CYPHER 5 vs CYPHER 25 on a CalVer store
pixi run cypher-diff neuprint-yakuba yakuba-vnc:v0.0 DNa02 SNpp   # terms that exist in that dataset
pixi run spatial neuprint-fish2 fish2 fish2:v0.0           # synapses in a sphere: same? how fast? index used?
pixi run spatial neuprint-fish2 fish2 fish2:v0.0 --radius 1000 --reps 5   # bigger sphere, steadier medians
pixi run spatial neuprint-fish2 fish2 fish2:v0.0 --query @near-poi.cypher  # your own Cypher on both, same checks
```

**Is this store healthy?**

```bash
pixi run audit-indexes https://neuprint-fish2.janelia.org fish2     # inert indexes, one dataset over HTTPS
pixi run audit-indexes https://neuprint.janelia.org                 # every dataset the token can see
CYPHER_SHELL="ssh HOST docker exec -i CONTAINER cypher-shell" pixi run audit-indexes-bolt   # over Bolt, through a wrapper
pixi run demo-inert-index                  # two-minute local reproduction of the fish2_:Soma defect
```

**Do the clients still work?**

```bash
pixi install -e clients                    # once
pixi run check-python neuprint-pre         # the released neuprint-python, every dataset served
PYTHONPATH=~/path/to/neuprint-python pixi run check-python neuprint-pre vnc wasp3:v0.8   # a branch instead
pixi install -e r && pixi run setup-r      # once, 1.7 GB
pixi run check-r neuprint hemibrain:v1.2.1 hemibrain:v1.2.3 neuprint-pre/wasp3:v0.0   # one dataset per generation
pixi run check-r neuprint-pre wasp3:v0.0 --neuprintr-path ~/path/to/neuprintr        # a branch instead
pixi run clients neuprint-pre "wasp3:v0.0 hemibrain"      # both checks; stops at the first FAIL
```

**Why is neuron search missing results?**

```bash
pixi run extract-queries ~/path/to/neuPrintExplorer origin/master findneurons/queries   # whose fast query is measured
pixi run index-coverage https://neuprint.janelia.org          # which datasets index all eleven properties
pixi run served-vs-complete https://neuprint.janelia.org a    # rows users get vs the complete set, per dataset
pixi run term-loss https://neuprint.janelia.org banc:v888 lc,a,dn   # loss per term on one dataset
pixi run find-demo-case https://neuprint.janelia.org banc:v888      # a neuron the UI cannot find
pixi run gen-index-fix https://neuprint.janelia.org banc:v888       # prints the DDL; runs nothing
LIST_ONLY=1 pixi run compare-fastquery     # plan and version survey across the 4.4 servers
TERMS=lc pixi run compare-fastquery https://neuprint-cns.janelia.org   # one server, one term, quicker
```

Three habits apply everywhere. `--color always | less -R` keeps the colors
when paging a Python tool, and `COLOR=always` does the same for a shell
script. Every tool exits 0 when clean, 1 on a finding and 2 when it could not
run. Nothing here writes to a database; the one thing any of them creates is
the fleet tool's single container on the probe node, never on the manager.

## Where to look

The directories follow the order you would actually use them in, from a freshly
built snapshot through to a server users are hitting.

| Stage | What you are asking | Where |
|---|---|---|
| 1. Snapshot | Is the built database sound before anyone serves it? | **`flyem-snapshot`** — see below |
| 2. Ingestion | Did the import account for every node and edge? | **`flyem-snapshot`** — see below |
| 3. Live, one instance | Is this running server healthy and correct? | [`live/`](live/) |
| 4. Live, two instances | Are these two servers equivalent? | [`compare/`](compare/) |
| 5. Clients | Does neuPrintExplorer work against them? Does neuprint-python? | [`client/`](client/) |
| — | Which dataset is on which service, on which host, and does everything agree? | [`fleet/`](fleet/) |
| — | Did a specific fix land, and does it stay landed? | [`regression/`](regression/) |
| — | Why is neuron search returning too few rows? | [`findneurons/`](findneurons/) |
| — | Shared palette and report plumbing, not a tool | [`common/`](common/) |

### Stages 1 and 2 live in `flyem-snapshot`, deliberately

```bash
pixi run check-neuprint-snapshot <snapshot>/neo4j     # the gate: exit 0 or 1
pixi run inspect-neuprint-snapshot <snapshot>/neo4j   # open a shell on it
```

Those are installed entry points of the ingestion package, invoked by the
Jenkins job scripts, and they need the snapshot **directory** plus a container
to run it in — not a URL and a token. They ship with the thing they check, and
copying them here would leave two versions to drift apart. The dividing line
for this repo is therefore not the pipeline stage but what a tool points at: a
built artifact on disk, or a live server over the network.

## `live/` — one running server

### `audit-inert-indexes.sh` — find indexes that cover nothing (Bolt)

An index over a label no node carries reports `state: ONLINE` and
`populationPercent: 100.0`, because an index over nothing is *trivially* fully
populated. Both values are accurate and both are useless. The only way to
detect one is to ask whether any node actually carries the label.

Two cheap passes: one `SHOW INDEXES`, then one count-store lookup per distinct
label (1 DbHit each, so speed is independent of database size). Works on 4.4
and 5.x/CalVer alike — no APOC, no version-specific syntax.

```bash
./live/audit-inert-indexes.sh                               # local; finds the one user database
CYPHER_SHELL="docker exec -i neo4j-wasp cypher-shell" ./live/audit-inert-indexes.sh
NEO4J_DB=data ./live/audit-inert-indexes.sh                 # name it when a server has several
pixi run audit-indexes-bolt                                 # the same, under pixi
```

### `audit-inert-indexes-http.sh` — the same, over HTTPS

For when you have neither Bolt nor container access. Two queries per dataset
via the neuPrint API. Given a server but no dataset, it audits every dataset on
that server in sequence.

```bash
export NEUPRINT_JWT=<your token>
./live/audit-inert-indexes-http.sh https://neuprint-fish2.janelia.org fish2
./live/audit-inert-indexes-http.sh https://neuprint.janelia.org    # all datasets
pixi run audit-indexes https://neuprint.janelia.org                # the same, under pixi
```

Prefer the Bolt version if you can reach the host; this one exists because
production hosts are not always reachable that way.

### `demo-inert-index.sh` — show what an inert index costs

Reproduces the defect the audits were written to find, in a throwaway
container, and profiles the difference. Creates 190,774 nodes (fish2's
non-synaptic element count), builds the *broken* index, profiles the query a
client would really run, then adds the correct index and profiles it again.

Measured ~2000x more reads with the broken index — `381,549` DbHits against
`191` — identically on 4.4.16 and 2026.08.1. Results are correct either way;
what you lose is performance, and what you get is a clean bill of health that
means nothing.

```bash
./live/demo-inert-index.sh                                   # podman or docker, whichever is on PATH
CLI=docker ./live/demo-inert-index.sh                        # or choose
IMAGE=docker.io/library/neo4j:4.4.16 ./live/demo-inert-index.sh
```

Takes about two minutes.

## `compare/` — two instances, side by side

### `compare-datasets.py` — are these two equivalent?

Written for a parallel release, where the same dataset is served by an old and
a new stack at once and the question is whether anything a user can reach has
changed. Takes two `server[:dataset]` targets, so it compares either two
servers or two datasets on one server.

Six layers: `:Meta` provenance and node counts; **per-ROI synapse totals**
from the `roiInfo` stored on `:Meta`; a **connectivity sample** that
compares edges and weights for bodies present on both, because matching counts
prove nothing about which bodies are joined to which; the index inventory;
server configuration; and **19 read-only endpoints**, 23 responses at the
default `--samples 3`.

The `roiInfo` layer is there because counts, types and sampled connectivity can
all match exactly while every ROI figure a user sees is different — observed on
wasp3, where all 95 ROIs disagreed and the only sign of it was eight endpoints
flagging downstream. `roiInfo` is stored as a JSON string at CSV import rather
than computed per query, so a difference in it is always the pipeline that
built the CSVs, never the server. The totals are read from the one `:Meta`
node; `--no-roiinfo` turns the layer off.

`--roiinfo-rollup` sums the totals out of every Segment instead, which also
catches a difference confined to individual Segments. It is off by default
because it is a whole-graph query: each side parses the `roiInfo` JSON of every
Segment (this needs APOC), and on a dataset of 21 million Segments that filled
a 31G heap. A Neo4j container whose memory limit is exactly heap plus page
cache is killed when that happens, and the dataset is gone for every client
until the container restarts. Keep the rollup for a snapshot directory, which
the tool starts and stops itself, or for a server nobody else depends on, and
remember that two front ends can share one Neo4j.

```bash
./compare/compare-datasets.py neuprint-pre:yakuba neuprint-test   # two servers
./compare/compare-datasets.py neuprint-pre wasp3:v0.8 wasp3:v0.0  # one server
./compare/compare-datasets.py neuprint-pre:yakuba neuprint-test --no-timing
pixi run compare neuprint-pre wasp3:v0.8 wasp3:v0.0               # the same, under pixi
```

#### Comparing a snapshot before it is copied

Either side may be a **snapshot directory** — the `conf/ data/ logs/ plugins/`
tree flyem-snapshot writes, before anyone copies it to a server:

```bash
./compare/compare-datasets.py /groups/.../wasp3-v0.0/neo4j neuprint-pre:wasp3:v1.0
```

neo4j is started on that directory in a container, queried, and stopped again.
The point is to run the comparison **before** the copy: a count discrepancy
found now costs a re-export, found afterwards it costs the transfer as well.

Four of the five layers — data, connectivity, indexes, config — only ask Cypher
questions, so they run unchanged. The endpoint, timing and path-encoding layers
need neuPrintHTTP, and nothing is serving a directory; they are skipped with a
notice rather than failing a row at a time.

Needs `apptainer`, so run it where the snapshot lives. The stock snapshot conf
asks for a 31G heap and a 150G page cache — on a smaller host, pass
`--snapshot-heap 8G --snapshot-pagecache 8G`. Ports are picked free at startup
and bound to loopback, so this never collides with a neo4j already running on
the node.

Starting the server also reads `Meta.tag`, which is what neuPrintHTTP composes
the served name from (`dataset:tag`). `check-neuprint-snapshot` does not look
at it, and an empty one is what makes a parallel release collide — so the
report names this side the way it will actually be served, and says so when
there is no tag.

The endpoint table carries a **`cl` column** saying which client drives each
endpoint, so a difference can be traced to the thing that will actually break:

```
endpoint                       cl           A          B  verdict
dbmeta/datasets                EP      57297B     57297B  identical
cached/roiconnectivity         E          32B        32B  identical, but EMPTY on both
skeletons/skeleton[11005]      EP       4227B        ERR  ERROR
```

`E` is neuPrintExplorer only, `P` is neuprint-python only, `EP` is both. The
tags come from the clients' actual call sites. The split is lopsided — 16 of
the 19 are `E`, 3 are `EP`, none are `P` — because `cached/*` and
`npexplorer/*` simply do not exist for neuprint-python. So a clean run here
says much more about the website than about the Python client; for that, see
`client/check-neuprint-python.py`.

Differences and warnings are colorized and collected into one findings block at
the end, so a long report cannot hide one. Three things it is careful about:

- **Agreement is not correctness.** Two instances can return the same empty
  answer because both are broken — that is exactly what the `overviewRois`
  defect did to `/api/cached/roiconnectivity`. Empty-on-both is flagged.
- **Identical failures are not differences.** An endpoint that 404s on both
  sides means it is unconfigured, not that the two disagree.
- **Internal ids are excluded.** `id(n)` is assigned from import order, so two
  separately built databases always disagree on `m_id`/`n_id`/`pre_id`.

Meshes and skeletons are checked against **`--samples` keys each** (default 3),
and named for the key they used — `roimeshes/mesh[ANm]`. Every other endpoint
runs the same query whatever input it is handed, so one input settles it. These
two read a per-key store, where one ROI and one body prove only that those are
served; yakuba v0.0 had a store wired to one dataset and silent for the other,
and a single sample is a thin way to catch that. The timing and path-encoding
layers still use one key per route, since neither question is about the key.

Timing is reported — A/B interleaved, first repetition discarded, median not
mean — but never changes the verdict. A timing comparison between two machines
is a measurement, not a verdict.

After the findings block comes an **attribution section**, which groups those
same findings by the evidence that explains them: a differing
`latestMutationId` means the segmentation moved, a differing
`lastDatabaseEdit` history means the two builds fetched annotations at
different times. It is not a confidence score — there is no labeled corpus of
drift-versus-regression to calibrate a percentage against, and a number would
invite the skimming the findings block exists to prevent. Three rules keep it
honest: it never removes a finding or changes the exit code, every group says
what it could **not** rule out, and a finding leaves `UNATTRIBUTED` only on a
signal that was actually measured, never by elimination. `UNATTRIBUTED (0)` is
printed even when empty, because that zero is the headline of a clean run.
`--no-attribution` turns the section off.

### `cypher-version-diff.py` — does the Cypher language version matter?

A CalVer server defaults `db.query.default_language` to `CYPHER_25`, while the
ingestion pipeline pins `CYPHER_5`. This runs the client's real queries under
both and compares row sets, rather than reasoning from a changelog.

```bash
./compare/cypher-version-diff.py neuprint-pre wasp3:v0.0
./compare/cypher-version-diff.py neuprint-yakuba yakuba-vnc:v0.0 "DNa02" "SNpp"   # your own terms
pixi run cypher-diff neuprint-pre wasp3:v0.0
```

The question only exists from Neo4j 5 on: pointed at a 4.4 dataset it says
"nothing to compare" and exits 2 rather than reporting twelve parse errors as
divergences. The default terms are from hemibrain and the optic lobe; a term
that matches no row under either version is reported as "not exercised", not
as agreement, and a run where every term comes up empty gets no verdict.

### `spatial-check.py` — are spatial queries indexed, fast, and the same?

The ingest creates a POINT index `<ds>ElementLocation` on
`<ds>_Element(location)`, and neuPrintExplorer's spatial plugin asks for the
elements within a distance of a point. Neo4j 4.4 can create that index but
cannot use it in a query (its manual calls POINT a "future index", for
migration only), so on 4.4 every spatial query is a scan of the whole Element
label. From Neo4j 5 on the index serves `point.distance()`. This is the one
place a CalVer store should be dramatically faster, and the spelling changed
too: `distance()` on 3.5 and 4.4, `point.distance()` on 5+.

```bash
./compare/spatial-check.py neuprint-fish2 fish2 fish2:v0.0
./compare/spatial-check.py neuprint-fish2 fish2 fish2:v0.0 --point 56549 32907 10140 --radius 500
./compare/spatial-check.py neuprint-fish2 fish2 fish2:v0.0 --query @near-poi.cypher
pixi run spatial neuprint-fish2 fish2 fish2:v0.0
```

Per dataset it picks the distance function for the server's version, lists
the indexes on `location` with their `readCount` before and after (5+ reports
it; 4.4 does not), and runs three queries with the median of `--reps`: the
element count within `--radius` of `--point`, the synapses in that sphere
with type and confidence, and a control that asks the same question with an
`abs()` bounding box no index can serve. Then it compares the synapse lists.
Index use is a measured fact: `readCount` rose, or it did not. Neo4j flushes
those statistics a few seconds behind the queries, so the tool waits up to
`--settle` seconds for the counter to move and falls back to the timing gap
against the control, with a warning, if it never does. Radius and
point are in the dataset's coordinate units (voxels; `Meta.voxelSize` is
printed), and with no `--point` a synapse from the first dataset is the
center, so the sphere has data in it. A first run slower than `--slow`
seconds is not repeated, because the 4.4 scan takes a minute on a
50-million-element store.

On fish2 the day it was deployed: the same 283 synapses on both, 55 to 66 s
on 4.4.16 against 0.03 s on 2026.08.1 with `readCount` up by 6, and the
unindexable control at 35 s on both, which is what proves the index rather
than the hardware made the difference.

`--query` runs your own Cypher on both datasets instead of the built-in
three: a string, `@FILE`, or `-` for stdin, written for the neuPrint API with
plain labels (`:Neuron`, `:Synapse:Element`; the server prefixes them per
dataset). Write the distance function either way; the tool respells it per
store, `point.distance()` for 5+ and `distance()` for 3.5 and 4.4, so one
file serves both sides. Rows are compared as values, nodes as their property
maps, so `RETURN n, s` works; the table says identical rows, or how many
exist only on each side, and notes when only the order differs. The index
check applies when the query has a distance predicate on `location`; there
is no control query in this mode. A query that joins from `:Neuron` through
`:SynapseSet` to the synapses near a point returned 47 rows in 0.04 s on the
CalVer fish2 and did not finish inside neuPrintHTTP's 180 s gateway limit on
the 4.4 one, which is the practical form of "4.4 cannot use the index".

## `client/` — the two clients, against a real server

### neuPrintExplorer

`check-rollout.py` verifies a neuPrintExplorer release across every dataset on
a server, in two parts: whether the new bundle actually arrived, and whether
the server answers the queries that build sends. Its verdicts distinguish
"not deployed" from "deployed and broken", which matters during a rollout.

`refresh-queries.sh` re-extracts those queries from a neuPrintExplorer checkout
at a pinned ref, so what gets tested is what the component really sends rather
than a transcription of it.

```bash
export NEUPRINT_JWT=<your token>
./client/refresh-queries.sh ~/path/to/neuPrintExplorer v1.72.3    # or NEUPRINTEXPLORER=~/path/to/neuPrintExplorer
./client/check-rollout.py neuprint-pre
pixi run refresh-queries ~/path/to/neuPrintExplorer v1.72.3       # the same, under pixi
pixi run check-explorer neuprint-pre
```

Full documentation: [`client/README.md`](client/README.md).

### neuprint-python

`check-neuprint-python.py` asks the **real `NeuronCriteria`** to generate
Cypher for twelve representative criteria shapes, scans the generated text,
then executes each as a `WHERE` clause against every dataset you name.

It exists because of a gap that let a serious defect sit in a release.
`regression/verify-isnull-compat.py` checks that `x.y IS NULL` means the same
as `NOT exists(x.y)` — but its expressions are transcribed by hand, so it
would keep passing if `NeuronCriteria` changed underneath it. This one tests
what the installed package actually emits.

```bash
# needs `neuprint` importable -- it exercises the real code, not a copy.
# Under pixi the `clients` environment provides the released package:
pixi install -e clients
pixi run check-python neuprint-pre
# To test a checkout or branch instead, put it first on PYTHONPATH; it wins
# over the installed package, under pixi or not:
PYTHONPATH=~/path/to/neuprint-python pixi run check-python neuprint-pre vnc wasp3:v0.8
PYTHONPATH=~/path/to/neuprint-python ./client/check-neuprint-python.py neuprint-pre vnc wasp3:v0.8
```

Two independent checks per shape:

- **The generated text.** Any `exists(` is flagged outright, since Neo4j 5
  removed it — *and this needs no migrated dataset to detect*. Pointed at a
  fleet that is still entirely 4.4, it would have caught the defect months
  before the first cutover exposed it.
- **Execution.** Each expression runs and its rows are counted. A
  `SyntaxError` on one Neo4j generation and not another is the signature of a
  removed construct.

Verified in both directions, which is the only way to know a regression test
works: against neuprint-python 0.6.4 it reports six of the twelve shapes
broken — every one that touches null handling, including `cropped=False` and
`status=['Traced', None]` — and against the fixed branch it reports `OK`.

Without `neuprint` importable it exits **3** and says so, rather than quietly
testing nothing. Note neuprint-python's own test suite reads
`NEUPRINT_APPLICATION_CREDENTIALS`; this script takes the repo's
`NEUPRINT_JWT` and passes it to `Client()` explicitly, so one token works
everywhere.

### neuprintr

`check-neuprintr.R` is the R counterpart: it calls the **real neuprintr
functions** whose Cypher changed for Neo4j 5 — `neuprint_typeof()`,
`neuprint_name_field()`, `neuprint_search()`, `neuprint_ids()`,
`neuprint_get_meta()`, `neuprint_get_synapses(roi=)`,
`neuprint_connection_table()` — against every dataset you name, and reports
per function and per dataset.

```bash
# needs R with neuprintr and its dependencies; the point is the real package
./client/check-neuprintr.R neuprint-pre wasp3:v0.0 --neuprintr-path ~/path/to/neuprintr

# the run worth keeping: one dataset per Neo4j generation on the current fleet.
# A bare dataset uses the first server named; server/dataset names its own.
./client/check-neuprintr.R neuprint hemibrain:v1.2.1 hemibrain:v1.2.3 neuprint-pre/wasp3:v0.0

# the same, from this repo's `r` environment (see "Requirements"): R, the
# dependency stack and neuprintr itself, so --neuprintr-path is only needed
# to test a checkout
pixi install -e r && pixi run setup-r            # once
pixi run check-r neuprint hemibrain:v1.2.1 hemibrain:v1.2.3 neuprint-pre/wasp3:v0.0
pixi run check-r neuprint-pre wasp3:v0.0 --neuprintr-path ~/path/to/neuprintr
```

The roll-up ends with `neo4j generations covered: 3.5.3, 4.4.16, 2026.08.1`.
A run that touched only one generation gets a **WARN**, because a construct
removed in another generation can only appear as a *difference* when both are
in the run; the emitted-text scan is the half that still works with one.

neuprintr's own test suite cannot do this job: it is pinned to hemibrain body
ids, hemibrain cell types and a saved ROI hierarchy, so against any other
dataset it fails for data reasons and says nothing about the Cypher. This
script instead **discovers** a connected body, a cell type and an innervated
ROI on each dataset, then uses those. Run across datasets on different Neo4j
generations it produces the compatibility table directly.

The same two checks per function as the Python version:

- **The emitted text.** Every statement the package sends is captured by
  tracing `neuprint_fetch_custom()` and scanned for `exists(` and
  `apoc.meta.type(` — the two things Neo4j 5 and APOC 5 removed. This needs
  no migrated dataset to detect.
- **Execution.** Each function runs with the discovered arguments and must
  return a sensible value (a `STRING`, one id, a `soma` column that is not
  `NA`). A function that runs but finds nothing is **NO-DATA**, not OK, and
  becomes a WARN in the roll-up: "did not fail" is trivially true when
  nothing was asked.

Verified in both directions, as a regression check has to be: neuprintr
1.4.0 (`e74bf69`) against a 2026.08.1 dataset reports 8 of 10 functions
broken and both constructs `EMITTED`; the fixed branch reports `OK` on 3.5.3,
4.4.16 and 2026.08.1 with both constructs `absent`.

`--neuprintr-path <checkout>` loads a checkout in place via `pkgload`, so a
branch can be tested without installing it. Without a loadable package the
script exits **3** and says so.

## `fleet/` — the whole swarm, in one picture

### `fleet-status.py` — which dataset is where, and does everything agree?

Rebuilds the "config to neo4j service map" from the live swarm instead of by
hand, and adds what a spreadsheet cannot hold: what each neuprinthttp instance
serves right now, which `dataset:tag` each running neo4j actually contains and
which public hosts expose it, when each container last started, where its
data lives, how much memory it is allowed and how much of that it is using,
and how much of each node the swarm has already promised away.

```bash
export NEUPRINT_JWT=<your token>
./fleet/fleet-status.py                                    # full run
./fleet/fleet-status.py NODE                               # the same run, showing one node only
./fleet/fleet-status.py --no-meta                          # skip the cypher-shell pass
./fleet/fleet-status.py --no-memory                        # skip the memory read on each node
./fleet/fleet-status.py --no-endpoints                     # skip the https probes (no token needed)
./fleet/fleet-status.py --no-dvid                          # skip asking DVID whether each uuid is locked
./fleet/fleet-status.py --notes-from previous-map.csv      # keep the hand-written notes
./fleet/fleet-status.py --baseline fleet/baseline.txt      # accept known, intended differences
./fleet/fleet-status.py --no-report                        # terminal only, nothing under results/
./fleet/fleet-status.py --manager HOST --probe-node HOST --user NAME     # override the defaults
pixi run fleet --no-meta                                   # any of the above, under pixi
pixi run fleet NODE --no-meta                              # e.g. one node, without the container
```

`--color` and `--baseline` work as in every other tool here (see `common/`).

Needs key-based ssh as the operator account (`--user`) to the swarm manager
(`--manager`), to the probe node (`--probe-node`) and to every node that runs
a neuprinthttp instance or a neo4j store; the defaults for all three are in the source. It is read-only against the
swarm: nothing is scaled, started, stopped or written on any host. The only
thing it creates is one short-lived `docker run --rm` container on the probe
node per run, and it checks that node first. `--no-meta` skips the container
entirely and finishes in about 15 seconds. The memory read is about three
of those: one ssh per node, reading kernel files, with no docker command and
no container (`--no-memory` skips it). The endpoint probes run in parallel,
one thread per instance, so an unreachable endpoint costs at most one 30 s
timeout for the whole run, not one per endpoint.

It opens one ssh connection per host and reuses it for every command
(ControlMaster, sockets in a private temp dir removed at exit). Besides saving
handshakes, that makes a run survive a resolver hiccup: the swarm hosts
only resolve through the site's search domain, and once that blinked
mid-run, after the swarm and configs had been collected, leaving all
28 Meta reads of the day to fail with "Could not resolve hostname". Now the
name is looked up once, when the connection is made, and a command that dies
with ssh's own exit status is retried once. If the single probe command still
fails, the Meta pass is reported with one `probe / <node>` warning, the
header says how many stores were read, and every store is marked "not read"
rather than reported as a fault of the store.

Six sources, each collected independently so one failing does not blank the
others:

| source | from | gives |
|---|---|---|
| **swarm** | `docker service ls / inspect / ps`, `docker node ls`, `docker inspect` of the running and the finished tasks, all on the manager | replicas (Up, Parked = 0/0, Not deployed), image tag = Neo4j version, `host.role` placement constraint, the node(s) the task is actually on and when it started, the `/data` volume, heap and page cache settings, the swarm memory limit, the memory and CPUs each node has installed and each service reserves, and how the last few finished tasks of each service ended |
| **configs** | `/opt/conf/<instance>/conf/config.json`, read over ssh **from the node each neuprinthttp runs on** | main store (**M**) and every `mainstore-alternatives` entry (**A**), each with its `database` key if any; credentials held in memory for the Meta pass and never written |
| **endpoints** | `https://neuprint-<x>.janelia.org/api/{version,dbmeta/database,dbmeta/datasets}` | what each instance serves, from outside |
| **meta** | `MATCH (m:Meta) RETURN m.dataset, m.tag, m.uuid, m.hideDataSet, m.totalPreCount, m.totalPostCount, m.latestMutationId, m.lastDatabaseEdit` (as one pipe-joined string), via `cypher-shell` in one throwaway container on the probe node, over the swarm overlay network | `dataset:tag` per running store — the only way to tell `wasp3:v0.8` from `wasp3:v0.0`, whose uuid and lastDatabaseEdit are identical — plus hidden, uuid, synapse counts, the newest DVID mutation the build saw and when |
| **dvid** | `GET /api/repo/<uuid>/info` on the DVID server each config names as the skeleton source for that `dataset:tag` (`datatypes.skeletons[].engine-config.server`), one fetch per repo, no token | whether the node each store was built from is **locked**, how many mutations the repo has seen since, and which node the skeletons are actually fetched from |
| **memory** | the memory cgroup of each running neo4j container (`memory.max`, `memory.stat`, `memory.events` on cgroup v2; `memory.limit_in_bytes`, `memory.stat`, `memory.oom_control` on v1) and the names of the processes in it, read over ssh **on the node the container runs on**, with no docker command | the limit the kernel enforces, the memory in use that cannot be reclaimed, the room left, how often the kernel has killed a process in the container for memory, and whether java is running in it |

Why configs come from the running node and not the manager: every host carries
copies of every config directory, and some are stale. The first run found the
idle worker holding ten `neuprinthttp-*` directories while running no
neuprinthttp at all; those are the copies a hand edit lands in by mistake.

Why Meta goes over the overlay network: the operator account has no docker
access on one of the nodes, so `docker exec` cannot reach the stores there,
but a container on the stack's attachable overlay can reach every service by
VIP from any node. (By VIP, not by name: Java's URI parser rejects the
underscore in `neo4j-manc-v1_2_3`, and the name silently falls back to
`localhost`.)

Why the probe runs on an idle worker and not the manager, and why it is one
container rather than 28: on 2026-11-17 the manager, up for years with store
memory configured to nearly all of the box, was failing order-6 kernel
allocations, so every `docker run` risked `error creating veth pair: cannot
allocate memory`. Three Meta passes that afternoon, 28 container starts each,
hit that repeatedly, and at the end of the third the overlay sandbox on the
manager was rebuilt and every container on the node lost overlay connectivity
until the Docker daemon was restarted. Three things changed as a result:

- **The probe node is the idle worker** (`--probe-node`): far more memory than
  its one store needs, no allocation failure in its kernel log. The manager
  keeps only the read-only `docker service` queries. (Not the third node: the
  operator account cannot run docker there.)
- **One container per run.** A single `neo4j:4.4.16` container runs
  cypher-shell for every store from inside, four at a time: 4.4's
  cypher-shell speaks Bolt to the 3.5, 4.4 and 2026.08.1 servers alike
  (verified against wasp3:v0.0). A fleet of 28 stores costs one interface
  creation instead of 28, and the pass takes seconds instead of minutes.
  `--probe-image` overrides the image; note that the CalVer image's own
  cypher-shell does not run on the probe node (Docker 20.10, whose default
  seccomp profile predates the syscalls its Java needs) except with
  `--security-opt seccomp=unconfined`, which the probe deliberately avoids.
  The container's own time limit is sized from the store count (one
  `CYPHER_TIMEOUT` per round of four stores, plus a minute to start), so a
  few hung stores cannot time out the stores that did answer. If the
  container fails to start, it is retried once; a timeout is not retried.
  A store that is Up but has no VIP on the overlay is reported as not read
  rather than probed by a name that cannot resolve.
- **A pre-flight check refuses to start a container on a host that is
  failing allocations** or is short of the right kind of memory: it reads
  the node's `dmesg` for the last hour and `/proc/meminfo`, and refuses on
  any allocation failure, under 32 GB `MemAvailable`, under 16 GB `MemFree`,
  or `Committed_AS` above 1.5x `CommitLimit`. The last two are what
  `MemAvailable` alone misses: the manager that day had well over 100 GB
  available and still failed, because almost none of it was actually free
  and it was committed to several times its limit. If `dmesg` is
  unreadable, the host passes only
  with twice the headroom on every figure. On a bad answer the Meta pass is
  skipped with one `probe / <node> / unsafe` warning instead of probing.

3.5 servers have auth enabled; their credentials come from whichever
config.json points at them, travel inside the script on ssh's stdin, are
piped into the container as a bash string (no argv, no temp file), and are
handed to a shell function that sets cypher-shell's environment. At no point
is a password an argument that `ps` on any host could show.

**Verdicts.** `DIFF` is an inconsistency between two sources: a config points
at a service that is Parked or does not exist; a service is Up but no config
references it (the table calls it `Up (unused)`); a service is Degraded, with
fewer replicas running than it asks for, whether or not a config names it;
a service is Up but **nothing answers on bolt**, or bolt answers
but a one-row Meta query does not finish in two minutes, so whatever it
holds is not served; a dataset:tag is held by two running services; a
placement constraint names one node and the task runs on another; an endpoint
serves a dataset no store behind it holds, or fails to serve one that a store
does hold; a **tagged** dataset was built from a DVID node that is **not
locked**, so the release's tag names data that can still change under it;
a neo4j container is up with **no java process** in it, so the service
reads 1/1 and serves nothing.
`WARN` is context: an endpoint unreachable from here, a config
directory with no service, a config.json that could not be read (which also
suspends the "unreferenced" check, since a store that config might name cannot
be called unreferenced), stale config copies, a CalVer store named without a
`database` key, a probe node judged unsafe, a probe container that Docker
could not start or that did not finish in time, an Up store with no VIP on the
overlay (so it could not be probed), a Meta read that failed for a reason
other than bolt being down, a DVID server that could not be asked, two
stores that share a uuid but saw different mutation ids, skeletons
fetched from a DVID node upstream of the store's or outside its lineage,
and the capacity and memory findings described next.

**Capacity.** After the node list the report has one row per node: memory
and CPUs installed, reserved and free, the number of tasks placed there, and
how many services are parked there with what they would reserve if started.

```
--- capacity: what the swarm has reserved on each node ---
  node         memory  reserved      free    cpus reserved  free   tasks  parked (would reserve)
  node-a      1007.2G    928.0G     79.2G     256      106   150      15  1 (20.0G, 2 CPUs)
  node-b      1006.9G    896.0G    110.9G     256      232    24      34  10 (180.0G, 50 CPUs)
```

These are the scheduler's own figures. It places a task only where the
task's reservation still fits in installed minus reserved, on memory and on
CPUs separately. A task that fits nowhere is not an error to the swarm: it
stays Pending until any other service on that node stops, takes the room
that frees, and the service that stopped cannot come back. That is how a
store nobody was using took a nightly store's place during its swap, and
the public site for that dataset was down for six hours. The service had
been scaled to zero by hand; a stack deploy from a file that still said one
replica asked for it again on a node with no room.

Two `WARN` findings come out of the table:

- `capacity / <service> / no room`: a service that is not running (Parked,
  or Degraded with a task that has no node) reserves more memory or more
  CPUs than its node has free. Starting it leaves it Pending.
- `capacity / <node> / parked`: the parked services pinned to the node fit
  one at a time but not all together, which is what a stack deploy from a
  stale file would ask for.

`reserved` counts a service against the node its task is on; `parked` and
the findings go by the `host.role` constraint, so a service that is not
running and has no such constraint belongs to no row. The figures are
reservations only: memory used outside the swarm on the same host, and a
container using more than it reserved (up to its limit), are not in them,
so a node can be short of memory with room left to reserve. The table is
read from the running swarm, not from the stack file, so it also counts a
service the file no longer has.

**Memory.** A limit is a setting; whether the store fits inside it is not.
After the services table the report has one row per running store, measured
on the node it runs on:

```
--- memory: what each running store uses of its limit ---
  service                  on          limit heap+cache    in use     room kills  java     killed tasks
  neo4j-fib19              node-b      14.0G      10.0G      9.2G     4.8G     0  running  -
  neo4j-flywire            node-a     125.0G     125.0G*   101.0G    24.0G     0  running  4, last 2026-12-10
  neo4j-optic-lobe-v1_1    node-b      60.0G      60.0G*    57.1G     2.9G     0  running  -
```

`limit`, `in use` and `kills` are the kernel's own figures for the
container, from its memory cgroup. `in use` is anonymous memory: heap, page
cache and the native memory a JVM uses outside both. That is what the kernel
cannot reclaim, so it is what the limit is really measured against; file
cache is left out, because the kernel drops it before it kills anything.
`room` is the limit minus `in use`. `heap+cache` is what the service is
configured to use, and a `*` marks a limit no larger than that: such a store
has nothing left for native memory once its heap and its page cache are both
full. The star is not a finding on its own, because a store smaller than its
page cache never fills it, but it is the sizing every kill here has had in
common.

What a kill looks like depends on the image, and neither form shows in
`docker service ls`:

- On 4.4 and later the container ends with the java process. The swarm
  starts a new task, the service reads `1/1` again within a minute, and the
  new container's kill count is zero. The only trace is the swarm's record
  of the finished task, which failed with exit 137 (128 + SIGKILL). That is
  the `killed tasks` column. One store here had been killed four times in
  two months and another three times in one evening; the report showed
  neither, only a `since` date that had moved.
- On the 3.5 image java is not the container's first process. The container
  stays up with nothing listening, the service reads `1/1`, and the store
  serves nothing until someone restarts it; one sat that way for a day and
  a half. Here the kill count is not zero and `java` reads `GONE`. A full
  run also reports such a store as bolt not answering; this says why, and
  says it without the probe container.

The findings:

- `memory / <service> / no java` (`DIFF`): the container is running and none
  of its processes is java.
- `service / <service> / killed` (`WARN`): a finished task of the service
  failed with exit 137 in the last 14 days. Older ones stay in the table.
- `memory / <service> / oom kill` (`WARN`): the kernel has killed a process
  in a container that is still serving.
- `memory / <service> / room` (`WARN`): less than 5% of the limit is left.
- `memory / <node> / not read` and `memory / <node> / no cgroup` (`WARN`):
  the node could not be reached, or a container's cgroup is not where the
  tool looks. The stores concerned are named, and shown as not measured.

What the figures cannot say. Exit 137 means the container was killed, not
why: for a store it is as a rule the memory limit (the kernel log on the
node settles it), but a restart of the Docker daemon or of the host ends
every container on the node the same way. So a failure that falls within 15
seconds of failures of two or more other services on the same node is not
counted. A task the swarm stopped on purpose is `shutdown`, not `failed`,
even when it had to be killed after its grace period, so a restart or a
nightly swap never counts. The swarm keeps only the last few tasks of each
slot and drops them when a service is scaled to zero, so the column is
recent history, not a ledger. `java` reads `?` when the process names cannot
be read and `kills` reads `?` where the node's kernel does not expose the
counter; neither is reported as a fault. `--no-memory` skips the node reads;
the `killed` finding stays, because it comes from the swarm.

**One node.** `fleet-status.py NODE` answers "what is going on with this
node": `NODE` is a `host.role` label or a hostname, short or full. The
report then has that node's row in the node and capacity tables, the stores
pinned to it or running on it, the neuprinthttp instances that run on it,
and the findings that involve any of those. The `configs` column still
names every instance that reads a store, wherever the instance runs.

The run is not narrowed, only the report. Whether a store on this node is
referenced depends on configs that live on other nodes, and whether its
`dataset:tag` is held twice depends on stores elsewhere, so every source is
read in full and the verdicts are the ones a full run gives. A finding that
involves two nodes (a front end on one pointing at a parked store on the
other) shows in both views, and one about the probe shows in every view. A
DVID server that could not be asked is a data source, not a swarm node,
even where the two share a host name: its warning names the stores whose
uuid was looked up there and the instances whose skeleton source was, and
shows only in the views of the nodes that have one of them. The last line of the report
says how many findings were left out. The exit status counts only the
differences shown, and the report files are named
`fleet-<stamp>-<node>.txt` and `.csv`, so a one-node sheet is never taken
for the map of the whole fleet. A name that is no node of the swarm exits 2
and lists the nodes.

**Provenance.** The report's provenance section lists, per running store,
the DVID node it was built from and that node's state in its repo. Two
lessons paid for this: a release tag and the nightly of the same dataset
once shared a uuid, which looked like "same data" until the mutation ids
showed the nightly had captured the unlocked head twelve hours earlier; and
a `v0.0` was served for two days from a build off a different node than
the one its skeletons were configured for. An untagged (nightly) store on
an unlocked node is the normal case and is only shown, not reported; a
tagged store on one is a `DIFF`. Skeletons fetched from a node *downstream*
of the store's are fine (regenerated later on the same lineage, body ids
unchanged) and are not reported; upstream or off-lineage nodes are.

The bolt check earned its place on the first full run: three 3.5 services
(`neo4j-fib19`, `neo4j-hemibrain-v1_0_1`, `neo4j-hemibrain-v1_1_0`) reported
`1/1` replicas and had been "Up" for months, yet had no process listening on
7687 — which is why their datasets had been missing from neuprint.janelia.org
with no error anywhere. `docker service ls` cannot see that; a bolt
connection can.

**Outputs.** `results/fleet-<stamp>.txt` is the report; `results/fleet-<stamp>.csv`
is the spreadsheet with the original's columns (service, Status, version, node,
M/A per instance, notes) plus columns the original could not have. A service
that a config names but the swarm does not have still gets a row, with Status
`Not deployed`, so a retired store keeps its place (and its note) in the sheet.
Both files are gitignored: they name internal hosts.

| column | from | why |
|---|---|---|
| `Status` | `docker service ls`, plus the configs and `:Meta` | `Up`, `Degraded (n/m)`, `Parked`, `Not deployed`; `Parked` for a service scaled to zero on purpose (0/0: none wanted, none running), which is a choice, whereas one that should run and does not is `Degraded (0/n)`; `Up (unused)` for an Up store that no neuprinthttp config names, so nothing reads it (an old store left running as a fallback after a cutover, or one never wired in); and `Hidden` for an Up store whose Meta has `hideDataSet=true`, which runs and is served but is not listed by neuPrintExplorer. The judge treats both as Up: an unused store also gets the "unreferenced" DIFF, while hiding is a choice, not a fault. `Up (unused)` is not shown while any config.json is unreadable. |
| `running on` | `docker service ps` | the node the task is actually on (every node, if a service has more than one task); `node` is the `host.role` placement constraint, blank when the constraint is of another kind. A mismatch is a DIFF. |
| `since` | the running task's `Status.Timestamp` | when the container last (re)started. `neo4j-fib19` had been Up for weeks while dead on bolt; this is how long. |
| `serves` | `Meta.dataset:tag` | what the store holds. Names lie: `neo4j-wasp` holds `wasp3:v0.8`, `neo4j-wasp-calver` holds `wasp3:v0.0`. |
| `served by` | each endpoint's `/api/dbmeta/datasets`, plus the configs | the public hosts that actually expose a dataset:tag this store holds and whose config names this store. M/A says configured, `serves` says held, this says reachable. When two running stores hold the same dataset:tag, only the one a config points at is listed. |
| `uuid` | `Meta.uuid` | which DVID node the store was built from. On its own it does not prove the same data: see the next three columns. |
| `dvid node` | `GET /api/repo/<uuid>/info` on the config's skeleton server | `locked`, or `UNLOCKED (+N since)` with the repo mutations since the build; `not checked: <why>` when the DVID server could not be asked or the uuid is not a DVID node (bucket-backed datasets); blank when no config names a DVID server for the dataset:tag. |
| `mutation id` | `Meta.latestMutationId` | the newest segmentation mutation the build saw. Two stores with the same uuid and different mutation ids were built from a moving head at different times. |
| `captured` | the first half of `Meta.lastDatabaseEdit` | when the build read DVID, to the second. The second half of that property is rewritten by neuprinthttp while the store runs, so it is not used. |
| `pre / post` | `Meta.totalPreCount / totalPostCount` | size sanity: two stores claiming the same dataset:tag should agree. |
| `data dir` | the mount at `/data` | the named volume (or host path) the store lives in; needed before moving anything off a host. |
| `heap`, `page cache`, `memory limit` | `NEO4J_*_memory_heap_max__size`, `NEO4J_*_memory_pagecache_size`, the swarm resource limit | configured, not measured: what the store may use, for capacity planning when consolidating hosts. Three columns so a sheet can sum them. Only the memory keys leave the host: the same Env block can carry `NEO4J_AUTH`. |
| `memory reserved`, `cpus reserved` | the swarm resource reservation | what the scheduler sets aside on the node for each task, and what a parked service needs free there before it can start again. Summed by `running on`, they give the capacity table's `reserved`. |
| `memory in use`, `memory room`, `oom kills`, `java` | the container's memory cgroup, read on its node | measured, where the three before are configured: the anonymous memory the store is using, what is left of its limit, how often the kernel has killed a process in this container for memory, and whether java is running in it (`gone` = up and serving nothing). One value per running container; `not measured: <why>` in the first when the node or the cgroup could not be read; blank when the pass was skipped. |
| `killed tasks` | the swarm's record of finished tasks | how many of the service's remembered tasks failed with exit 137, with the date of the last: a store that was killed and replaced, which its new container no longer shows. |

When the probe container cannot run at all, or does not finish within its
time limit, that is reported once as `probe / <node> / <image>` with the
Docker error, and every store is marked "not read" rather than reported as a
fault of the store.

Baseline patterns suggested under the findings end in a colon, so that a
pattern for `neo4j-fish2` does not also accept `neo4j-fish2-v0_7`.

Exit 0 when consistent, 1 when any `DIFF` remains after the baseline, 2 when
the swarm could not be queried, no token is set without `--no-endpoints`, or
the node named on the command line is not in the swarm.

## `regression/` — did a specific fix land?

Each of these pins down one defect, and each is worth keeping because the same
mistake can come back.

- **`verify-cached-fix.py`** — the three Neo4j 5 Cypher defects in
  neuPrintHTTP's `api/cached/cached.go` ([PR #96][http96]). Runs the old and
  new form of each query on three Neo4j generations at once and expects a
  specific pattern: identical on 3.5/4.4, fixed on 2026.x.
- **`verify-isnull-compat.py`** — the `exists(x.y)` substitutions in
  neuprint-python's `NeuronCriteria`. Same idea, same three generations.
- **`compare-fastquery-forms.sh`** — neuPrintExplorer's `buildFastQuery`, which
  mixes a non-grouping variable into an aggregating `WITH`: accepted by Cypher
  4.4, rejected by Cypher 5 (`42I18`). "It compiles" is a much weaker claim
  than "it returns the same rows", so this compares full result sets, content
  and row order, against real data. `LIST_ONLY=1` is worth running on its own —
  it reports each dataset's Neo4j version and whether the fulltext index the
  fast query needs exists at all.

```bash
export NEUPRINT_JWT=<your token>
./regression/verify-cached-fix.py neuprint-pre
./regression/verify-isnull-compat.py neuprint-pre
LIST_ONLY=1 ./regression/compare-fastquery-forms.sh
pixi run verify-cached neuprint-pre                        # the same three, under pixi
pixi run verify-isnull neuprint-pre
LIST_ONLY=1 pixi run compare-fastquery
pixi run rollout neuprint-pre                              # check-explorer + both verify-* in one go
```

[http96]: https://github.com/connectome-neuprint/neuPrintHTTP/pull/96

## `findneurons/` — search-quality diagnostics

A second set, for neuPrintExplorer's neuron autocomplete rather than for index
health. The autocomplete picks between a fulltext-index query and a label scan
per dataset, and the two agree only while the index covers every property that
dataset actually populates — which is deliberately fewer than the eleven the
search ranks on. When a populated property falls outside the index, results go
missing silently.

These measure that: index coverage per dataset, rows a user actually receives
versus the complete set, and the remediation DDL. See
[`findneurons/README.md`](findneurons/README.md). Under pixi they are
`extract-queries`, `index-coverage`, `served-vs-complete`, `term-loss`,
`find-demo-case` and `gen-index-fix`.

## What these found

- **217 inert indexes on the live fish2 database**, 30% of its node indexes,
  from a colon in an element label (`fish2_:Soma` where nodes carry
  `fish2_Soma`). Identical behavior on 4.4.16 and 2026.08.1, so a pre-existing
  defect rather than an upgrade regression.
- **The proposed `buildFastQuery` fix is equivalent**, not merely compilable:
  24 comparisons across every deployed dataset that can run the query, up to
  67,449 rows, all identical in content and row order.
- **The fast query cannot run on 10 of 16 production datasets** — 3 on Neo4j
  3.5.3 (no `CALL {}` subqueries) and 7 on 4.4.16 with no fulltext index of any
  name. Both fail with an error rather than a degraded result, so
  `useFastQuery` needs a per-dataset capability check.
- **Three Neo4j 5 defects in neuPrintHTTP's cached API** ([PR #96][http96]),
  which blank three neuPrintExplorer home-screen panels on a CalVer server. One
  fails loudly with a 400; two fail silently, because `CASE x WHEN NULL`
  compares with equality and `NULL = NULL` is null rather than true. That
  pattern matched on 4.4 and does not on 5+, so an upgrade silently stops a
  fallback from running, with nothing logged.
- **The same removed syntax in neuprint-python**, where `NeuronCriteria`
  generated `exists(x.y)` in ten places — including for `cropped=False` and any
  value list containing `None`, both everyday idioms. Ordinary analysis scripts
  returned HTTP 400 against any CalVer dataset.

The write-ups live in `flyem-snapshot`: [`inert-index-demo.md`][d] and
[`neuprint-search-query-fixes.md`][q]. Both are on the `neo4j-5-upgrade`
branch, unmerged as of this writing — see [PR #71][pr].

[d]: https://github.com/janelia-flyem/flyem-snapshot/blob/neo4j-5-upgrade/inert-index-demo.md
[q]: https://github.com/janelia-flyem/flyem-snapshot/blob/neo4j-5-upgrade/neuprint-search-query-fixes.md

## Color

These reports get long. Color is what lets you scan one instead of reading it,
so every tool here — Python and shell alike — draws from one palette in
`common/style.py` and `common/colors.sh`. The meanings are fixed, so that
learning them once is enough:

| Color | Means | Looks like |
|---|---|---|
| **red** | a difference, a failure, something wrong | `DIFF`, `FAIL`, `DIFFERS`, `MISSING`, `INERT 217`, `SyntaxError` |
| **yellow** | a warning, or agreement that is not reassurance | `WARN`, `SKIPPED`, `same rows, DIFFERENT ORDER`, `identical, but EMPTY on both` |
| **green** | clean, identical, as expected | `PASS`, `identical`, `ok`, `11/11 (complete)`, `RESULT: OK` |
| **cyan** | a heading | `=== wasp3:v0.8`, section rules |
| **dim** | an aside — context, provenance, "expected to differ" | `SKIP`, `....`, `[cached]`, `(list order is arbitrary here)` |

So a run you can ignore is mostly green, and anything needing attention is red
or yellow. In a report like this, your eye goes to the two flagged rows without
reading the other seventeen:

```
  endpoint                       cl           A          B  verdict
  dbmeta/datasets                EP      57297B     57297B  identical            <- green
  cached/roiconnectivity         E          32B        32B  identical, but EMPTY on both   <- yellow
  npexplorer/completeness        E        3927B      3927B  identical            <- green
  skeletons/skeleton[11005]      EP       4227B        ERR  ERROR                <- red

  --- findings (1 difference(s), 9 warning(s)) ---
    DIFF  endpoint / skeletons/skeleton[11005]: failed on wasp3:v0.0 only   <- DIFF in red
    WARN  endpoint / cached/roiconnectivity: both sides returned an empty response
```

### Turning it on and off

Three values, the same three for both controls:

| Value | What it does | When you want it |
|---|---|---|
| **`auto`** | **The default.** Color on when stdout is a terminal, off when it is piped or redirected. | Almost always. It keeps escape codes out of files without your having to think about it. |
| **`always`** | Force color on, even through a pipe. | When the thing reading the pipe *can* render color — `\| less -R`, `script`, capturing a screenshot — which is the one case auto gets wrong. |
| **`never`** | Force color off, even on a terminal. | A terminal that mangles ANSI, or a log you want clean. Largely redundant with `NO_COLOR`, which does the same across every tool at once. |

Two controls, meaning the same three things:

```bash
./compare/compare-datasets.py A B --color always    # Python tools take a flag
COLOR=always ./live/audit-inert-indexes-http.sh ... # shell scripts take an env var
COLOR=always ./compare/compare-datasets.py A B      # ...and so do the Python ones
```

The shell scripts take positional arguments and cannot spare a `--color` flag,
hence `COLOR`. The Python tools honor **both**, so one `COLOR=always` covers
everything and you need not remember which tool is which.

Precedence, highest first:

1. an explicit `--color` on the command line, `--color auto` included
2. the `COLOR` environment variable
3. `NO_COLOR` — presence alone disables, per [no-color.org](https://no-color.org)
4. whether stdout is a terminal

Default behavior is therefore: **on when you are reading it, off when a machine
is.** The case worth knowing is a pager, where auto-detection is wrong because
the pipe can in fact render color:

```bash
COLOR=always ./client/check-rollout.py neuprint-pre | less -R
```

An unrecognized `COLOR` value is ignored rather than fatal — it is ambient
environment, often set years ago for some other tool, and failing a diagnostic
run over it would be obnoxious. An unrecognized `--color` value *is* rejected,
because you typed that one.

### Two guarantees

**Saved reports are always plain text.** `results/*.txt` has escape sequences
stripped before writing, so a report stays readable years later and pastes
cleanly into a ticket.

**Generated code is never colored.** `findneurons/gen-index-fix.sh` emits
Cypher DDL meant to be piped into `cypher-shell`, and it does not source the
palette at all. `COLOR=auto` would protect the piped case, but someone running
it on a terminal and copying the output would carry invisible codes into their
statements. The rule is: color reports, never generated code.

## One warning that applies to everything here

**`/api/dbmeta/datasets` returns fewer datasets to an anonymous client than to
a token holder.** On `neuprint.janelia.org` that is nine versus ten, and the
hidden one was the worst case we found. An unauthenticated audit can produce a
confident all-clear that means nothing.

## Requirements

`bash`, `python3` (stdlib only), and `curl` for the HTTP scripts. The Bolt
audit needs `cypher-shell`; the demo needs `podman` or `docker`; the
`findneurons` extractor needs `node` and a neuPrintExplorer checkout.
`pixi.toml` provides the Python, curl and node, in three environments, for
`osx-arm64` and `linux-64`; it deliberately does not provide `cypher-shell`,
`docker` or ssh keys.

| environment | adds | for |
|---|---|---|
| `default` | `python`, `curl` | everything except the two client checks and the extractor |
| `clients` | `neuprint-python` (from the `flyem-forge` channel), `nodejs` | `check-python`, `extract-queries` |
| `r` | `r-base` and neuprintr's dependency stack from conda-forge, plus compilers | `check-r`; `pixi run setup-r` finishes it |

**Two deliberate exceptions to "stdlib only":**
`client/check-neuprint-python.py` needs `neuprint` importable, because its
whole purpose is to exercise that package's real query builder rather than a
transcription of it. The `clients` environment provides the released
package, and `PYTHONPATH=<checkout>` in front of either invocation tests a
branch instead; without the package the script exits 3 and says so, rather
than reporting a pass it never earned.
`client/check-neuprintr.R` likewise needs R with neuprintr and its
dependencies (plus `pkgload` if you pass `--neuprintr-path`). It exits 3 on
the same principle. The `r` environment is 1.7 GB for one script, which is
why it is opt-in: `pixi install -e r` fetches everything conda-forge carries
as prebuilt binaries, and `pixi run setup-r` then installs the three packages
it cannot: `nat` from GitHub, because neuprintr's `DESCRIPTION` requires a
development version (`>= 1.9.2.9000`) that CRAN does not carry; `drvid`,
which is GitHub-only; and `neuprintr` itself, so that `check-r` works without
`--neuprintr-path`. If you also want to regenerate neuprintr's documentation,
add `r-roxygen2=7.3.2` to the `r` feature — the version pinned in its
`DESCRIPTION`, so a rebuild produces no spurious `.Rd` diffs.

**Every HTTP script here reads `NEUPRINT_JWT`, falling back to
`NEUPRINT_TOKEN`**, and uses it only in a request header — never printed, never
written to a report, never placed on a command line. One token authenticates
against all the Janelia servers, since they share an auth backend.
`compare-datasets.py` additionally accepts a per-server override,
`NEUPRINT_JWT_<SERVER>`, for the case where that stops being true.

Note that **neuprint-python uses a different variable**,
`NEUPRINT_APPLICATION_CREDENTIALS`, and its test suite raises at import time if
that one is unset. Nothing in this repo reads it, but it is the same token:

```bash
export NEUPRINT_APPLICATION_CREDENTIALS="$NEUPRINT_JWT"
```

Tested on macOS `bash` 3.2 and on Linux, so no bash-4 syntax.

`results/` holds timestamped output from the Python tools and is gitignored —
it is evidence, not source, and this repo is public while those reports name
internal hosts and carry dataset statistics.
