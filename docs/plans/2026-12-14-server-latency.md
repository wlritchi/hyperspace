# Server latency: measurements, cause, and metrics

## Problem

The server is sometimes slow, and nobody sees it until a client hangs. In one
day of logs of a production server (about 4,000 sessions, a 62 MiB index),
`GET /v1/sessions` took 1 to 14 s server-side many times in a window of about
two hours, and an attach list (`open=1&top_level=1`, about 450 sessions) took
10 s once. The same lists usually take 5 to 75 ms. All these slow lists had
`writer_wait=0` and `reader_wait=0`: they did not wait for a lock. Heartbeats
sometimes took about 1 s, mostly as `writer_wait`, and once a group of
heartbeats and a state read took 9 to 11 s. The server had no metrics, so
these numbers came from the slow-request log lines and from the cluster's
container and node metrics.

## Measurements

Of 234 slow-request lines in about 6.5 hours, 166 were `GET /v1/sessions` and
46 were heartbeats. Most slow lists were the launcher poll of one host
(`harness=claude-code&lease_host=<host>&open=1&limit=1000`), every minute:
host A took 5 to 14 s, other hosts 1 to 3 s. Host A holds the lease of 341
open sessions, so its list returns 341 sessions and reads more pages than the
list of a host with a few sessions. Host A did nothing unusual; its list was
the largest one that a launcher polls.

CPU is not the cause:

- The pod used about 0.008 CPU in the slow window, the same as at other times.
- The pod has no CPU limit, so there was no CFS throttling, and its CPU
  pressure (`container_pressure_cpu_waiting_seconds_total`) was near 0 all
  day.

Storage reads are the cause:

- I/O pressure of the pod (`container_pressure_io_stalled_seconds_total`): 10
  to 17 % of the time in the slow window, 2 to 4 % after it.
- Storage reads of the pod (`container_fs_reads_total`): about 3 reads/s in
  the slow window, about 0 after it.
- Page cache of the pod (`container_memory_cache`): 1.5 to 3 MiB in the slow
  window, for a 62 MiB index. The pod used about 300 MiB of its 1 GiB limit,
  so its own limit did not reclaim the cache. The node had about 4.3 GiB
  available in the slow window and about 10.5 GiB after it, and the pod's
  memory pressure was above 0 only in the slow window. Thus reclaim for the
  node removed the index pages from the page cache. `workingset_refault_file`
  of the pod was about 250,000: pages read again after the kernel removed
  them.
- Read latency of the volume (node exporter,
  `node_disk_read_time_seconds_total / node_disk_reads_completed_total`): 50
  to 66 ms for each read in the slow window. The volume is network block
  storage. Write latency was 60 to 200 ms for each write.

Page reads of each list. A script ran `Store.list_sessions_page` on a copy of
the production index (made with the SQLite backup API, which keeps the page
layout) and counted the `read` system calls (`syscr` in `/proc/self/io`).
"Cold" is no page in any cache, "SQLite-warm" is a second run on the same
connection, and "OS-warm" is a new connection with the file in the kernel page
cache:

| List                                  | Sessions | Cold reads | SQLite-warm reads | OS-warm time |
| ------------------------------------- | -------: | ---------: | ----------------: | -----------: |
| launcher poll, host A (341 leased)    |      341 |        268 |                 2 |       5.7 ms |
| launcher poll, host with 1 lease      |        1 |        126 |                 2 |       0.6 ms |
| launcher poll, host with 20 leases    |       20 |        136 |                 2 |       1.1 ms |
| attach list (`open=1`, `top_level=1`) |      456 |        686 |               101 |      17.7 ms |

At 30 to 50 ms for each read, 268 reads are 8 to 13 s, and 686 reads with some
hits in the cache are about 10 s. These agree with the slow lists in the log.
With all pages in the kernel page cache, the same lists take 1 to 18 ms.

SQLite read caches do not help. A test with a WAL index and two connections: a
read on the read connection made 645 reads, a second read made 1, and a read
after one commit on the other connection made 649 again. SQLite empties the
page cache of a connection at the start of a read transaction when another
connection committed after its last transaction. The server commits many times
each minute (heartbeats, appends, status), so almost every read request reads
its pages through the kernel page cache. The 8 read connections of 16 MiB keep
pages only for one request.

Heartbeats. A heartbeat is a write transaction, and its commit with
`synchronous = FULL` writes and syncs the WAL. At 60 to 200 ms for each write,
a commit takes a few hundred ms, and a group of heartbeats in the same second
wait for each other: about 1 s of `writer_wait`. In the 9 to 11 s event, one
heartbeat held the writer for 11.7 s with no wait, while the volume's write
latency was up to 440 ms for each write: a stall of the storage. The other
heartbeats waited for that writer.

The slow-request line did not show the query, so a slow list did not show its
filter. The access log of uvicorn has the query string, but only for a few
hours of retention.

## Cause

1. A commit by the writer empties the SQLite cache of every read connection,
   so each list reads 100 to 700 pages through the kernel page cache.
2. When the node needs memory, it reclaims the page cache of the pod, also the
   pages of the index.
3. Each page that is not in the page cache comes from network block storage,
   at about 50 ms for each read.

Slow writes have the same third cause: each commit syncs to the same storage.

## Changes

- Metrics (`lib/metrics.py`): a latency histogram for each method, route
  template, and status, the requests in progress, the store waits of each
  request, the time each write transaction holds the writer, and the index
  warm passes. The server serves them on a separate port
  (`HYPERSPACE_METRICS_PORT`, off by default).
- Helm chart: `metrics.enabled` adds the port to the Deployment and the
  Service. `metrics.serviceMonitor` and `metrics.prometheusRule` add a
  ServiceMonitor and a PrometheusRule: p50 and p99 of each route over 15
  minutes, and the alert `HyperspaceSlowRequests` when the p99 of a route with
  at least `minRequests` requests stays above `p99Seconds` for `for`.
- An index warmer (`lib/warm.py`): a thread reads the index file and its WAL
  file every `HYPERSPACE_INDEX_WARM_SECONDS` (default 30). The reads mark the
  pages as used, so that the kernel keeps them longer, and read again the
  pages that it reclaimed, before a request needs them. A full pass reads the
  index sequentially, which is much faster on network storage than the random
  reads of a list. The thread holds no lock of the store.
- The slow-request line has the names of the query parameters (not their
  values), so that it shows which list filter was slow.

## Not changed

- The warmer does not guarantee that the pages stay in memory. Under strong
  memory pressure the kernel can still reclaim them;
  `hyperspace_index_warm_duration_seconds` then shows long passes. `mlock`
  would keep them, but the default limit of locked memory in a container is 8
  MiB.
- The storage latency, and the memory pressure of the node, are deployment
  choices. Storage with a lower latency (for example a local disk) fixes both
  the slow reads and the slow commits. A memory request for the pod that
  covers the index and the SQLite caches helps the scheduler keep memory free
  on the node.
- `synchronous = NORMAL` would remove the sync from each commit, but a commit
  could then be lost at a power failure after the server answered. The append
  protocol needs durable commits, so the server keeps `FULL`.
- Fewer page reads for each list (for example, copies of the latest status and
  placement in the session row) would make cold lists faster. The warmer and
  the metrics come first. The metrics will show if this is necessary.
