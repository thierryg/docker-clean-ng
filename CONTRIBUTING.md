# Contributing to docker-clean-ng

Contributions of all kinds are welcome: bug reports, documentation fixes, and new
features.

## Ground rules

- **Keep the two editions in sync.** The Bash edition (`docker-clean-ng`,
  `docker-clean-tui`) and the Python edition (`docker_clean_ng.py`,
  `docker_clean_tui.py`) must expose the same options, protection rules, exit
  codes, JSON report, and log format. A change to one edition must be ported to
  the other in the same pull request, unless the change is specific to one
  implementation.
- **Safety first.** A change must never allow the tool to remove a resource
  that a surviving container references, that has the `docker-clean.keep`
  label, or that an `--exclude` pattern matches. It must also never remove
  anything without confirmation. Any change to the protection logic needs a
  clear justification in the pull request.
- **No new runtime dependencies.** The Bash edition relies only on Bash 4.4+
  and the coreutils/util-linux tools it already uses. The Python edition uses
  the standard library only and must run on Python 3.8+.
- **Update the documentation.** Update `README.md` and `USAGE.md` whenever you
  change user-visible behavior. Write the documentation in US English.

## Workflow

1. Fork the repository.
2. Create a feature branch: `git checkout -b feature/my-change`.
3. Make your changes and run the checks below.
4. Commit with a descriptive message: `git commit -m "Add --foo option"`.
5. Push the branch: `git push origin feature/my-change`.
6. Open a pull request against `main` and fill out the template.

## Checks

### Bash

All shell scripts must pass [ShellCheck](https://github.com/koalaman/shellcheck)
with no warnings:

```shell
shellcheck docker-clean-ng docker-clean-tui
bash -n docker-clean-ng docker-clean-tui
```

Indent with tabs, as defined in `.editorconfig`.

### Python

The Python edition must compile and pass a linter with no warnings:

```shell
python3 -m py_compile docker_clean_ng.py docker_clean_tui.py
python3 -m pyflakes docker_clean_ng.py docker_clean_tui.py   # or ruff check .
```

Follow PEP 8 and keep type hints on public functions.

### Behavior

Test your change against a real daemon with `--dry-run` before running it for
real. **Use a disposable environment**, such as a VM, a throwaway Docker
context, or Docker-in-Docker. A real run removes resources.

Compare the editions on the same daemon. The plans must be identical:

```shell
./docker-clean-ng    run --dry-run --json > /tmp/bash.json
./docker_clean_ng.py run --dry-run --json > /tmp/python.json
diff <(jq -S '.items' /tmp/bash.json) <(jq -S '.items' /tmp/python.json)
```

`tests/playground.sh` creates a set of sample containers, images, volumes, and
networks to test against.

## Legacy code

`docker-clean`, `tests/docker-clean.bats`, `dockerfiles/`, `Makefile`, and
`.travis.yml` belong to the original docker-clean v2.0.4. They are kept for
reference and are not actively developed. **Warning:** the Bats suite removes
every container and image on the daemon it runs against.

## Credits

docker-clean-ng is based on docker-clean by Sean Kilgarriff and Killian Brackey (ZZROT Design).
