#!/usr/bin/env bash
# End-to-end demo for the temporary page workspace API (external-sort staging).
#
# Assumes the service is reachable at ${BASE_URL} (default http://localhost:8000).
# Start it with:  docker compose up --build
#
# Walks through:
#   1. open a workspace, write/flush pages with per-workspace page numbers
#   2. fill the per-workspace cache so a dirty page is evicted, then read it
#      back from the workspace's own disk area
#   3. same page number in a second workspace / in the ordinary pool:
#      independent contents
#   4. slow disk: close waits for an in-flight eviction write and still
#      removes every workspace file
#   5. injected cleanup failure: 507, workspace stays "closing", new I/O is
#      rejected, retry with the same workspace id succeeds
#   6. restart with the same data volume: leftover _ws_* files are swept,
#      old workspace ids are invalid, ordinary pages recover normally
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
ID="wsdemo-$$"

need() { command -v "$1" >/dev/null 2>&1 || { echo "missing dependency: $1" >&2; exit 1; }; }
need curl
need jq

req() { curl -sS -H 'Content-Type: application/json' "$@"; }
bar() { printf '\n=== %s ===\n' "$1"; }

bar "0. health"
req "$BASE_URL/health" | jq .
CAP=$(req "$BASE_URL/stats" | jq .max_cached_pages)
echo "page cache cap per workspace: $CAP"

bar "1. open a workspace and write pages"
WS=$(req -X POST "$BASE_URL/workspaces" | jq .workspace_id)
echo "workspace_id=$WS"
req -X PUT "$BASE_URL/workspaces/$WS/pages/p-$ID-1" -d '{"text":"run-1"}' | jq '{revision, flushed_revision, dirty}'
req -X POST "$BASE_URL/workspaces/$WS/pages/p-$ID-1/flush" | jq '{newly_flushed_revision, dirty}'

bar "2. force eviction, then read the evicted page back from disk"
for i in $(seq 1 "$CAP"); do
  req -X PUT "$BASE_URL/workspaces/$WS/pages/fill-$ID-$i" -d "{\"text\":\"fill-$i\"}" >/dev/null
done
echo "-- workspace cache after filling it (LRU pages left for disk):"
req "$BASE_URL/workspaces/$WS" | jq '{state, cached_pages, cached_page_ids}'
echo "-- read the first page back (served from the workspace staging files):"
req "$BASE_URL/workspaces/$WS/pages/p-$ID-1" | jq '{text_utf8, revision, flushed_revision}'

bar "3. page numbers are independent per workspace and vs. the ordinary pool"
WS2=$(req -X POST "$BASE_URL/workspaces" | jq .workspace_id)
req -X PUT "$BASE_URL/workspaces/$WS2/pages/same-id" -d '{"text":"workspace-2"}' >/dev/null
req -X PUT "$BASE_URL/workspaces/$WS/pages/same-id" -d '{"text":"workspace-1"}' >/dev/null
req -X PUT "$BASE_URL/pages/same-id" -d '{"text":"ordinary-pool"}' >/dev/null
echo "workspace $WS2:  $(req "$BASE_URL/workspaces/$WS2/pages/same-id" | jq -r .text_utf8)"
echo "workspace $WS:   $(req "$BASE_URL/workspaces/$WS/pages/same-id" | jq -r .text_utf8)"
echo "ordinary pool:   $(req "$BASE_URL/pages/same-id" | jq -r .text_utf8)"

bar "4. SLOW DISK: close waits for an in-flight eviction, then deletes all files"
req -X POST "$BASE_URL/admin/faults" -d '{"delay_seconds": 1}' >/dev/null
SLOW=$(req -X POST "$BASE_URL/workspaces" | jq .workspace_id)
req -X PUT "$BASE_URL/workspaces/$SLOW/pages/a" -d '{"text":"a1"}' >/dev/null
req -X PUT "$BASE_URL/workspaces/$SLOW/pages/b" -d '{"text":"b1"}' >/dev/null
# This write needs an eviction; its 1s disk write runs while close starts.
req -X PUT "$BASE_URL/workspaces/$SLOW/pages/c" -d '{"text":"c1"}' >/tmp/wsdemo-evict.$$ &
EVICT_PID=$!
sleep 0.3
echo "-- closing while the eviction write is still in flight:"
req -o /tmp/wsdemo-close.$$ -w "HTTP %{http_code}\n" -X POST "$BASE_URL/workspaces/$SLOW/close"
jq . /tmp/wsdemo-close.$$
wait "$EVICT_PID"
echo "-- any further request with the old id is rejected:"
req -o /dev/null -w "read after close -> HTTP %{http_code}\n" "$BASE_URL/workspaces/$SLOW/pages/a"
rm -f /tmp/wsdemo-evict.$$ /tmp/wsdemo-close.$$
req -X POST "$BASE_URL/admin/faults" -d '{"delay_seconds": 0}' >/dev/null

bar "5. CLEANUP FAILURE: 507, workspace stays closing, retry with same id"
req -X POST "$BASE_URL/admin/faults" -d '{"unlink_fail": true}' >/dev/null
FAIL_WS=$(req -X POST "$BASE_URL/workspaces" | jq .workspace_id)
req -X PUT "$BASE_URL/workspaces/$FAIL_WS/pages/x" -d '{"text":"x"}' >/dev/null
req -X POST "$BASE_URL/workspaces/$FAIL_WS/pages/x/flush" >/dev/null
req -o /tmp/wsdemo-err.$$ -w "first close -> HTTP %{http_code}\n" -X POST "$BASE_URL/workspaces/$FAIL_WS/close"
jq .detail /tmp/wsdemo-err.$$
req -o /dev/null -w "new write while closing -> HTTP %{http_code}\n" \
  -X PUT "$BASE_URL/workspaces/$FAIL_WS/pages/x" -d '{"text":"blocked"}'
req -X POST "$BASE_URL/admin/faults" -d '{"unlink_fail": false}' >/dev/null
req -X POST "$BASE_URL/workspaces/$FAIL_WS/close" | jq .
rm -f /tmp/wsdemo-err.$$

bar "6. RESTART: leftover staging files are swept, old ids invalid"
LEFT=$(req -X POST "$BASE_URL/workspaces" | jq .workspace_id)
req -X PUT "$BASE_URL/workspaces/$LEFT/pages/g" -d '{"text":"gone-after-restart"}' >/dev/null
req -X POST "$BASE_URL/workspaces/$LEFT/pages/g/flush" >/dev/null
req -X PUT "$BASE_URL/pages/survives" -d '{"text":"ordinary-recovers"}' >/dev/null
req -X POST "$BASE_URL/pages/survives/flush" >/dev/null
echo "-- now restart the service, e.g.: docker compose restart bufferpool"
echo "-- then verify:"
echo "   curl -s $BASE_URL/workspaces/$LEFT/pages/g   # -> HTTP 404"
echo "   curl -s $BASE_URL/pages/survives | jq .text_utf8   # -> \"ordinary-recovers\""

bar "7. teardown: close the workspaces opened above"
req -X POST "$BASE_URL/workspaces/$WS/close" | jq .
req -X POST "$BASE_URL/workspaces/$WS2/close" | jq .
echo "live workspaces:"
req "$BASE_URL/workspaces" | jq .

bar "done"
