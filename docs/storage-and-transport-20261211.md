# 11 December 2026: recovery and cold-storage maintenance

## Evidence

The worker recorded API_UNAVAILABLE from 00:10 through 01:06 UTC. The old
client discarded OS exception types, so DNS, TLS and connection failure
cannot be distinguished retrospectively. Do not claim a broker outage or
that low disk space caused this network interruption without further evidence.
Expired leases fenced demo-02/06/07/10. The existing watchdog restarted
them with the normal shared restart budget; no fence/budget was cleared.

C: had about 2.2 GiB free. The ten slot bases have about 40 GB of logical
content; a sampled slot had 3.94 GB of year-based .hcc minute-bar quote
history and 27 MB of separate account trade data. Deferred update archives
are still deduplicated correctly. The new dominant growth is quote history.

## Changes and boundaries

- Transport/5xx scheduler retries cap at 30 seconds plus up to five seconds
  jitter instead of sleeping for five minutes after the API returns.
  Per-request retry count, rate-limit/auth handling, native child timeouts,
  durable leases and restart budgets are unchanged.
- Local logs retain a fixed, sanitized transport reason (DNS, TLS, timeout,
  refused/reset/unreachable, disk-full or unknown). No exception text, URLs,
  credentials or host identifiers are logged. Existing Sentry deduplication
  and API diagnostics payload schemas are unchanged.
- Cold-storage maintenance compresses only dated closed journals and
  slots/demo-01..10/bases/*/history/*/YYYY.hcc. No account trades/configuration,
  executable, active file, reparse path or unknown hard link is eligible.
- Files must be 48 hours old, between 256 KiB and 64 MiB, and not encrypted
  or already compressed. Exclusive handles reject files in use. SHA-256
  before/after and unchanged size verify each successful native compression.
- Nothing is deleted. This reduces storage growth; it cannot provide infinite
  retention on finite disk. Never describe compression as a backup.

Task `TradeTrack MT5 Cold Storage Maintenance` runs under the existing Limited
worker user every hour, with background CPU/I/O, a mutex, maximum 128 files
and three-minute work budget (eight-minute scheduler cap). Same interactive
session lifecycle as existing worker tasks: disconnected RDP is supported;
logging out still ends that session. No password is stored.

Inspect `C:\TradeTrack\worker\cold-storage\status.json`, manifest.jsonl,
task LastTaskResult and free space. A failed completed run, status older than
two hours during worker operation, or space below 10 GiB requires review.
budgetReached means the next pass continues. The archive dedup task remains.

## Validation

330 offline/native Windows tests passed, including original collector tests,
compression content/identity/timestamp preservation, busy/recent/shared-file
exclusion, protected path rejection, transport sanitization, bounded retries
and unchanged auth/rate-limit delays. Real quote-cache canary compressed
42,575,898 bytes to 17,895,424 bytes with matching SHA-256.

Production run outcomes and rollback task XML are recorded under runtime.

References:
- https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_set_compression
- https://www.metatrader5.com/en/terminal/help/start_advanced/structure
