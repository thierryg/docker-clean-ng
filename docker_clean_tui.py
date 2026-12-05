#!/usr/bin/env python3
"""docker_clean_tui — full-screen Docker housekeeping console (Python / curses).

Browse containers, images, volumes, networks and build cache in tabs, inspect
any resource (digest + raw `docker inspect`), pick exactly what goes, review the
plan, then watch it run — the removal runs in a worker thread so the screen
stays live and the run can be stopped cleanly.

Standard library only. Shares its engine with docker_clean_ng.py (same
directory): same protection rules, timeouts, retries, lock and log format.
"""

from __future__ import annotations

import argparse
import curses
import json
import locale
import logging
import os
import re
import sys
import threading
from typing import List, Optional, Sequence, Tuple, Union

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import docker_clean_ng as eng  # noqa: E402
from docker_clean_ng import Cleaner, Docker, DockerError, InstanceLock, Item, Options  # noqa: E402

SORT_KEYS = ("default", "name", "size", "age")
MIN_ROWS, MIN_COLS = 12, 64
Key = Union[str, int, None]

HELP = f"""
NAVIGATION
  Up/Down, k/j         move the cursor
  PgUp/PgDn, Home/End  jump
  Tab, Shift-Tab, Left/Right, 1-5   switch between resource tabs

SELECTION
  Space                select / unselect the resource under the cursor
  a / n / i            select all / none / invert in the current tab
  A / N                select all / none across every tab
  Rows marked ' - ' are protected and cannot be selected; the STATUS
  column says why (in use, keep label, exclude pattern, too recent...).

VIEW
  Enter, d             full details: digest, then the raw docker inspect
  /                    filter rows by text (Esc clears)
  s / S                cycle sort key (default, name, size, age) / reverse
  p                    show or hide protected resources
  r                    rescan the daemon

ACTIONS
  c, x                 clean the selection (a summary asks for confirmation)
  o                    options: dry-run, grace period, retries, age filter...
  l                    session log
  q                    quit

SAFETY RULES
  * Images and networks referenced by ANY container are protected: remove
    the container first, the list is rescanned after every run.
  * Running containers are stopped (grace period in Options), then removed.
  * Resources labelled '{eng.KEEP_LABEL}' are never offered for removal.
  * Named volumes hold data: they are listed, never preselected.
  * In dry-run mode nothing is changed; the run only reports what it would do.
""".strip("\n").splitlines()


class ListLogHandler(logging.Handler):
    """Keeps the session log in memory for the UI (list.append is thread-safe)."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: List[Tuple[int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        level = {"WARNING": "WARN"}.get(record.levelname, record.levelname)
        self.lines.append((record.levelno, f"{level:<5} {record.getMessage()}"))


class App:
    def __init__(self, scr: "curses.window", docker: Docker, opts: Options, args: argparse.Namespace,
                 loghandler: ListLogHandler):
        self.scr = scr
        self.docker = docker
        self.opts = opts
        self.args = args
        self.loghandler = loghandler
        self.cleaner = Cleaner(docker, opts)
        self.tab = 0
        self.cur = [0] * len(eng.KINDS)
        self.top = [0] * len(eng.KINDS)
        self.filter = ""
        self.show_kept = True
        self.sort_key = "default"
        self.sort_rev = False
        self.status = ""
        self.status_level = ""
        self.unicode = "utf" in (locale.getpreferredencoding(False) or "").lower()
        self.sep = "│" if self.unicode else "|"
        self.ell = "…" if self.unicode else "~"
        self.attr = dict(green=0, yellow=0, red=0, cyan=0)
        self._init_curses()

    # -- terminal -----------------------------------------------------------
    def _init_curses(self) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(1000)
        if curses.has_colors() and not self.args.no_color and not os.environ.get("NO_COLOR"):
            curses.start_color()
            try:
                curses.use_default_colors()
                background = -1
            except curses.error:
                background = curses.COLOR_BLACK
            for n, (name, color) in enumerate(
                (("green", curses.COLOR_GREEN), ("yellow", curses.COLOR_YELLOW),
                 ("red", curses.COLOR_RED), ("cyan", curses.COLOR_CYAN)), start=1):
                try:
                    curses.init_pair(n, color, background)
                    self.attr[name] = curses.color_pair(n)
                except curses.error:
                    pass

    @property
    def size(self) -> Tuple[int, int]:
        return self.scr.getmaxyx()

    def put(self, y: int, text: str, attr: int = 0, x: int = 0, fill: bool = True) -> None:
        rows, cols = self.size
        if not (0 <= y < rows) or x >= cols:
            return
        text = re.sub(r"[\t\r\n]", " ", text)
        width = cols - x
        if len(text) > width:
            text = text[: max(0, width - 1)] + self.ell if width > 1 else text[:width]
        elif fill:
            text = text.ljust(width)
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass  # writing the bottom-right cell always raises: harmless

    def getkey(self) -> Key:
        try:
            return self.scr.get_wch()
        except curses.error:
            return None  # timeout
        except KeyboardInterrupt:
            return "\x03"

    def message(self, text: str) -> None:
        self.scr.erase()
        self.put(self.size[0] // 2, f"  {text}", curses.A_BOLD)
        self.scr.refresh()

    def set_status(self, text: str, level: str = "WARN") -> None:
        self.status, self.status_level = text, level

    # -- model --------------------------------------------------------------
    def rescan(self) -> None:
        was = {(it.kind, it.id) for it in self.cleaner.items if it.selected}
        self.message(f"Scanning Docker resources{self.ell}")
        o = self.opts
        o.containers = o.stop = o.images = o.tagged = o.volumes = o.all_volumes = True
        o.networks = o.cache = o.pin_containers = True
        o.keep_created = False
        self.cleaner.collect()
        for it in self.cleaner.items:
            it.selected = not it.keep and (it.kind, it.id) in was
        if self.cleaner.collect_errors:
            self.set_status("Scan incomplete: " + "; ".join(self.cleaner.collect_errors), "ERROR")

    def view(self) -> List[Item]:
        kind = eng.KINDS[self.tab]
        needle = self.filter.lower()
        rows = [
            it for it in self.cleaner.items
            if it.kind == kind
            and (self.show_kept or not it.keep)
            and (not needle or needle in f"{it.id} {it.name} {it.info} {it.keep}".lower())
        ]
        if self.sort_key == "name":
            rows.sort(key=lambda it: it.name.lower())
        elif self.sort_key == "size":
            rows.sort(key=lambda it: -it.size)
        elif self.sort_key == "age":
            rows.sort(key=lambda it: it.created)
        if self.sort_rev:
            rows.reverse()
        return rows

    def counts(self) -> Tuple[List[int], List[int], int, int]:
        sel, elig = [0] * len(eng.KINDS), [0] * len(eng.KINDS)
        total = size = 0
        for it in self.cleaner.items:
            if it.keep:
                continue
            t = eng.KINDS.index(it.kind)
            elig[t] += 1
            if it.selected:
                sel[t] += 1
                total += 1
                size += it.size
        return sel, elig, total, size

    def clamp(self, n: int) -> None:
        h = max(1, self.size[0] - 7)
        t = self.tab
        self.cur[t] = max(0, min(self.cur[t], n - 1))
        if self.cur[t] < self.top[t]:
            self.top[t] = self.cur[t]
        if self.cur[t] >= self.top[t] + h:
            self.top[t] = self.cur[t] - h + 1
        self.top[t] = max(0, min(self.top[t], n - h))

    # -- main screen --------------------------------------------------------
    def draw(self) -> None:
        rows, cols = self.size
        self.scr.erase()
        if rows < MIN_ROWS or cols < MIN_COLS:
            self.put(0, f"Terminal too small ({cols}x{rows}) - need at least {MIN_COLS}x{MIN_ROWS}.")
            self.scr.refresh()
            return
        host = os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT") or "local daemon"
        mode = "  [DRY-RUN MODE]" if self.opts.dry_run else ""
        self.put(0, f" docker-clean {eng.__version__} {self.sep} docker {self.docker.server_version} "
                    f"{self.sep} {host}{mode}", curses.A_REVERSE | curses.A_BOLD)

        sel, elig, total, size = self.counts()
        x = 0
        for t, kind in enumerate(eng.KINDS):
            title = eng.KIND_TITLE[kind] if cols >= 104 else eng.KIND_TITLE[kind][:5]
            label = f" {t + 1} {title} {sel[t]}/{elig[t]} "
            if x + len(label) + 1 > cols:
                break
            self.put(1, label, curses.A_REVERSE | curses.A_BOLD if t == self.tab else 0, x, fill=False)
            x += len(label)
            self.put(1, self.sep, curses.A_DIM, x, fill=False)
            x += 1

        wn = (cols - 34) * 38 // 100
        wi = (cols - 34) * 30 // 100

        def line(mark: str, ident: str, name: str, info: str, size_s: str, age: str, note: str) -> str:
            def cell(text: str, width: int) -> str:
                return (text[: width - 1] + self.ell) if len(text) > width else text.ljust(width)
            return (f"{mark} {cell(ident, 12)} {cell(name, wn)} {cell(info, wi)} "
                    f"{size_s[:9]:>9} {age[:4]:>4} {note}")

        self.put(2, line("   ", "ID", "NAME", "DETAILS", "SIZE", "AGE", "STATUS"),
                 curses.A_UNDERLINE | curses.A_BOLD)

        items = self.view()
        self.clamp(len(items))
        h = rows - 7
        if not items:
            what = eng.KIND_TITLE[eng.KINDS[self.tab]].lower()
            text = f'No {what} match the filter "{self.filter}".' if self.filter else "Nothing to clean here."
            self.put(3, f"   {text}", curses.A_DIM)
        for r in range(h):
            row = self.top[self.tab] + r
            if row >= len(items):
                break
            it = items[row]
            attr, note = 0, ""
            if it.keep:
                mark, attr, note = " - ", curses.A_DIM, f"kept: {it.keep}"
            elif it.selected:
                mark, attr, note = "[x]", self.attr["green"] | curses.A_BOLD, f"will {it.action}"
            else:
                mark = "[ ]"
                if it.action.startswith("stop"):
                    attr, note = self.attr["yellow"], "running"
            if row == self.cur[self.tab]:
                attr |= curses.A_REVERSE
            self.put(r + 3, line(mark, eng.short_id(it.id), it.name, it.info, eng.human_size(it.size),
                                 eng.human_age(it.created, self.cleaner.now), note), attr)

        if self.status:
            attr = {"ERROR": self.attr["red"] | curses.A_BOLD, "OK": self.attr["green"]}.get(
                self.status_level, self.attr["yellow"])
            self.put(rows - 4, f" {self.status}", attr)
        else:
            self.put(rows - 4, ("─" if self.unicode else "-") * cols, curses.A_DIM)

        summary = f" Selected: {total} resource(s), images {eng.human_size(size)}"
        if items:
            summary += f"  {self.sep}  row {self.cur[self.tab] + 1}/{len(items)}"
        summary += f"  {self.sep}  sort: {self.sort_key}" + (" (reversed)" if self.sort_rev else "")
        if self.filter:
            summary += f'  {self.sep}  filter: "{self.filter}"'
        if not self.show_kept:
            summary += f"  {self.sep}  protected hidden"
        self.put(rows - 3, summary, curses.A_BOLD)
        arrows = "↑↓" if self.unicode else "Up/Dn"
        self.put(rows - 2, f" {arrows} move  Space select  a all  n none  i invert  A/N all tabs  "
                           "Enter details  / filter  s sort", self.attr["cyan"])
        self.put(rows - 1, " Tab/1-5 tab  p protected  o options  r refresh  c CLEAN selection  ? help  q quit",
                 self.attr["cyan"])
        self.scr.refresh()

    # -- secondary screens --------------------------------------------------
    def pager(self, title: str, lines: Sequence[Union[str, Tuple[int, str]]]) -> None:
        top, n = 0, len(lines)
        while True:
            rows, _cols = self.size
            h = max(1, rows - 2)
            top = max(0, min(top, n - h))
            self.scr.erase()
            self.put(0, f" {title}", curses.A_REVERSE | curses.A_BOLD)
            for r in range(h):
                if top + r >= n:
                    break
                entry = lines[top + r]
                attr = 0
                if isinstance(entry, tuple):
                    level, entry = entry
                    attr = (self.attr["red"] if level >= logging.ERROR
                            else self.attr["yellow"] if level >= logging.WARNING else 0)
                self.put(r + 1, f" {entry}", attr)
            self.put(rows - 1, f" Up/Down PgUp PgDn Home End scroll   q / Esc / Enter close      "
                               f"lines {top + 1}-{min(top + h, n)} of {n}", self.attr["cyan"])
            self.scr.refresh()
            key = self.getkey()
            if key in (curses.KEY_UP, "k"):
                top -= 1
            elif key in (curses.KEY_DOWN, "j"):
                top += 1
            elif key == curses.KEY_PPAGE:
                top -= h
            elif key in (curses.KEY_NPAGE, " "):
                top += h
            elif key in (curses.KEY_HOME, "g"):
                top = 0
            elif key in (curses.KEY_END, "G"):
                top = n
            elif key in ("q", "Q", "\x1b", "\n", "\r", curses.KEY_ENTER, "\x03"):
                return

    def prompt(self, label: str, initial: str = "") -> Optional[str]:
        """One-line editor on the status row. None when cancelled."""
        value = initial
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        self.scr.timeout(-1)
        try:
            while True:
                rows, cols = self.size
                self.put(rows - 4, f" {label}: {value}", curses.A_BOLD)
                try:
                    self.scr.move(rows - 4, min(cols - 1, len(label) + len(value) + 3))
                except curses.error:
                    pass
                self.scr.refresh()
                key = self.getkey()
                if key in ("\n", "\r", curses.KEY_ENTER):
                    return value
                if key in ("\x1b", "\x03"):
                    return None
                if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    value = value[:-1]
                elif isinstance(key, str) and key.isprintable():
                    value += key
        finally:
            self.scr.timeout(1000)
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def details(self, it: Item) -> None:
        raw = it.raw or {}
        lines: List[str] = [
            f"Kind:      {it.kind}",
            f"Action:    {it.action}",
            f"Size:      {eng.human_size(it.size)}" + (f" ({it.size} bytes)" if it.size else ""),
            f"Age:       {eng.human_age(it.created, self.cleaner.now)}",
            f"Protected: {it.keep or 'no'}",
            "",
        ]

        def kv(title: str, mapping: Optional[dict]) -> None:
            lines.append(f"{title}:" + ("" if mapping else " -"))
            for k, v in sorted((mapping or {}).items()):
                lines.append(f"  {k}={v}")

        if it.kind == "container":
            cfg, state = raw.get("Config") or {}, raw.get("State") or {}
            host = raw.get("HostConfig") or {}
            net = raw.get("NetworkSettings") or {}
            lines += [
                f"ID:        {raw.get('Id', it.id)}",
                f"Name:      {raw.get('Name', it.name)}",
                f"Image:     {cfg.get('Image', '')}",
                f"Image ID:  {raw.get('Image', '')}",
                f"State:     {state.get('Status', '')} (exit code {state.get('ExitCode', '?')}"
                + (", OOM-killed" if state.get("OOMKilled") else "") + ")",
                f"Created:   {raw.get('Created', '')}",
                f"Started:   {state.get('StartedAt', '')}",
                f"Finished:  {state.get('FinishedAt', '')}",
                f"Command:   {' '.join([raw.get('Path', '')] + list(raw.get('Args') or []))}",
                f"Restart:   {(host.get('RestartPolicy') or {}).get('Name', '')}",
                f"Networks:  {' '.join((net.get('Networks') or {}).keys()) or '-'}",
            ]
            ports = []
            for port, binds in (net.get("Ports") or {}).items():
                targets = ",".join(f"{b.get('HostIp', '')}:{b.get('HostPort', '')}" for b in binds or [])
                ports.append(f"{port}->{targets}" if targets else port)
            lines.append(f"Ports:     {' '.join(ports) or '-'}")
            lines.append("Mounts:" + ("" if raw.get("Mounts") else " -"))
            for m in raw.get("Mounts") or []:
                src = m.get("Name") or m.get("Source", "")
                lines.append(f"  {m.get('Type', '')}  {src} -> {m.get('Destination', '')}"
                             + ("" if m.get("RW", True) else " (ro)"))
            kv("Labels", cfg.get("Labels"))
        elif it.kind == "image":
            cfg = raw.get("Config") or {}
            lines.append(f"ID:        {raw.get('Id', it.id)}")
            lines.append("Tags:" + ("" if raw.get("RepoTags") else " -"))
            lines += [f"  {t}" for t in raw.get("RepoTags") or []]
            lines.append("Digests:" + ("" if raw.get("RepoDigests") else " -"))
            lines += [f"  {d}" for d in raw.get("RepoDigests") or []]
            lines += [
                f"Created:   {raw.get('Created', '')}",
                f"Platform:  {raw.get('Os', '')}/{raw.get('Architecture', '')}",
                f"Layers:    {len((raw.get('RootFS') or {}).get('Layers') or [])}",
                f"Entrypoint: {' '.join(cfg.get('Entrypoint') or []) or '-'}",
                f"Cmd:       {' '.join(cfg.get('Cmd') or []) or '-'}",
                f"WorkDir:   {cfg.get('WorkingDir', '') or '-'}",
                f"User:      {cfg.get('User', '') or '-'}",
            ]
            kv("Labels", cfg.get("Labels"))
        elif it.kind == "volume":
            lines += [
                f"Name:       {raw.get('Name', it.name)}",
                f"Driver:     {raw.get('Driver', '')}",
                f"Scope:      {raw.get('Scope', '')}",
                f"Mountpoint: {raw.get('Mountpoint', '')}",
                f"Created:    {raw.get('CreatedAt', '')}",
            ]
            kv("Options", raw.get("Options"))
            kv("Labels", raw.get("Labels"))
        elif it.kind == "network":
            lines += [
                f"ID:         {raw.get('Id', it.id)}",
                f"Name:       {raw.get('Name', it.name)}",
                f"Driver:     {raw.get('Driver', '')}",
                f"Scope:      {raw.get('Scope', '')}",
                f"Created:    {raw.get('Created', '')}",
                f"Internal:   {raw.get('Internal', False)}",
                f"Attachable: {raw.get('Attachable', False)}",
                f"IPv6:       {raw.get('EnableIPv6', False)}",
            ]
            subnets = (raw.get("IPAM") or {}).get("Config") or []
            lines.append("Subnets:" + ("" if subnets else " -"))
            lines += [f"  {s.get('Subnet', '')} gateway {s.get('Gateway', '-')}" for s in subnets]
            attached = raw.get("Containers") or {}
            lines.append("Containers:" + ("" if attached else " -"))
            lines += [f"  {c.get('Name', '')} {c.get('IPv4Address', '')}" for c in attached.values()]
            kv("Options", raw.get("Options"))
            kv("Labels", raw.get("Labels"))
        else:  # build cache
            self.message(f"Measuring disk usage{self.ell}")
            try:
                lines += self.docker.query("system", "df").splitlines()
            except DockerError as exc:
                lines.append(f"docker system df failed: {exc}")
            lines += ["", "Pruning removes dangling build cache (all of it when enabled in Options)."]
        if raw:
            lines += ["", "──── raw docker inspect ────" if self.unicode else "---- raw docker inspect ----"]
            lines += json.dumps(raw, indent=2, ensure_ascii=False, sort_keys=True).splitlines()
        self.pager(f"Details — {it.kind} {it.name}", lines)

    def options_screen(self) -> None:
        o = self.opts
        before = (o.all_cache, o.until, tuple(o.exclude), tuple(o.labels))
        cur = 0
        labels = [
            "Dry-run mode (simulate, change nothing)",
            "Remove anonymous volumes together with their container",
            "Prune ALL build cache, not only dangling",
            "Show protected resources in the lists",
            "Container stop grace period (seconds)",
            "Retries on transient daemon errors",
            "Time limit per docker call (seconds, 0 = none)",
            "Minimum age filter (e.g. 36h, 7d — empty = none)",
            "Protect names matching regex (empty = none)",
            "Only resources with label KEY[=VALUE] (empty = all)",
        ]
        n = len(labels)
        while True:
            values = [o.dry_run, o.rm_anonymous_volumes, o.all_cache, self.show_kept, o.stop_timeout,
                      self.docker.retries, self.docker.timeout, o.until_raw, " ".join(o.exclude),
                      " ".join(o.labels)]
            rows, _ = self.size
            self.scr.erase()
            self.put(0, " Options", curses.A_REVERSE | curses.A_BOLD)
            for r in range(n):
                if r < 4:
                    text = f"  [{'x' if values[r] else ' '}] {labels[r]}"
                else:
                    text = f"      {labels[r]}: {values[r] if values[r] != '' else '<none>'}"
                self.put(r + 2, text, curses.A_REVERSE if r == cur else 0)
            if self.status:
                self.put(rows - 4, f" {self.status}", self.attr["yellow"])
            self.put(rows - 1, " Up/Down move   Space/Enter toggle or edit   Left/Right adjust numbers   "
                               "q / Esc back", self.attr["cyan"])
            self.scr.refresh()
            key = self.getkey()
            if key is None:
                continue
            self.status = ""
            if key in (curses.KEY_UP, "k"):
                cur = (cur - 1) % n
            elif key in (curses.KEY_DOWN, "j"):
                cur = (cur + 1) % n
            elif key in ("q", "Q", "\x1b", "\x03"):
                break
            elif key in (curses.KEY_LEFT, curses.KEY_RIGHT, "h", "l", "-", "+"):
                step = -1 if key in (curses.KEY_LEFT, "h", "-") else 1
                if cur == 4:
                    o.stop_timeout = max(0, o.stop_timeout + step)
                elif cur == 5:
                    self.docker.retries = max(0, self.docker.retries + step)
                elif cur == 6:
                    self.docker.timeout = max(0, self.docker.timeout + 30 * step)
            elif key in (" ", "\n", "\r", curses.KEY_ENTER):
                if cur == 0:
                    o.dry_run = not o.dry_run
                elif cur == 1:
                    o.rm_anonymous_volumes = not o.rm_anonymous_volumes
                elif cur == 2:
                    o.all_cache = not o.all_cache
                elif cur == 3:
                    self.show_kept = not self.show_kept
                elif cur in (4, 5, 6):
                    text = self.prompt(labels[cur], str(values[cur]))
                    if text is not None and text.isdigit():
                        if cur == 4:
                            o.stop_timeout = int(text)
                        elif cur == 5:
                            self.docker.retries = int(text)
                        else:
                            self.docker.timeout = int(text)
                    elif text is not None:
                        self.set_status("Expected a non-negative integer.")
                elif cur == 7:
                    text = self.prompt("Minimum age", o.until_raw)
                    if text is not None:
                        try:
                            o.until, o.until_raw = (eng.parse_duration(text), text) if text else (0, "")
                        except ValueError as exc:
                            self.set_status(str(exc))
                elif cur == 8:
                    text = self.prompt("Protect regex", " ".join(o.exclude))
                    if text is not None:
                        try:
                            re.compile(text)
                            o.exclude = [text] if text else []
                        except re.error as exc:
                            self.set_status(f"Invalid regular expression: {exc}")
                elif cur == 9:
                    text = self.prompt("Label filter", " ".join(o.labels))
                    if text is not None:
                        o.labels = [text] if text else []
        if before != (o.all_cache, o.until, tuple(o.exclude), tuple(o.labels)):
            self.rescan()

    # -- run ----------------------------------------------------------------
    def run_clean(self) -> None:
        sel, _elig, total, size = self.counts()
        if total == 0:
            self.set_status("Nothing selected — use Space or 'a' to pick resources first.")
            return
        chosen = [it for it in self.cleaner.items if it.selected and not it.keep]
        running = sum(it.action.startswith("stop") for it in chosen)
        named = sum(it.kind == "volume" and it.info.startswith("named") for it in chosen)
        tagged = sum(it.kind == "image" and bool(it.tags) for it in chosen)
        o = self.opts
        box: List[Tuple[int, str]] = []
        if o.dry_run:
            box += [(0, "DRY-RUN: nothing will actually be removed."), (0, "")]
        box += [(0, f"{eng.KIND_TITLE[k]:<12} {sel[t]:>4}") for t, k in enumerate(eng.KINDS)]
        box += [(0, ""), (0, f"Images to reclaim: about {eng.human_size(size)}")]
        warn = self.attr["yellow"] | curses.A_BOLD
        if running:
            box.append((warn, f"! {running} RUNNING container(s) will be stopped "
                              f"({o.stop_timeout}s grace) and removed"))
        if named:
            box.append((warn, f"! {named} NAMED volume(s) — their data will be lost"))
        if tagged:
            box.append((warn, f"! {tagged} tagged image(s) will have to be pulled or rebuilt"))
        box += [(0, ""), (0, "This cannot be undone.")]

        rows, _ = self.size
        self.scr.erase()
        self.put(0, " Confirm cleanup", curses.A_REVERSE | curses.A_BOLD)
        for r, (attr, text) in enumerate(box[: rows - 4]):
            self.put(r + 2, f"   {text}", attr)
        self.put(rows - 1, " Press y to proceed, any other key to go back", self.attr["cyan"] | curses.A_BOLD)
        self.scr.refresh()
        self.scr.timeout(-1)
        key = self.getkey()
        self.scr.timeout(1000)
        if key not in ("y", "Y"):
            self.set_status("Cancelled — nothing was changed.")
            return

        lock = InstanceLock(enabled=not (self.args.no_lock or o.dry_run))
        try:
            lock.acquire()
        except DockerError as exc:
            self.set_status(str(exc), "ERROR")
            return

        log_start = len(self.loghandler.lines)
        progress = {"done": 0, "total": total, "current": ""}

        def on_progress(item: Item, phase: str, done: int, count: int) -> None:
            progress.update(done=done, total=count,
                            current=f"{item.action}: {item.label}" if phase == "start" else "")

        failure: List[BaseException] = []

        def work() -> None:
            try:
                self.cleaner.execute(on_progress)
            except BaseException as exc:  # surfaced in the UI, never lost in a thread
                failure.append(exc)

        worker = threading.Thread(target=work, name="docker-clean-worker", daemon=True)
        worker.start()
        self.scr.timeout(100)
        try:
            while worker.is_alive():
                self.draw_progress(progress, log_start)
                key = self.getkey()
                if key in ("q", "Q", "\x03") and not self.docker.stop_event.is_set():
                    self.docker.stop_event.set()
                    eng.log.warning("stop requested — finishing the current operation")
            worker.join()
        finally:
            self.scr.timeout(1000)
            lock.release()
        stopped = self.docker.stop_event.is_set()
        self.docker.stop_event.clear()

        s = self.cleaner.summary()
        lines: List[Union[str, Tuple[int, str]]] = []
        if failure:
            lines += [(logging.ERROR, f"Internal error: {failure[0]!r}"), ""]
        if o.dry_run:
            lines += [f"DRY-RUN: {s['planned']} resource(s) would be removed. Nothing was changed.", ""]
            self.set_status(f"Dry-run finished: {s['planned']} resource(s) would be removed.", "OK")
        else:
            reclaimed = eng.human_size(s["reclaimed_bytes"])
            lines += [f"Removed: {s['removed']}    Failed: {s['failed']}    Skipped: {s['skipped']}    "
                      f"Reclaimed: about {reclaimed}", ""]
            self.set_status(f"Done: {s['removed']} removed, {s['failed']} failed, {s['skipped']} skipped, "
                            f"about {reclaimed} reclaimed.", "ERROR" if s["failed"] or failure else "OK")
        if stopped:
            lines += ["Run stopped on request.", ""]
        lines += self.loghandler.lines[log_start:]
        self.pager("Result", lines)
        if o.dry_run:
            for it in self.cleaner.items:
                it.result = ""
        else:
            status = (self.status, self.status_level)
            self.rescan()
            if not self.cleaner.collect_errors:
                self.status, self.status_level = status

    def draw_progress(self, progress: dict, log_start: int) -> None:
        rows, cols = self.size
        self.scr.erase()
        self.put(0, f" Cleaning{self.ell}   (press q to stop after the current operation)",
                 curses.A_REVERSE | curses.A_BOLD)
        width = max(10, cols - 20)
        done, total = progress["done"], max(1, progress["total"])
        filled = done * width // total
        full, empty = ("█", "░") if self.unicode else ("#", ".")
        self.put(2, "  " + full * filled, self.attr["green"], fill=False)
        self.put(2, empty * (width - filled) + f"  {done}/{progress['total']}", curses.A_DIM, 2 + filled)
        self.put(3, f"  {progress['current']}", curses.A_BOLD)
        tail = self.loghandler.lines[log_start:][-(max(1, rows - 6)):]
        for r, (level, text) in enumerate(tail):
            attr = (self.attr["red"] if level >= logging.ERROR
                    else self.attr["yellow"] if level >= logging.WARNING else 0)
            self.put(r + 5, f"  {text}", attr)
        self.scr.refresh()

    # -- event loop ---------------------------------------------------------
    def select(self, mode: str, everywhere: bool = False) -> None:
        kind = eng.KINDS[self.tab]
        for it in self.cleaner.items:
            if it.keep or not (everywhere or it.kind == kind):
                continue
            it.selected = {"all": True, "none": False, "invert": not it.selected}[mode]

    def loop(self) -> None:
        self.rescan()
        ntabs = len(eng.KINDS)
        while True:
            self.draw()
            key = self.getkey()
            if key is None or key == curses.KEY_RESIZE:
                continue
            self.status = ""
            items = self.view()
            t = self.tab
            h = max(1, self.size[0] - 7)
            current = items[self.cur[t]] if items and self.cur[t] < len(items) else None
            if key in ("q", "Q", "\x03"):
                return
            if key in (curses.KEY_UP, "k"):
                self.cur[t] -= 1
            elif key in (curses.KEY_DOWN, "j"):
                self.cur[t] += 1
            elif key == curses.KEY_PPAGE:
                self.cur[t] -= h
            elif key == curses.KEY_NPAGE:
                self.cur[t] += h
            elif key in (curses.KEY_HOME, "g"):
                self.cur[t] = 0
            elif key in (curses.KEY_END, "G"):
                self.cur[t] = len(items)
            elif key in ("\t", curses.KEY_RIGHT):
                self.tab = (t + 1) % ntabs
            elif key in (curses.KEY_BTAB, curses.KEY_LEFT):
                self.tab = (t - 1) % ntabs
            elif isinstance(key, str) and key in "12345":
                self.tab = int(key) - 1
            elif key == " ":
                if current is not None:
                    if current.keep:
                        self.set_status(f"Protected: {current.keep}")
                    else:
                        current.selected = not current.selected
                    self.cur[t] += 1
            elif key == "a":
                self.select("all")
            elif key == "n":
                self.select("none")
            elif key == "i":
                self.select("invert")
            elif key == "A":
                self.select("all", everywhere=True)
            elif key == "N":
                self.select("none", everywhere=True)
            elif key in ("\n", "\r", curses.KEY_ENTER, "d"):
                if current is not None:
                    self.details(current)
            elif key == "/":
                text = self.prompt("Filter (text, empty = none)", self.filter)
                if text is not None:
                    self.filter = text
            elif key == "\x1b":
                self.filter = ""
            elif key == "s":
                self.sort_key = SORT_KEYS[(SORT_KEYS.index(self.sort_key) + 1) % len(SORT_KEYS)]
            elif key == "S":
                self.sort_rev = not self.sort_rev
            elif key == "p":
                self.show_kept = not self.show_kept
            elif key == "o":
                self.options_screen()
            elif key == "r":
                self.rescan()
                if not self.status:
                    self.set_status("Rescanned.", "OK")
            elif key == "l":
                if self.loghandler.lines:
                    self.pager("Session log", list(self.loghandler.lines))
                else:
                    self.set_status("The session log is empty.", "OK")
            elif key in ("c", "x", "C", "X"):
                self.run_clean()
            elif key in ("?", "h"):
                self.pager("Help — key bindings", HELP)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="docker_clean_tui.py",
        description=f"docker_clean_tui {eng.__version__} — interactive Docker housekeeping console",
        epilog="Press ? inside the console for the key bindings.",
    )
    eng.add_common_arguments(p)
    p.add_argument("-v", "-V", "--version", action="version", version=eng.__version__)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    loghandler = ListLogHandler()
    try:
        eng.setup_logging(False, False, args.log_file, False, console=False)
    except OSError as exc:
        print(f"docker_clean_tui: log file is not writable: {exc}", file=sys.stderr)
        return eng.E_USAGE
    eng.log.addHandler(loghandler)
    opts = Options(labels=list(args.label), exclude=list(args.exclude), dry_run=args.dry_run,
                   stop_timeout=args.stop_timeout)
    if args.until:
        try:
            opts.until, opts.until_raw = eng.parse_duration(args.until), args.until
        except ValueError as exc:
            print(f"docker_clean_tui: {exc}", file=sys.stderr)
            return eng.E_USAGE
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("docker_clean_tui: an interactive terminal is required (use docker_clean_ng.py for scripts)",
              file=sys.stderr)
        return eng.E_USAGE
    eng.apply_environment(args)
    docker = Docker(timeout=args.timeout, retries=args.retries)
    try:
        docker.preflight()
    except DockerError as exc:
        print(f"docker_clean_tui: cannot reach the Docker daemon: {exc}", file=sys.stderr)
        return eng.E_DOCKER
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass  # broken LANG/LC_*: stay in the C locale, the UI falls back to ASCII
    os.environ.setdefault("ESCDELAY", "50")  # make a lone Esc responsive
    try:
        curses.wrapper(lambda scr: App(scr, docker, opts, args, loghandler).loop())
    except KeyboardInterrupt:
        pass
    except curses.error as exc:
        print(f"docker_clean_tui: terminal error: {exc}", file=sys.stderr)
        return eng.E_USAGE
    return eng.E_OK


if __name__ == "__main__":
    sys.exit(main())
