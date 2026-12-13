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

- Multiplexing is global now: one `Host *` block at the end of
  `~/.ssh/config` and `/root/.ssh/config` sets
  `ControlMaster auto`, `ControlPath ~/.ssh/cm/%C`, `ControlPersist 10m`.
  `%C` = hash of host/user/port — stable, no length issues, one scheme for
  names and bare IPs alike.
- Root config: `sudo bash scripts/fix-root-ssh-multiplexing.sh --normalize`
  (idempotent, backs up, comments out older per-host `Control*` lines that
  would otherwise win by first-match).
- Interactive ssh: keep multiplexing for speed. Aliases matter: `spider`,
  `svparser01.trade.su`, `vm15.trade.su` and `185.76.253.217` are the same
  host, and the IP is listed in the host block, so nothing has to fall back
  to a bare-IP connection with its own socket.
- Stale sockets after master death: `scripts/clean-stale-controls.sh`
  removes sockets older than N minutes (default 120).
- Mounts never multiplex (invariant): each sshfs owns its TCP connection.
  That is why the server-side connect-rate rules below still matter for
  mounts even when interactive ssh reuses a single master.

## Server-side protections to be aware of

- **iptables `recent` connect-rate rule** (seen on vm15/spider and
  stg_w01/stg_w02): on the SSH port,
  `-m recent --set --name ssh_attack` then
  `--update --seconds 60 --hitcount 4 -j DROP`. Four NEW TCP connections
  from one source IP in 60 s drop the whole IP — ICMP still answers, web
  ports work, SSH times out ("Connection reset by peer" from sshfs).
  - One failed connect already emits 4 SYN retransmits inside
    `ConnectTimeout=10`, so a single flaky attempt can trip it.
  - Each dropped SYN refreshes the entry, so a retry loop never lets the
    ban expire. Hence the 130 s floor in `app.py` after connection errors.
  - Diagnosis: `cat /proc/net/xt_recent/ssh_attack`, counters in
    `iptables -L tcp_packets -n -v`; allowlist via the host's `ipset`
    (`corporate`) or an explicit ACCEPT above the `recent` rules.
  - Workaround when blocked: `ssh -J web01.trade.su -p<port> user@host`
    (different source IP) and clear the entry:
    `echo -<ip> > /proc/net/xt_recent/ssh_attack` as root.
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
