# docker-clean-ng usage guide (v3.0.0)

This guide describes how `docker-clean-ng` and `docker-clean-tui` behave. Both
editions (Bash and Python) work the same way. The examples use the Bash command
names. For the Python edition, replace `docker-clean-ng` with
`docker_clean_ng.py` and `docker-clean-tui` with `docker_clean_tui.py`.

## How a run works

Every run follows the same four steps:

1. **Preflight.** The tool checks that the Docker CLI is available and the daemon
   responds. It applies `--host` or `--context`. Then it takes the
   single-instance lock (see [Concurrency](#concurrency)).
2. **Inventory.** The tool lists containers, images, volumes, networks, and build
   cache. It decides which containers survive the run, records the images and
   networks those containers reference, and marks each resource as *selected*
   or *kept*. Kept resources carry a reason.
3. **Plan and confirmation.** The tool prints the plan: the action, the resource,
   and its size. It then asks for confirmation. `--yes` skips the prompt.
   `--interactive` asks about each resource. `--dry-run` stops at this step.
4. **Execution.** The tool runs the actions in dependency order: stop
   containers, remove containers, images, volumes, networks, then build cache.
   Each Docker call has a timeout and is retried on transient errors. A
   resource that is already gone counts as removed, so removals are
   idempotent. One failure does not abort the remaining actions.

The plan printed in step 3 is exactly the set of actions executed in step 4.

## Default behavior

```shell
docker-clean-ng
```

With no selection options, the tool removes:

- dangling (untagged) images,
- unused anonymous volumes,
- unused custom networks.

It never touches containers, tagged images, named volumes, or build cache
unless you ask for them. You are asked to confirm before anything is removed.

## Presets (compatible with docker-clean)

| Command | Equivalent flags      | Effect |
|---------|-----------------------|--------|
| `run`   | `-c -i -m -N`         | Stopped containers, untagged images, unused anonymous volumes, unused networks |
| `stop`  | `-s -c -i -m -N`      | Like `run`, but running containers are stopped and removed first |
| `images`| `-t -c -i -m -N`      | Like `run`, plus every tagged image that no surviving container uses |
| `all`   | `-s -t -c -i -m -N`   | `stop` + `images`. `-a` and `--all` are aliases. |

Unlike docker-clean, `all` and `-a` **do not restart the Docker daemon**.

You can combine presets with other flags. For example, add build cache and
protect a project:

```shell
docker-clean-ng run -b --exclude '^myproject[-_]' --dry-run
```

## Selecting what to clean

| Flag | Selects |
|------|---------|
| `-c`, `--containers` | Stopped containers: `exited`, `dead`, and `created`. |
| `-d`, `--keep-created` | Excludes containers in the `created` state from `-c`. `--created` is an alias. |
| `-s`, `--stop` | Stops running containers. Combine with `-c` to also remove them. |
| `-i`, `--images` | Dangling (untagged) images. |
| `-t`, `--tagged` | Used with images: also removes tagged images that no surviving container uses. |
| `-m`, `--volumes` | Unused **anonymous** volumes. |
| `--all-volumes` | Used with volumes: also removes unused **named** volumes. **Named volumes usually hold persistent data. Use with care.** |
| `-N`, `--networks` | Unused custom networks. Built-in networks (`bridge`, `host`, `none`) and swarm-managed networks are never removed. `-net` is an alias. |
| `-b`, `--build-cache` | Dangling build cache. |
| `--all-cache` | All build cache, not only dangling entries. Implies `-b`. |

A volume is *anonymous* if it has the `com.docker.volume.anonymous` label or
its name is a 64-character hex ID.

## Protection rules

A resource is **kept** (never removed) when any of these rules applies. Use
`--verbose` to list every kept resource with its reason.

1. **Keep label.** The resource has the `docker-clean.keep` label with any value
   except `false`. Add it at creation time:

   ```shell
   docker run --label docker-clean.keep=true ...
   docker volume create --label docker-clean.keep=true pgdata
   docker network create --label docker-clean.keep=true backend
   ```

2. **In use.** A container that survives the run references the image or
   network. A container survives if it is still running after the planned
   actions, or if it is stopped but not selected for removal.
3. **Exclude pattern.** The resource name matches one of the `--exclude`
   regular expressions. Matching is unanchored. The Bash edition uses POSIX
   extended regular expressions and the Python edition uses Python `re`
   syntax. Simple patterns such as `^prod-` behave the same in both.
4. **Too recent.** `--until` is set and the resource is newer than the given
   duration.
5. **Label filter.** `--label` is set and the resource does not carry every
   requested label. Several `--label` options combine with AND.
6. **Self-protection.** When the tool runs inside a container, it never stops or
   removes that container.

## Filters

```shell
# Only resources older than 36 hours
docker-clean-ng run --until 36h

# Only resources from one Compose project
docker-clean-ng -c -N --label com.docker.compose.project=demo

# Never touch anything whose name starts with "prod-" or contains "registry"
docker-clean-ng all --exclude '^prod-' --exclude registry
```

The duration syntax is an integer followed by an optional unit: `s` (seconds,
the default), `m`, `h`, `d`, or `w`. Units can be combined, as in `1d12h`.

## Confirmation modes

| Mode | Behavior |
|------|----------|
| default | Prints the plan, then asks a single yes/no question. Requires a TTY. |
| `-y`, `--yes` | No prompt. **Required** when stdin is not a terminal (cron, CI, pipes). |
| `-I`, `--interactive` | Asks about each resource: `[y]es / [n]o / [a]ll remaining / [q]uit`. |
| `-n`, `--dry-run` | Prints the plan and exits without changing anything. |

If there is no TTY and neither `--yes` nor `--dry-run` is set, the tool exits
with code 2 and removes nothing.

## Remote daemons

```shell
docker-clean-ng -H ssh://admin@build01 run --dry-run
docker-clean-ng -H tcp://10.0.0.5:2376 -c --yes
docker-clean-ng --context staging images
```

`--host` sets `DOCKER_HOST` and `--context` sets `DOCKER_CONTEXT` for every
Docker call in the run.

## Timeouts and retries

| Option | Default | Description |
|--------|--------:|-------------|
| `--timeout SEC` | 120 | Maximum duration of each Docker call. `0` disables the limit. |
| `--stop-timeout SEC` | 10 | Grace period given to `docker stop` before the container is killed. |
| `--retries N` | 2 | Number of retries on transient daemon errors: call timeout, connection reset, I/O timeout, unexpected EOF, daemon unreachable, or an operation already in progress. |

You can also set the defaults with `DOCKER_CLEAN_TIMEOUT`,
`DOCKER_CLEAN_STOP_TIMEOUT`, and `DOCKER_CLEAN_RETRIES`.

## Concurrency

Only one instance can run against a given daemon at a time. The lock file is
named `docker-clean-<uid>-<daemon-key>.lock` and is created in the first
writable directory among `/run/lock`, `$XDG_RUNTIME_DIR`, and `$TMPDIR` (or
`/tmp`). The tool uses `flock` when it is available and falls back to a PID
file otherwise. A second instance exits with code 4. Use `--no-lock` to turn
this check off.

## Output and logging

| Option | Effect |
|--------|--------|
| default | Plan, progress, and summary, in color when stdout is a terminal. |
| `-l`, `--verbose` | Also lists kept resources and the reason for each. `--log` is an alias. |
| `-q`, `--quiet` | Prints only warnings and errors. |
| `--no-color` | Disables ANSI colors. The `NO_COLOR` environment variable has the same effect. |
| `--log-file FILE` | Appends a timestamped log to `FILE`. |
| `--json` | Writes a JSON report to stdout. Human-readable messages go to stderr. |

Log file lines use this format:

```
2026-12-05T21:30:12+0100 [INFO ] [48213] removed container 3f2a9c1b7e0d (web-old)
```

### JSON report

```json
{
  "tool": "docker-clean-ng",
  "version": "3.0.0",
  "host": "default",
  "docker": "27.3.1",
  "dry_run": false,
  "items": [
    {
      "kind": "container",
      "id": "3f2a9c1b7e0d",
      "name": "web-old",
      "info": "exited · nginx:alpine",
      "action": "remove",
      "size": 1093,
      "created": 1764950000,
      "result": "removed",
      "reason": ""
    }
  ],
  "summary": {
    "selected": 4, "removed": 4, "failed": 0, "skipped": 0, "kept": 12,
    "reclaimed_bytes": 734003200, "duration_s": 3, "interrupted": false
  }
}
```

- `kind` is one of `container`, `image`, `volume`, `network`, `cache`.
- `result` is one of `removed`, `planned` (dry run), `failed`, `skipped`,
  `kept`, or `unselected`.
- `reason` holds the protection reason for kept items and the error message
  for failed items.

Example: alert when a cleanup partly fails.

```shell
docker-clean-ng run --yes --json | jq -e '.summary.failed == 0' >/dev/null \
  || echo "docker-clean-ng: some removals failed" >&2
```

## Scheduling

Example crontab entry. It cleans each night and keeps anything newer than
three days:

```cron
30 3 * * *  /usr/local/bin/docker-clean-ng run -b --until 3d --yes --quiet --log-file /var/log/docker-clean-ng.log
```

## Interactive console (TUI)

```shell
docker-clean-tui [--host HOST] [--context NAME] [--until DURATION]
                 [--label KEY[=VAL]] [--exclude REGEX] [--dry-run]
                 [--timeout SEC] [--stop-timeout SEC] [--retries N]
                 [--log-file FILE] [--no-lock] [--no-color]
```

The console shows one tab for each resource type: Containers, Images, Volumes,
Networks, and Build cache. It applies the same protection rules as the CLI.
Protected rows are marked ` - ` and cannot be selected. The STATUS column gives
the reason. Named volumes are listed but never preselected. After each run, the
console rescans the daemon. Images and networks freed by removed containers
then become selectable.

The Bash console needs only Bash and ANSI escape sequences. The Python console
uses `curses` and runs removals in a worker thread, so the screen stays
responsive and you can stop a run cleanly.

### Key bindings

| Keys | Action |
|------|--------|
| `Up`/`Down`, `k`/`j` | Move the cursor |
| `PgUp`/`PgDn`, `Home`/`End` | Jump |
| `Tab`, `Shift-Tab`, `Left`/`Right`, `1`–`5` | Switch tabs |
| `Space` | Select or unselect the current row |
| `a` / `n` / `i` | Select all / none / invert in the current tab |
| `A` / `N` | Select all / none across every tab |
| `Enter`, `d` | Details: digest, then raw `docker inspect` output |
| `/` | Filter rows by text (`Esc` clears the filter) |
| `s` / `S` | Change the sort key (default, name, size, age) / reverse the order |
| `p` | Show or hide protected resources |
| `r` | Rescan the daemon |
| `c`, `x` | Clean the selection (a summary asks for confirmation) |
| `o` | Options: dry run, grace period, retries, age filter, and more |
| `l` | Session log |
| `?`, `h` | Help |
| `q` | Quit |

## Migrating from docker-clean

| docker-clean (v2.x)    | docker-clean-ng | Notes |
|------------------------|-----------------|-------|
| `docker-clean` (no args) | `docker-clean-ng` | Containers are no longer included by default. Use `run` for the old v2 default. |
| `run`, `stop`, `images`, `all` | same | `all` does not restart the daemon. |
| `-s`, `--stop`         | same | |
| `-c`, `--containers`   | same | |
| `-i`, `--images`       | same | Dangling images only. Add `-t` for tagged images. |
| `-t`, `--tagged`       | same | Images used by a surviving container are kept. |
| `-net`, `--networks`   | `-N`, `--networks` | `-net` is still accepted. |
| `-d`, `--created`      | `-d`, `--keep-created` | `--created` is still accepted. |
| `-n`, `--dry-run`      | same | The plan shown is exactly what runs. |
| `-l`, `--log`          | `-l`, `--verbose` | `--log` is still accepted. Use `--log-file` to log to a file. |
| `-H`, `--host`         | same | `--context` is also available. |
| `-a`, `--all`          | same as `all` | No daemon restart. |
| `-r`, `--restart`      | removed | Restart the daemon with your service manager, for example `sudo systemctl restart docker`. |
| (volumes always cleaned) | `-m`, `--volumes` | Only anonymous volumes. Named volumes require `--all-volumes`. |
| —                      | `-y`, `-I`, `--json`, `--until`, `--label`, `--exclude`, `-b` | New in docker-clean-ng. |

Scripts that ran docker-clean without a TTY must now pass `--yes`.

## Reporting issues

Open an issue and include the output of `docker-clean-ng --version`, the exact
command line, and the output of the same command run with
`--verbose --dry-run`.
