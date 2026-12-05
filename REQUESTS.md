# Feature requests

Use this file to suggest new features. You can also open an issue. This file
collects requests in one place and serves as a lightweight roadmap.

## Template

```
### <Feature name>
Status:      proposed | accepted | in progress | done
Description: what the feature does and why it is useful
Flags:       proposed command-line flags, if any
Example:     docker-clean-ng --example
```

Include as much detail as you can, such as the Docker commands you expect the
feature to run.

## Completed

### Dry run
Status:      done (docker-clean v2.0.0)
Description: list what would be removed without removing anything.
Flags:       `-n`, `--dry-run`

### Network cleanup
Status:      done (docker-clean v2.0.0)
Description: remove unused networks.
Flags:       `-N`, `--networks` (`-net`)

### Safe-by-default rewrite
Status:      done (docker-clean-ng v3.0.0)
Description: inventory-first plan, mandatory confirmation, dependency
             protection, `docker-clean.keep` label, age/label/regex filters,
             timeouts, retries, lock file, JSON report, interactive console.
Flags:       `--yes`, `--interactive`, `--until`, `--label`, `--exclude`,
             `--json`, `--log-file`, `-b`, `--all-volumes`, `--all-cache`

## Open requests

<!-- Add new requests below this line. -->
