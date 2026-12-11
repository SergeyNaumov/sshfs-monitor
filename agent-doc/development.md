# Development

## Code map

| File | Role | Key symbols |
|---|---|---|
| `mountlib.py` | pure logic, no FastAPI | `read_config`, `get_section`, `Section`, `build_mount_command`, `parse_options`, `is_mounted`, `find_sshfs_pids`, `probe_health`, `HealthResult`, `cleanup_mount`, `ensure_mount_dir`, `do_mount`, `do_umount`, `MountError`, `kill_pids` |
| `app.py` | FastAPI service | `MountState`, `backoff_delay`, `MOUNT_TIMEOUT`, `CHECK_INTERVAL`, endpoints `/connections*`, `/health`, `/debug/mounts` |
| `bin/sshfsctl` | CLI | subcommands list/status/mount/umount/remount/doctor/gen-aliases |
| `static/script.js` | UI | polls `/connections` every 5s |
| `tests/test_mountlib.py` | unittest suite | config parsing, command building, probe, backoff |

Design rule: anything testable lives in `mountlib.py`; `app.py` only adds
asyncio orchestration and HTTP. The CLI is a thin wrapper over mountlib.

## Running locally

```bash
cd ~/projects/sshfs-monitor
/home/sv/.venv/bin/python3 -m unittest discover tests -v
SSHFS_MONITOR_CONF=./sshfs_connections.conf \
  /home/sv/.venv/bin/python3 -m uvicorn app:app --port 8001
```

Use a throwaway conf for experiments (see tests' CONF fixture) so you
don't touch production sections. E2E recipe that worked:

1. minimal conf with one real section;
2. `POST /connections/<name>/mount` -> verify `/proc/mounts` + `ls`;
3. kill sshfs pids via `mountlib.find_sshfs_pids` (NOT `pgrep -f` — it
   matches the pgrep command line itself);
4. watch recovery within ~2 check intervals;
5. `POST .../umount` -> monitoring stops (desired=false).

## Tests

stdlib unittest only (no pytest dependency). Run:
`python3 -m unittest discover tests`. Tests must not require root,
network, or real mounts — they use tempfiles and nonexistent paths.

When adding features: add a test in the same style; keep runtime < few s.

## Gotchas (learned the hard way)

- **sshfs daemonizes**: on success the child keeps inherited stdout/stderr
  fds open, so `communicate()` hangs forever. Capture to a temp file and
  `wait()` for exit instead (both app.py and mountlib.do_mount do this).
- **pgrep -f matches itself** when the pattern appears in your own command
  line; use `mountlib.find_sshfs_pids` (exact argv equality) instead.
- **scandir on dead FUSE blocks uninterruptibly**: always probe through
  `probe_health` (thread + timeout); never inline.
- **/proc/mounts lies** about dead FUSE mounts (see troubleshooting.md).
- **Config is read at startup**; changes need a service restart (or CLI
  invocation, which re-reads per command).
- Deprecation warning for `@app.on_event("startup")` is expected on
  FastAPI current; migrate to lifespan only if it becomes an error.

## Adding a section end-to-end

1. Edit `sshfs_connections.conf`; add `autostart=true` if it should be
   always-on.
2. `./bin/sshfsctl doctor` — sanity check parsing.
3. Restart service (root script) or mount via API.
4. Optional: `sshfsctl gen-aliases >> ~/.bashrc`, new shell.

## Style

- Python 3.12, type hints on public functions in mountlib.
- Keep docs in `agent-doc/` <= 200 lines each; update the relevant file
  when behaviour changes (AGENTS.md links them).
- Commits: small, imperative mood; branch `fix/monitor-recovery` until
  merged.

## Future ideas (not done)

- Migrate app.py to lifespan handlers (removes deprecation warning).
- Optional per-section auth for the API if ever exposed beyond loopback.
- Metrics export (prometheus) from /health data.
- pytest migration if the suite grows beyond unittest comfort.
