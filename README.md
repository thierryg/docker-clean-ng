# docker-clean-ng

Safe, predictable housekeeping for the Docker daemon.

`docker-clean-ng` is a defensive rewrite of docker-clean (v2.0.4) by ZZROT Design. It
removes stopped containers, unused images, volumes, networks, and build cache.
It never removes a resource that a surviving container still uses, and it never
removes anything before you confirm.

The project ships two editions with the same behavior, options, exit codes, and
log format:

| Edition | Command-line tool    | Interactive console   | Requirements                         |
|---------|----------------------|-----------------------|--------------------------------------|
| Bash    | `docker-clean-ng`    | `docker-clean-tui`    | Bash 4.4+, coreutils `timeout`, optional `flock` |
| Python  | `docker_clean_ng.py` | `docker_clean_tui.py` | Python 3.8+, standard library only   |

The original `docker-clean` script (v2.0.4) is kept in the repository for
reference and backward compatibility.

## Key features

- **The plan is what runs.** The tool takes an inventory first, then shows the
  plan. The plan it shows is exactly what it executes.
- **Explicit confirmation.** Nothing is removed without `--yes`, an interactive
  confirmation, or `--dry-run`. If there is no TTY and `--yes` is missing, the
  tool refuses to run.
- **Dependency protection.** Images and networks that a surviving container
  references are always kept.
- **Opt-out label.** Resources labeled `docker-clean.keep` are never removed.
  Any value except `false` counts.
- **Filters.** Select resources by age (`--until`), by label (`--label`), and
  exclude names that match a regex (`--exclude`).
- **Data-safe defaults.** By default, only *anonymous* volumes are removed.
  Named volumes require `--all-volumes`.
- **Robust execution.** Each Docker call has a timeout. Transient daemon errors
  are retried a limited number of times. Removals are idempotent. A lock file
  allows only one instance per daemon.
- **Automation-friendly.** Use `--json` for a machine-readable report and
  `--log-file` for a timestamped log. Exit codes are meaningful.
- **Interactive console.** The TUI shows resources in tabs. You can inspect any
  resource, pick exactly what to remove, review the plan, and watch it run.

## Requirements

- Docker CLI in `PATH` and access to a Docker daemon (local socket, `DOCKER_HOST`,
  or a Docker context).
- Bash edition: Bash 4.4 or later. `timeout` (GNU coreutils) is strongly
  recommended. Without it, Docker calls run with no time limit. `flock`
  (util-linux) is optional. Without it, the tool uses a PID-based lock instead.
- Python edition: Python 3.8 or later. It has no third-party dependencies.

## Installation

Clone the repository and link the tools you want into a directory on your
`PATH`:

```shell
git clone git@github.com:thierryg/docker-clean-ng.git
cd docker-clean-ng
sudo ln -s "$PWD/docker-clean-ng"  /usr/local/bin/docker-clean-ng
sudo ln -s "$PWD/docker-clean-tui" /usr/local/bin/docker-clean-tui
```

Each TUI loads its engine from the directory where the TUI really lives, after
symlinks are resolved:

- `docker-clean-tui` sources `docker-clean-ng`.
- `docker_clean_tui.py` imports `docker_clean_ng.py`.

Keep each pair in the same directory. Symlinks are fine. Copying only the TUI
file is not.

To use the Python edition instead:

```shell
sudo ln -s "$PWD/docker_clean_ng.py"  /usr/local/bin/docker-clean-ng
sudo ln -s "$PWD/docker_clean_tui.py" /usr/local/bin/docker-clean-tui
```

## Quick start

```shell
# Preview the default cleanup: dangling images, unused anonymous volumes,
# and unused custom networks.
docker-clean-ng --dry-run

# Run it. You are asked to confirm.
docker-clean-ng

# Remove stopped containers and dangling images older than 7 days,
# with no prompt (for cron or CI).
docker-clean-ng -c -i --until 7d --yes

# Use the same command presets as docker-clean.
docker-clean-ng run --dry-run

# Open the interactive console.
docker-clean-tui
```

## Command-line reference

```
Usage: docker-clean-ng [COMMAND] [OPTIONS]

Without any selection, removes dangling images, anonymous unused volumes and
unused custom networks. Nothing is removed before you confirm (or pass --yes).

Commands (compatible with docker-clean):
  run                    stopped containers + untagged images + volumes + networks
  stop                   like 'run', and running containers are stopped first
  images                 like 'run', plus every unused tagged image
  all                    stop + images

What to clean:
  -c, --containers       stopped containers (exited, dead, created)
  -i, --images           dangling (untagged) images
  -m, --volumes          unused anonymous volumes
  -N, --networks         unused custom networks            (alias: -net)
  -b, --build-cache      dangling build cache
  -s, --stop             stop running containers (removed too with -c)
  -t, --tagged           with images: every image not used by a container
  -d, --keep-created     never remove containers in state 'created'  (alias: --created)
      --all-volumes      with volumes: unused NAMED volumes too (data loss risk)
      --all-cache        with build cache: all of it, not only dangling

Filters and protection:
      --until DURATION   only resources older than DURATION (90m, 36h, 7d, 2w, 1d12h)
      --label KEY[=VAL]  only resources carrying this label (repeatable, AND)
      --exclude REGEX    never touch resources whose name matches (repeatable)

Execution:
  -n, --dry-run          show the plan, change nothing
  -y, --yes              do not ask for confirmation (required without a TTY)
  -I, --interactive      confirm each resource individually
  -H, --host HOST        docker daemon to talk to (sets DOCKER_HOST)
      --context NAME     docker context to use (sets DOCKER_CONTEXT)
      --timeout SEC      time limit per docker call, 0 = none (default 120)
      --stop-timeout SEC grace period before a container is killed (default 10)
      --retries N        retries on transient daemon errors (default 2)
      --no-lock          allow concurrent runs against the same daemon

Output:
  -l, --verbose          also list kept resources and why     (alias: --log)
  -q, --quiet            errors and warnings only
      --json             JSON report on stdout (logs stay on stderr)
      --log-file FILE    append a timestamped log to FILE
      --no-color         disable colors (NO_COLOR is honored too)
  -v, --version          print version
  -h, --help             this help
```

See [USAGE.md](USAGE.md) for detailed behavior, the protection rules, the JSON
report schema, the console key bindings, and a migration guide from
`docker-clean`.

## Exit codes

| Code | Meaning                                              |
|-----:|------------------------------------------------------|
| 0    | Success (including "nothing to do")                  |
| 1    | Partial failure: at least one removal failed         |
| 2    | Usage error (invalid option, missing TTY without `--yes`) |
| 3    | Docker CLI or daemon unavailable                     |
| 4    | Another instance is already running against this daemon |
| 5    | Aborted by the user at the confirmation prompt       |
| 130  | Interrupted (SIGINT/SIGTERM)                         |

## Environment variables

| Variable                    | Default | Equivalent option |
|-----------------------------|--------:|-------------------|
| `DOCKER_CLEAN_TIMEOUT`      | `120`   | `--timeout`       |
| `DOCKER_CLEAN_STOP_TIMEOUT` | `10`    | `--stop-timeout`  |
| `DOCKER_CLEAN_RETRIES`      | `2`     | `--retries`       |
| `NO_COLOR`                  | unset   | `--no-color`      |
| `DOCKER_HOST`, `DOCKER_CONTEXT` | —   | `--host`, `--context` |

Command-line options take precedence over environment variables.

## Repository layout

| Path                    | Description                                         |
|-------------------------|-----------------------------------------------------|
| `docker-clean-ng`       | Bash CLI. It also works as a library that `docker-clean-tui` sources. |
| `docker-clean-tui`      | Bash full-screen console (pure ANSI, no `dialog`/`whiptail`) |
| `docker_clean_ng.py`    | Python CLI and engine module                        |
| `docker_clean_tui.py`   | Python full-screen console (`curses`)               |
| `docker-clean`          | Original docker-clean v2.0.4 script (legacy)        |
| `dockerfiles/`, `Makefile` | Legacy container images for the original script  |
| `tests/`                | Legacy Bats test suite for the original script      |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Feature requests go in
[REQUESTS.md](REQUESTS.md) or in an issue.

## Credits and license

Based on docker-clean, © 2016 ZZROT LLC, by Sean Kilgarriff and Killian Brackey.

Released under the [MIT License](LICENSE).
