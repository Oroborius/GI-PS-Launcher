# Generic server stacks in GI-PS-Launcher 3.8.0

Implemented on `server-stack-generic` in feature commit
`552728f0a2bdcb7077aaeb8f8877c9a486793ab0`. The branch and this report were committed
locally. The branch was never pushed.

## Configuration and supervision

- `run` starts a foreground shell command in the built checkout. Use indented lines
  for multiple commands, with the last command staying attached for the lifetime of
  the stack. Build commands use the existing `build` pipeline.
- `stop` optionally runs a shutdown command in the same checkout. The supervisor
  falls back to process-tree termination if the stack continues running. Omitting
  `stop` uses process-tree termination directly.
- Generic stacks skip Java dependency and version checks, jar validation, launcher
  edits to `config.json`, and the Java console channel. `mongo_port` opts in to
  launcher-managed MongoDB on the specified port. A generic stack configures the
  connection itself. Nonempty `config_set` is rejected with `run`.
- Omitting `run` uses the existing Java supervisor flow. The jar path is required,
  the Java minimum-version field remains optional, and MongoDB still defaults to
  port 27017.
- The supervisor tracks the stack with the existing PID and stop files. Background
  output goes to `server.log`. A standalone Start waits for the supervisor to
  spawn the command. Game launches that start the stack also wait for the configured
  local dispatch port.

## Files changed

| Files | Change |
|---|---|
| `gipsl/cfg.py` | Configuration keys, validation, and mode-specific defaults |
| `gipsl/localservers.py` | Build plan, checkout validation, saved commands, and server spec |
| `gipsl/server.py` | Generic shell supervision, optional MongoDB, and shutdown |
| `gipsl/launch.py`, `gipsl/cli.py`, `gipsl/controller.py` | Background start, foreground supervision, and dispatch-independent stop |
| `gipsl/__init__.py` | Version 3.8.0 |
| `docs/MAINTAINERS.md` | Configuration reference and Cargo and Docker Compose examples |
| `tests/test_regression.py`, `tests/test_v3_live.py` | Configuration validation and a local Git integration test |

## Verification

The integration test committed a Python stand-in to a temporary Git repo. The
launcher built it via the cfg `build` command, started it via `run`, and captured
its ready message as it listened on a free loopback port. The cfg omitted `java`,
`artifact`, and `mongo_port`. The cfg `stop` command caused a clean exit, and
the test verified port closure and supervisor cleanup. Separate local checks
verified default SIGTERM shutdown and the managed-MongoDB opt-in with a fake
`mongod`.

| Command | Passed | Failed |
|---|---:|---:|
| `python3 -I tests/test_gui_smoke.py` | 116 | 0 |
| `python3 -I tests/test_regression.py` | 119 | 0 |
| `python3 -I tests/test_background.py` | 26 | 0 |
| `python3 -I tests/test_v3.py` | 365 | 0 |
| `python3 -I tests/test_buildprog.py` | 52 | 0 |

## Real deployments

Cargo stacks need a Rust toolchain and any native dependencies. Compose stacks
need Docker, the Compose plugin, Docker daemon access, and published ports.
Keep Compose attached with `docker compose up` and use `docker compose down` for
shutdown. Persist data in named volumes or outside the checkout, which a rebuild
replaces. Configure the appropriate dispatch port for game launches. The tests ran
on Linux with local stand-ins. Real Cargo builds, Compose stacks, and the Windows
runtime were unverified.
