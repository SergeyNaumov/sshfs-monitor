# SSH and network

Why connections drop and what each setting does.

## The drop problem (history)

Observed: `stg_w02` died and never reconnected; interactive ssh sessions
of AI agents also dropped. Root causes found:

1. **Dead TCP detection took ~17 hours.** `/root/.ssh/config` had
   `ServerAliveCountMax 1024`. With default `ServerAliveInterval=0` (off)
   or huge count, a half-open connection (NAT timeout, server restart,
   CrowdSec ban) is never noticed. Fixed to `ServerAliveCountMax 4`,
   interval 15s -> dead peer detected in ~60s.
2. **No `reconnect` on most mounts.** 57 of 69 legacy aliases lacked it;
   without it sshfs gives up permanently on transport error. Now every
   mount gets `reconnect` from `build_mount_command`.
3. **ControlMaster coupling.** Two different ControlPath patterns in
   ~/.ssh/config meant sockets accumulated and a dying master could take
   connections with it. Unified to `~/.ssh/cm/%C`; mounts explicitly opt
   out (`ControlMaster=no ControlPath=none`).
4. **Server-side penalties.** stg_w02 runs CrowdSec + sshd
   PerSourcePenalties: rapid reconnect loops get the client IP banned for
   increasing durations. Exponential backoff (5s..300s) keeps us under
   thresholds; never tight-loop retries manually.

## Keepalive settings that matter

Client side (~/.ssh/config and mount options):

| Setting | Value | Effect |
|---|---|---|
| `ServerAliveInterval` | 15 | send probe every 15s of idle |
| `ServerAliveCountMax` | 4 | give up after 4 missed probes (~60s) |
| `ConnectTimeout` | 10 | fail fast on unreachable host |
| `TCPKeepAlive` | yes | kernel keepalives as backup |

Server side (if you control it, /etc/ssh/sshd_config):

| Setting | Recommended | Effect |
|---|---|---|
| `ClientAliveInterval` | 60 | server probes idle clients (was 0 = never) |
| `ClientAliveCountMax` | 3 | drop client after 3 missed probes |
| `MaxStartups` | default ok | raise if many parallel connects |
| `MaxSessions` | default ok | sessions per connection |

## ControlMaster / multiplexing

- Interactive ssh: keep multiplexing for speed
  (`ControlMaster auto`, `ControlPath ~/.ssh/cm/%C`, `ControlPersist 10m`).
  `%C` = hash of host/user/port — stable, no length issues.
- Stale sockets after master death: `scripts/clean-stale-controls.sh`
  removes sockets older than N minutes (default 120).
- Mounts never multiplex (invariant): each sshfs owns its TCP connection.

## Server-side protections to be aware of

- **CrowdSec / fail2ban**: repeated failed or rapid connects -> IP ban with
  growing duration. Backoff in this project mitigates; if banned, wait out
  the penalty or allowlist from the server.
- **PerSourcePenalties (OpenSSH)**: same idea built into sshd; penalties
  escalate per source IP.
- **sshd MaxAuthTries / login limits**: parallel mounts each open a
  connection; if a host refuses, stagger mounts rather than hammering.

## Network realities

- NAT/firewall idle timeouts typically 5-30 min: without keepalives the
  connection silently dies; first use then hangs -> this looked like
  "mount died and never came back".
- VPN hops add MTU/timeout quirks; if a specific host is flaky only over
  VPN, test direct.
- DNS changes break long-lived mounts; `reconnect` handles re-resolution.

## Quick checks on a remote host

```bash
ssh -o ConnectTimeout=10 -p <port> <user>@<host> 'uptime; sudo crowdseccli metrics 2>/dev/null | head'
# is my IP banned?
sudo fail2ban-client status sshd   # or: sudo cscli bans list
```
