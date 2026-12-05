#!/usr/bin/env python3
"""docker_clean_ng — hardened Docker housekeeping (Python edition).

A defensive rewrite of docker-clean, standard library only (Python >= 3.8):

* inventory first, act second: the plan shown is exactly what is executed
* nothing is removed without --yes, an interactive confirmation or --dry-run
* resources still referenced by a surviving container are never touched
* opt-out label (docker-clean.keep), regex excludes, label and age filters
* per-call timeouts, bounded retries, idempotent removals, single-instance lock
* machine-readable output (--json), log file, meaningful exit codes

The module is also the engine of docker_clean_tui.py (Options / Docker / Cleaner).

Exit codes: 0 ok · 1 some removals failed · 2 usage · 3 docker unavailable
            4 another instance is running · 5 aborted by user · 130 interrupted
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set

__version__ = "3.0.0"

KEEP_LABEL = "docker-clean.keep"
ANON_LABEL = "com.docker.volume.anonymous"
KINDS = ("container", "image", "volume", "network", "cache")
KIND_TITLE = {
    "container": "Containers",
    "image": "Images",
    "volume": "Volumes",
    "network": "Networks",
    "cache": "Build cache",
}
E_OK, E_PARTIAL, E_USAGE, E_DOCKER, E_LOCKED, E_ABORT, E_INT = 0, 1, 2, 3, 4, 5, 130

log = logging.getLogger("docker-clean")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
_DURATION_RE = re.compile(r"(\d+)([smhdw]?)")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?"
)
_SIZE_RE = re.compile(r"^\s*([0-9.]+)\s*([A-Za-z]*)")


def parse_duration(text: str) -> int:
    """'1d12h' -> seconds. Raises ValueError when malformed."""
    if not re.fullmatch(r"(\d+[smhdw]?)+", text or ""):
        raise ValueError(f"invalid duration '{text}' (examples: 90m, 36h, 7d, 1d12h)")
    return sum(int(n) * _UNIT_SECONDS[u] for n, u in _DURATION_RE.findall(text))


def parse_ts(text: Optional[str]) -> float:
    """RFC 3339 timestamp (nanoseconds tolerated) -> epoch seconds, 0.0 = unknown."""
    m = _TS_RE.match(text or "")
    if not m:
        return 0.0
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    if year < 1971:
        return 0.0
    tz = timezone.utc
    off = m.group(8)
    if off and off != "Z":
        sign = -1 if off[0] == "-" else 1
        digits = off[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=tz).timestamp()
    except (ValueError, OverflowError):
        return 0.0


def parse_size(text: str) -> int:
    """'1.2GB' / '34MiB' -> bytes, 0 when unparseable."""
    m = _SIZE_RE.match(text or "")
    if not m:
        return 0
    try:
        value = float(m.group(1))
    except ValueError:
        return 0
    unit = m.group(2).upper()
    base = 1024 if unit.endswith("IB") else 1000
    power = {"K": 1, "M": 2, "G": 3, "T": 4}.get(unit[:1], 0)
    return int(value * base**power)


def human_size(n: int) -> str:
    if n <= 0:
        return "-"
    value = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{int(value)}B" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1000
    return "-"


def human_age(epoch: float, now: Optional[float] = None) -> str:
    if epoch <= 0:
        return "-"
    s = max(0, int((now or time.time()) - epoch))
    if s < 3600:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s // 3600}h"
    if s < 7776000:
        return f"{s // 86400}d"
    if s < 63072000:
        return f"{s // 604800}w"
    return f"{s // 31536000}y"


def short_id(ident: str) -> str:
    return ident[7:19] if ident.startswith("sha256:") else ident[:12]


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------
@dataclass
class Options:
    containers: bool = False
    images: bool = False
    volumes: bool = False
    networks: bool = False
    cache: bool = False
    stop: bool = False
    tagged: bool = False
    keep_created: bool = False
    all_volumes: bool = False
    all_cache: bool = False
    until: int = 0
    until_raw: str = ""
    labels: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)
    dry_run: bool = False
    stop_timeout: int = 10
    rm_anonymous_volumes: bool = True
    pin_containers: bool = False  # TUI: every container is considered surviving

    def exclude_patterns(self) -> List["re.Pattern[str]"]:
        return [re.compile(p) for p in self.exclude]


@dataclass
class Item:
    kind: str
    id: str
    name: str
    info: str = ""
    size: int = 0
    created: float = 0.0
    keep: str = ""  # non-empty = protected, with the reason
    action: str = "rm"
    tags: List[str] = field(default_factory=list)
    selected: bool = False
    result: str = ""  # "", ok, failed, skipped, planned
    error: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def label(self) -> str:
        return f"{self.kind} {self.name} ({short_id(self.id)})"


class DockerError(Exception):
    def __init__(self, message: str, returncode: int = 1):
        super().__init__(message)
        self.returncode = returncode


class Docker:
    """Thin, defensive wrapper around the docker CLI."""

    TRANSIENT = (
        "is already in progress",
        "connection re",
        "i/o timeout",
        "unexpected EOF",
        "Cannot connect",
    )
    GONE = ("No such", "no such", "not found")

    def __init__(self, timeout: int = 120, retries: int = 2):
        self.timeout = timeout
        self.retries = retries
        self.binary = shutil.which("docker")
        self.server_version = ""
        self.stop_event = threading.Event()

    def _exec(self, args: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        if not self.binary:
            raise DockerError("docker CLI not found in PATH", 127)
        try:
            return subprocess.run(
                [self.binary, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                errors="replace",
                timeout=self.timeout or None,
                start_new_session=True,  # a Ctrl-C must not kill a removal half-way
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise DockerError(f"timed out after {self.timeout}s", 124) from None
        except OSError as exc:
            raise DockerError(str(exc), 126) from None

    @staticmethod
    def _last_line(text: str) -> str:
        lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
        return lines[-1].strip() if lines else "unknown error"

    def query(self, *args: str) -> str:
        """Read-only call. Raises DockerError on failure."""
        proc = self._exec(args)
        if proc.returncode != 0:
            raise DockerError(self._last_line(proc.stderr), proc.returncode)
        return proc.stdout

    def lines(self, *args: str) -> List[str]:
        return [ln for ln in self.query(*args).splitlines() if ln.strip()]

    def inspect(self, kind: str, ids: Sequence[str]) -> List[dict]:
        """Batched inspect, tolerant of objects vanishing between list and inspect."""
        out: List[dict] = []
        ids = list(ids)
        for start in range(0, len(ids), 200):
            chunk = ids[start : start + 200]
            proc = self._exec([kind, "inspect", *chunk])
            try:
                data = json.loads(proc.stdout or "[]")
            except ValueError:
                raise DockerError(f"{kind} inspect: {self._last_line(proc.stderr)}") from None
            if not data and proc.returncode != 0 and len(chunk) == len(ids):
                log.debug("%s inspect: %s", kind, self._last_line(proc.stderr))
            out.extend(d for d in data if isinstance(d, dict))
        return out

    def mutate(self, *args: str) -> str:
        """Mutating call: bounded retries on transient errors, 'already gone' is success."""
        attempt = 0
        while True:
            try:
                proc = self._exec(args)
                rc, text = proc.returncode, (proc.stderr or "") + (proc.stdout or "")
                if rc == 0:
                    return proc.stdout
                err = self._last_line(proc.stderr or proc.stdout)
            except DockerError as exc:
                rc, text, err = exc.returncode, str(exc), str(exc)
                if rc in (126, 127):
                    raise
            if any(marker in text for marker in self.GONE):
                log.debug("docker %s: already gone", " ".join(args))
                return ""
            transient = rc == 124 or any(marker in text for marker in self.TRANSIENT)
            if transient and attempt < self.retries and not self.stop_event.is_set():
                attempt += 1
                log.warning("docker %s: %s — retry %d/%d", " ".join(args[:2]), err, attempt, self.retries)
                self.stop_event.wait(attempt)
                continue
            raise DockerError(err, rc)

    def preflight(self) -> None:
        version = self.query("version", "--format", "{{.Server.Version}}").strip()
        if not version:
            raise DockerError("the Docker daemon did not report a version")
        self.server_version = version


def detect_self_container() -> str:
    """ID (or prefix) of the container we run in, '' on a plain host."""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            m = re.search(r"/docker/containers/([0-9a-f]{64})", fh.read())
            if m:
                return m.group(1)
    except OSError:
        pass
    host = os.environ.get("HOSTNAME", "")
    if os.path.exists("/.dockerenv") and re.fullmatch(r"[0-9a-f]{12}", host):
        return host
    return ""


class InstanceLock:
    """One cleaner per daemon: advisory flock, released by the kernel on exit."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.fd: Optional[int] = None
        self.path = ""

    def acquire(self) -> None:
        if not self.enabled or self.fd is not None:
            return
        try:
            import fcntl
        except ImportError:  # non-POSIX platform
            return
        key = zlib.crc32(
            f"{os.environ.get('DOCKER_HOST', '')}|{os.environ.get('DOCKER_CONTEXT', '')}".encode()
        )
        candidates = ["/run/lock", os.environ.get("XDG_RUNTIME_DIR", ""), tempfile.gettempdir()]
        directory = next((d for d in candidates if d and os.access(d, os.W_OK)), tempfile.gettempdir())
        self.path = os.path.join(directory, f"docker-clean-{os.getuid()}-{key}.lock")
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            log.warning("cannot open lock file %s (%s) — continuing without lock", self.path, exc)
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise DockerError(
                f"another docker-clean is already running against this daemon ({self.path})", E_LOCKED
            ) from None
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# --------------------------------------------------------------------------
# engine
# --------------------------------------------------------------------------
ProgressCb = Callable[[Item, str, int, int], None]


class Cleaner:
    def __init__(self, docker: Docker, opts: Options):
        self.docker = docker
        self.opts = opts
        self.items: List[Item] = []
        self.collect_errors: List[str] = []
        self.now = time.time()
        self.self_id = detect_self_container()
        self._used_images: Set[str] = set()
        self._used_nets: Set[str] = set()
        self._exclude: List["re.Pattern[str]"] = []

    # -- policy -------------------------------------------------------------
    @staticmethod
    def _has_keep_label(labels: Optional[dict]) -> bool:
        return bool(labels) and KEEP_LABEL in labels and str(labels[KEEP_LABEL]).lower() != "false"

    def _policy_keep(self, names: Iterable[str], created: float, labels: Optional[dict]) -> str:
        if self._has_keep_label(labels):
            return f"label {KEEP_LABEL}"
        for pattern in self._exclude:
            if any(pattern.search(n) for n in names):
                return f"excluded by --exclude {pattern.pattern}"
        if self.opts.until > 0:
            if created <= 0:
                return "age unknown (--until)"
            if self.now - created < self.opts.until:
                return f"newer than {self.opts.until_raw}"
        return ""

    def _has_labels(self, labels: Optional[dict]) -> bool:
        labels = labels or {}
        for wanted in self.opts.labels:
            key, sep, value = wanted.partition("=")
            if key not in labels or (sep and str(labels[key]) != value):
                return False
        return True

    def _label_filters(self) -> List[str]:
        out: List[str] = []
        for wanted in self.opts.labels:
            out += ["--filter", f"label={wanted}"]
        return out

    # -- collectors ---------------------------------------------------------
    def _collect_containers(self) -> None:
        o = self.opts
        ids = self.docker.lines("container", "ls", "-aq", "--no-trunc")
        for c in self.docker.inspect("container", ids):
            cid = c.get("Id", "")
            if not cid:
                continue
            cfg = c.get("Config") or {}
            status = (c.get("State") or {}).get("Status", "unknown")
            labels = cfg.get("Labels") or {}
            name = (c.get("Name") or cid[:12]).lstrip("/")
            created = parse_ts(c.get("Created"))
            action = ""
            if status in ("running", "paused", "restarting"):
                if o.stop:
                    action = "stop+rm" if o.containers else "stop"
            elif status == "created":
                if o.containers and not o.keep_created:
                    action = "rm"
            elif status in ("exited", "dead"):
                if o.containers:
                    action = "rm"
            if action and not self._has_labels(labels):
                action = ""
            keep = ""
            if action:
                if self.self_id and cid.startswith(self.self_id):
                    keep = "container running docker-clean"
                else:
                    keep = self._policy_keep([name], created, labels)
                self.items.append(
                    Item("container", cid, name, f"{status} · {cfg.get('Image', '?')}", 0, created,
                         keep, action, raw=c)
                )
            # Whatever survives this run pins its image and its networks.
            if not action or keep or action == "stop" or o.pin_containers:
                self._used_images.add(c.get("Image", ""))
                nets = (c.get("NetworkSettings") or {}).get("Networks") or {}
                for net_name, net in nets.items():
                    self._used_nets.add(net_name)
                    if isinstance(net, dict) and net.get("NetworkID"):
                        self._used_nets.add(net["NetworkID"])

    def _collect_images(self) -> None:
        args = ["image", "ls", "-q", "--no-trunc"]
        if not self.opts.tagged:
            args += ["--filter", "dangling=true"]
        ids = list(dict.fromkeys(self.docker.lines(*args, *self._label_filters())))
        for img in self.docker.inspect("image", ids):
            iid = img.get("Id", "")
            if not iid:
                continue
            tags = [t for t in (img.get("RepoTags") or []) if t]
            labels = (img.get("Config") or {}).get("Labels") or {}
            created = parse_ts(img.get("Created"))
            if tags:
                name = tags[0]
                info = "tagged" if len(tags) == 1 else f"tagged ({len(tags)} tags)"
            else:
                name, info = "<none>", "untagged"
            if iid in self._used_images:
                keep = "in use by a container"
            else:
                keep = self._policy_keep(tags or [iid], created, labels)
            self.items.append(
                Item("image", iid, name, info, int(img.get("Size") or 0), created, keep, "rm", tags, raw=img)
            )

    def _collect_volumes(self) -> None:
        names = self.docker.lines("volume", "ls", "-q", "--filter", "dangling=true", *self._label_filters())
        for vol in self.docker.inspect("volume", names):
            name = vol.get("Name", "")
            if not name:
                continue
            labels = vol.get("Labels") or {}
            anonymous = ANON_LABEL in labels or bool(re.fullmatch(r"[0-9a-f]{64}", name))
            created = parse_ts(vol.get("CreatedAt"))
            info = f"{'anonymous' if anonymous else 'named'} · {vol.get('Driver', '?')}"
            if not anonymous and not self.opts.all_volumes:
                keep = "named volume (needs --all-volumes)"
            else:
                keep = self._policy_keep([name], created, labels)
            self.items.append(Item("volume", name, name, info, 0, created, keep, "rm", raw=vol))

    def _collect_networks(self) -> None:
        ids = self.docker.lines(
            "network", "ls", "-q", "--no-trunc", "--filter", "type=custom", *self._label_filters()
        )
        for net in self.docker.inspect("network", ids):
            nid, name = net.get("Id", ""), net.get("Name", "")
            if not nid:
                continue
            attached = len(net.get("Containers") or {})
            scope = net.get("Scope", "local")
            created = parse_ts(net.get("Created"))
            if attached:
                keep = f"{attached} container(s) attached"
            elif nid in self._used_nets or name in self._used_nets:
                keep = "referenced by a container"
            elif scope == "swarm" or net.get("Ingress") or name == "docker_gwbridge":
                keep = "swarm-managed network"
            else:
                keep = self._policy_keep([name], created, net.get("Labels"))
            self.items.append(
                Item("network", nid, name, f"{net.get('Driver', '?')} · {scope}", 0, created, keep, "rm", raw=net)
            )

    def _collect_cache(self) -> None:
        if self.opts.labels:
            log.warning("build cache cannot be filtered by label — skipped")
            return
        info = "all build cache" if self.opts.all_cache else "dangling build cache"
        self.items.append(Item("cache", "build-cache", "build cache", info, 0, 0.0, "", "prune"))

    def collect(self) -> List[Item]:
        """Rebuild the inventory. Items without a keep reason come back selected."""
        o = self.opts
        self.items, self.collect_errors = [], []
        self._used_images, self._used_nets = set(), set()
        self._exclude = o.exclude_patterns()
        self.now = time.time()
        containers_ok = True
        # Containers are always scanned: they decide which images/networks are in use.
        try:
            self._collect_containers()
        except DockerError as exc:
            containers_ok = False
            self.collect_errors.append(f"containers: {exc}")
            log.error("container scan failed (%s): images and networks are skipped for safety", exc)
        steps = [
            (o.images and containers_ok, "images", self._collect_images),
            (o.volumes, "volumes", self._collect_volumes),
            (o.networks and containers_ok, "networks", self._collect_networks),
            (o.cache, "build cache", self._collect_cache),
        ]
        for enabled, title, func in steps:
            if not enabled:
                continue
            try:
                func()
            except DockerError as exc:
                self.collect_errors.append(f"{title}: {exc}")
                log.error("%s scan failed: %s", title, exc)
        for item in self.items:
            item.selected = not item.keep
        return self.items

    # -- execution ----------------------------------------------------------
    def _remove_image(self, item: Item) -> None:
        if item.tags:
            errors = []
            for tag in item.tags:
                try:
                    self.docker.mutate("image", "rm", tag)
                except DockerError as exc:
                    errors.append(str(exc))
            if errors:
                raise DockerError(errors[-1])
            return
        try:
            self.docker.mutate("image", "rm", item.id)
        except DockerError as exc:
            # Untagged image pulled by digest from several repositories: nothing uses it.
            if "must be forced" in str(exc) and "multiple repositories" in str(exc):
                self.docker.mutate("image", "rm", "-f", item.id)
            else:
                raise

    def execute_item(self, item: Item) -> bool:
        o = self.opts
        if o.dry_run:
            item.result = "planned"
            log.info("dry-run: would %s %s", item.action, item.label)
            return True
        verb = "removed"
        try:
            if item.kind == "container":
                if item.action.startswith("stop"):
                    self.docker.mutate("container", "stop", "-t", str(o.stop_timeout), item.id)
                    verb = "stopped"
                if item.action.endswith("rm"):
                    extra = ["-v"] if o.rm_anonymous_volumes else []
                    self.docker.mutate("container", "rm", *extra, item.id)
                    verb = "removed"
            elif item.kind == "image":
                self._remove_image(item)
            elif item.kind == "volume":
                self.docker.mutate("volume", "rm", item.id)
            elif item.kind == "network":
                self.docker.mutate("network", "rm", item.id)
            elif item.kind == "cache":
                args = ["builder", "prune", "-f"]
                if o.all_cache:
                    args.append("-a")
                if o.until > 0:
                    args += ["--filter", f"until={o.until}s"]
                out = self.docker.mutate(*args)
                totals = [ln for ln in out.splitlines() if ln.lower().startswith("total")]
                if totals:
                    item.size = parse_size(totals[-1].split()[-1])
                verb = "pruned"
        except DockerError as exc:
            item.result, item.error = "failed", str(exc)
            log.error("failed: %s — %s", item.label, exc)
            return False
        item.result, item.error = "ok", ""
        log.info("%s %s", verb, item.label)
        return True

    def execute(self, progress: Optional[ProgressCb] = None) -> None:
        """Act on every selected item, in dependency order (collection order)."""
        todo = [it for it in self.items if it.selected and not it.keep]
        total, stop = len(todo), self.docker.stop_event
        for done, item in enumerate(todo):
            if stop.is_set():
                item.result = "skipped"
                continue
            if progress:
                progress(item, "start", done, total)
            self.execute_item(item)
            if progress:
                progress(item, "done", done + 1, total)
        # Second chance: parent images blocked by children removed later in the pass.
        for item in todo:
            if stop.is_set():
                break
            if item.kind == "image" and item.result == "failed" and "dependent child" in item.error:
                self.execute_item(item)
                if progress:
                    progress(item, "done", total, total)

    def summary(self) -> Dict[str, int]:
        s = dict(selected=0, removed=0, failed=0, skipped=0, planned=0, kept=0, reclaimed_bytes=0, selected_bytes=0)
        for it in self.items:
            if it.keep:
                s["kept"] += 1
                continue
            if not it.selected:
                continue
            s["selected"] += 1
            s["selected_bytes"] += it.size
            if it.result == "ok":
                s["removed"] += 1
                s["reclaimed_bytes"] += it.size
            elif it.result in ("failed", "skipped", "planned"):
                s[it.result] += 1
        return s


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
class _Formatter(logging.Formatter):
    COLORS = {logging.WARNING: "\033[33m", logging.ERROR: "\033[31m", logging.DEBUG: "\033[2m"}

    def __init__(self, color: bool):
        super().__init__()
        self.color = color

    def format(self, record: logging.LogRecord) -> str:
        level = {"WARNING": "WARN"}.get(record.levelname, record.levelname)
        text = f"{level:<5} {record.getMessage()}"
        if self.color and record.levelno in self.COLORS:
            text = f"{self.COLORS[record.levelno]}{level:<5}\033[0m {record.getMessage()}"
        return text


def setup_logging(verbose: bool, quiet: bool, log_file: str, color: bool, console: bool = True) -> None:
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    log.propagate = False
    if console:
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO)
        handler.setFormatter(_Formatter(color))
        log.addHandler(handler)
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)-5s] [%(process)d] %(message)s", "%Y-%m-%dT%H:%M:%S%z")
        )
        log.addHandler(fh)


def use_color(no_color: bool, stream=sys.stderr) -> bool:
    return (
        not no_color
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM", "dumb") != "dumb"
        and stream.isatty()
    )


def _non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return value


def _regex(text: str) -> str:
    try:
        re.compile(text)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"invalid regular expression: {exc}") from None
    return text


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def add_common_arguments(p: argparse.ArgumentParser) -> None:
    """Options shared by the CLI and the TUI."""
    g = p.add_argument_group("filters and protection")
    g.add_argument("--until", metavar="DURATION", default="",
                   help="only resources older than DURATION (90m, 36h, 7d, 2w, 1d12h)")
    g.add_argument("--label", metavar="KEY[=VAL]", action="append", default=[],
                   help="only resources carrying this label (repeatable, AND)")
    g.add_argument("--exclude", metavar="REGEX", action="append", default=[], type=_regex,
                   help="never touch resources whose name matches (repeatable)")
    g = p.add_argument_group("execution")
    g.add_argument("-n", "--dry-run", action="store_true", help="show the plan, change nothing")
    g.add_argument("-H", "--host", metavar="HOST", help="docker daemon to talk to (sets DOCKER_HOST)")
    g.add_argument("--context", metavar="NAME", help="docker context to use (sets DOCKER_CONTEXT)")
    g.add_argument("--timeout", metavar="SEC", type=_non_negative,
                   default=_env_int("DOCKER_CLEAN_TIMEOUT", 120),
                   help="time limit per docker call, 0 = none (default %(default)s)")
    g.add_argument("--stop-timeout", metavar="SEC", type=_non_negative,
                   default=_env_int("DOCKER_CLEAN_STOP_TIMEOUT", 10),
                   help="grace period before a container is killed (default %(default)s)")
    g.add_argument("--retries", metavar="N", type=_non_negative,
                   default=_env_int("DOCKER_CLEAN_RETRIES", 2),
                   help="retries on transient daemon errors (default %(default)s)")
    g.add_argument("--no-lock", action="store_true", help="allow concurrent runs against the same daemon")
    g.add_argument("--log-file", metavar="FILE", default="", help="append a timestamped log to FILE")
    g.add_argument("--no-color", action="store_true", help="disable colours (NO_COLOR is honoured too)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="docker_clean_ng.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            f"docker_clean_ng {__version__} — hardened Docker housekeeping\n\n"
            "Without any selection, removes dangling images, anonymous unused volumes and\n"
            "unused custom networks. Nothing is removed before you confirm (or pass --yes)."
        ),
        epilog=(
            "commands (compatible with docker-clean):\n"
            "  run      stopped containers + untagged images + volumes + networks\n"
            "  stop     like 'run', and running containers are stopped first\n"
            "  images   like 'run', plus every unused tagged image\n"
            "  all      stop + images\n\n"
            f"Resources labelled '{KEEP_LABEL}' (any value but \"false\") are always kept.\n"
            "Images and networks referenced by a surviving container are always kept.\n\n"
            "exit codes: 0 ok, 1 partial failure, 2 usage, 3 docker unavailable,\n"
            "            4 already running, 5 aborted, 130 interrupted."
        ),
    )
    p.add_argument("command", nargs="?", choices=("run", "stop", "images", "all"), help="preset (see below)")
    g = p.add_argument_group("what to clean")
    g.add_argument("-c", "--containers", action="store_true", help="stopped containers (exited, dead, created)")
    g.add_argument("-i", "--images", action="store_true", help="dangling (untagged) images")
    g.add_argument("-m", "--volumes", action="store_true", help="unused anonymous volumes")
    g.add_argument("-N", "--networks", "-net", action="store_true", help="unused custom networks")
    g.add_argument("-b", "--build-cache", action="store_true", help="dangling build cache")
    g.add_argument("-s", "--stop", action="store_true", help="stop running containers (removed too with -c)")
    g.add_argument("-t", "--tagged", action="store_true", help="with images: every image not used by a container")
    g.add_argument("-d", "--keep-created", "--created", action="store_true",
                   help="never remove containers in state 'created'")
    g.add_argument("--all-volumes", action="store_true", help="unused NAMED volumes too (data loss risk)")
    g.add_argument("--all-cache", action="store_true", help="all build cache, not only dangling")
    g.add_argument("-a", "--all", action="store_true", dest="all_preset", help="same as the 'all' command")
    add_common_arguments(p)
    g = p.add_argument_group("confirmation and output")
    g.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation (required without a TTY)")
    g.add_argument("-I", "--interactive", action="store_true", help="confirm each resource individually")
    g.add_argument("-l", "--verbose", "--log", action="store_true", help="also list kept resources and why")
    g.add_argument("-q", "--quiet", action="store_true", help="errors and warnings only")
    g.add_argument("--json", action="store_true", help="JSON report on stdout (logs stay on stderr)")
    g.add_argument("-v", "-V", "--version", action="version", version=__version__)
    return p


def options_from_args(args: argparse.Namespace) -> Options:
    o = Options(
        containers=args.containers, images=args.images or args.tagged,
        volumes=args.volumes or args.all_volumes, networks=args.networks,
        cache=args.build_cache or args.all_cache, stop=args.stop, tagged=args.tagged,
        keep_created=args.keep_created, all_volumes=args.all_volumes, all_cache=args.all_cache,
        labels=list(args.label), exclude=list(args.exclude), dry_run=args.dry_run,
        stop_timeout=args.stop_timeout,
    )
    command = "all" if args.all_preset else args.command
    if command:
        o.containers = o.images = o.volumes = o.networks = True
        o.stop = o.stop or command in ("stop", "all")
        o.tagged = o.tagged or command in ("images", "all")
    if not (o.containers or o.images or o.volumes or o.networks or o.cache or o.stop):
        o.images = o.volumes = o.networks = True  # historical default
    if args.until:
        o.until, o.until_raw = parse_duration(args.until), args.until
    o.rm_anonymous_volumes = o.volumes
    return o


def apply_environment(args: argparse.Namespace) -> None:
    if args.host:
        os.environ["DOCKER_HOST"] = args.host
    if args.context:
        os.environ["DOCKER_CONTEXT"] = args.context


def print_table(cleaner: Cleaner, mode: str, verbose: bool, out=sys.stdout, bold: bool = False) -> None:
    for kind in KINDS:
        rows, n_sel, n_keep = [], 0, 0
        for it in cleaner.items:
            if it.kind != kind:
                continue
            note = ""
            if it.keep:
                n_keep += 1
                if not verbose:
                    continue
                tag, note = "keep", it.keep
            elif not it.selected:
                continue
            else:
                n_sel += 1
                tag = it.action
                if mode == "result":
                    tag = {"ok": "done", "failed": "FAILED", "skipped": "skipped"}.get(it.result, tag)
                    note = it.error
            rows.append(
                f"  {tag:<8} {short_id(it.id):<12}  {it.name[:34]:<34} {it.info[:30]:<30} "
                f"{human_size(it.size):>9} {human_age(it.created, cleaner.now):>5}  {note}".rstrip()
            )
        if not (n_sel or n_keep):
            continue
        title = KIND_TITLE[kind].upper()
        if bold:
            title = f"\033[1m{title}\033[0m"
        print(f"{title} — {n_sel} selected, {n_keep} kept", file=out)
        for row in rows:
            print(row, file=out)


def print_json(cleaner: Cleaner, docker: Docker, dry_run: bool, started: float, interrupted: bool) -> None:
    items = []
    for it in cleaner.items:
        if it.keep:
            result = "kept"
        elif not it.selected:
            result = "unselected"
        else:
            result = {"ok": "removed", "": "planned"}.get(it.result, it.result)
        items.append({
            "kind": it.kind, "id": it.id, "name": it.name, "info": it.info, "action": it.action,
            "size": it.size, "created": int(it.created), "result": result, "reason": it.keep or it.error,
        })
    s = cleaner.summary()
    report = {
        "tool": "docker_clean_ng.py", "version": __version__,
        "host": os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT") or "default",
        "docker": docker.server_version, "dry_run": dry_run, "items": items,
        "summary": {
            "selected": s["selected"], "removed": s["removed"], "failed": s["failed"],
            "skipped": s["skipped"], "kept": s["kept"], "reclaimed_bytes": s["reclaimed_bytes"],
            "duration_s": int(time.time() - started), "interrupted": interrupted,
        },
    }
    json.dump(report, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")


def confirm(cleaner: Cleaner, args: argparse.Namespace, count: int) -> bool:
    if args.interactive:
        if not sys.stdin.isatty():
            raise SystemExit(_usage_error("--interactive needs a terminal"))
        everything = False
        for it in cleaner.items:
            if not it.selected or it.keep or everything:
                continue
            try:
                answer = input(f"{it.action} {it.label} ? [y]es / [n]o / [a]ll remaining / [q]uit: ")
            except EOFError:
                return False
            answer = answer.strip().lower()
            if answer in ("a", "all"):
                everything = True
            elif answer in ("q", "quit"):
                return False
            elif answer not in ("y", "yes"):
                it.selected = False
        return True
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise SystemExit(_usage_error("refusing to remove anything without a terminal: pass --yes (or --dry-run)"))
    try:
        answer = input(f"Proceed with these {count} removal(s)? This cannot be undone. [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _usage_error(message: str) -> int:
    log.error(message)
    return E_USAGE


def main(argv: Optional[Sequence[str]] = None) -> int:
    started = time.time()
    parser = build_parser()
    args = parser.parse_args(argv)
    color = use_color(args.no_color)
    try:
        setup_logging(args.verbose, args.quiet, args.log_file, color)
    except OSError as exc:
        setup_logging(args.verbose, args.quiet, "", color)
        return _usage_error(f"log file is not writable: {exc}")
    try:
        opts = options_from_args(args)
    except ValueError as exc:
        return _usage_error(str(exc))
    if args.json and args.interactive:
        return _usage_error("--json and --interactive are mutually exclusive")
    if args.json and not (args.yes or args.dry_run):
        return _usage_error("--json needs --yes or --dry-run")
    apply_environment(args)

    docker = Docker(timeout=args.timeout, retries=args.retries)

    def on_signal(signum: int, _frame: object) -> None:
        if docker.stop_event.is_set():
            return
        docker.stop_event.set()
        log.warning("signal %d received — stopping after the current operation", signum)

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)):
        signal.signal(sig, on_signal)

    try:
        docker.preflight()
    except DockerError as exc:
        log.error("cannot reach the Docker daemon: %s", exc)
        return E_DOCKER
    log.debug("docker %s, host %s", docker.server_version,
              os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT") or "default")

    cleaner = Cleaner(docker, opts)
    cleaner.collect()
    s = cleaner.summary()
    degraded = bool(cleaner.collect_errors)
    bold_out = use_color(args.no_color, sys.stdout)

    if opts.dry_run:
        if args.json:
            print_json(cleaner, docker, True, started, False)
        else:
            print_table(cleaner, "plan", args.verbose, bold=bold_out)
            print(f"Dry run: {s['selected']} resource(s) would be removed "
                  f"(images: {human_size(s['selected_bytes'])}), {s['kept']} kept. Nothing was changed.")
        return E_PARTIAL if degraded else E_OK

    if s["selected"] == 0:
        if args.json:
            print_json(cleaner, docker, False, started, False)
        else:
            if args.verbose:
                print_table(cleaner, "plan", True, bold=bold_out)
            print(f"Nothing to clean ({s['kept']} resource(s) kept).")
        return E_PARTIAL if degraded else E_OK

    if not args.yes or not (args.json or args.quiet):
        print_table(cleaner, "plan", args.verbose, out=sys.stderr, bold=color)
    if not confirm(cleaner, args, s["selected"]):
        if docker.stop_event.is_set():
            return E_INT
        log.warning("aborted — nothing was changed")
        return E_ABORT
    if docker.stop_event.is_set():
        return E_INT

    try:
        with InstanceLock(enabled=not args.no_lock):
            cleaner.execute()
    except DockerError as exc:
        log.error("%s", exc)
        return E_LOCKED if exc.returncode == E_LOCKED else E_DOCKER

    s = cleaner.summary()
    interrupted = docker.stop_event.is_set()
    if args.json:
        print_json(cleaner, docker, False, started, interrupted)
    else:
        if not args.quiet:
            print_table(cleaner, "result", args.verbose, bold=bold_out)
        print(f"Summary: {s['removed']} removed, {s['failed']} failed, {s['skipped']} skipped, "
              f"{s['kept']} kept — reclaimed ≈ {human_size(s['reclaimed_bytes'])} "
              f"in {int(time.time() - started)}s.")
    if interrupted:
        return E_INT
    return E_PARTIAL if (s["failed"] or degraded) else E_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(E_INT)
    except BrokenPipeError:
        sys.exit(E_PARTIAL)
