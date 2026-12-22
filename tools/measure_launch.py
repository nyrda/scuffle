"""Start a client as Play does and print where the time goes until the game's process runs.

The times come from the launch's own phases and from the processes as they appear. Each run uses the
active login and the installed client, and ends the game again. With --logon it lets the game log on
and adds the steps from the game's own logs, up to the character list:

    nix develop -c env PYTHONPATH=src python3 tools/measure_launch.py wowf --runs 3
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import statistics
import threading
import time

from scuffle import events, system
from scuffle.cli import terminal_sign_in
from scuffle.instance import exclusive
from scuffle.launch import Launcher
from scuffle.library import Library
from scuffle.settings import Settings

# What each process says about the start, by the argument that names it.
PROCESSES = [('umu-run started', 'umu-run'), ('container started', 'pressure-vessel-wrap'),
             ('Proton started', 'waitforexitandrun'), ('bridge started in the container', '--launch-')]
# The game's own logs, as (step, file, text of its line).
GAME_STEPS = [
    ('game process started', 'cpu.log', 'vendor:'),
    ('graphics log opened', 'gx.log', 'LogOpen'),
    ('graphics device created', 'gx.log', 'Device Create Successful'),
    ('client initialized', 'Client.log', 'Client Initialize'),
    ('window shown', 'gx.log', r'Render Settings Changed. Format: \w+ Size: \d{3,}x'),
    ('Battle.net logon started', 'Connection.log', 'Battle.net logon requested'),
    ('Battle.net logon done', 'Connection.log', 'Battle.net logon completed'),
    ('realm answered', 'Client.log', 'Initial Hotfixes: Requested'),
    ('character list', 'Client.log', 'Initial Hotfixes: Applied'),
]
STAMP = re.compile(r'(\d+)/(\d+) (\d+):(\d+):(\d+)\.(\d+)\s+(.*)')


def game_steps(logs: Path, started: float) -> dict[str, float]:
    """When each step of this run happened, as Unix time, from the lines written since started."""
    found = {}
    for step, name, text in GAME_STEPS:
        try:
            lines = (logs / name).read_text(errors='replace').splitlines()
        except OSError:
            continue
        for line in lines:
            match = STAMP.match(line)
            if not match or not re.search(text, match[7]):
                continue
            month, day, hour, minute, second, fraction = (int(match[n]) for n in range(1, 7))
            at = datetime(datetime.now().year, month, day, hour, minute, second,
                          int(match[6].ljust(6, '0')[:6])).timestamp()
            if at >= started:
                found[step] = at
                break
    return found


class Timeline(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.started, self.steps = time.time(), {}

    def mark(self, step: str, at: float | None = None) -> None:
        self.steps.setdefault(step, (at or time.time()) - self.started)

    def emit(self, record):
        if record.name == 'scuffle.auth':
            self.steps.setdefault('auth: ' + record.getMessage(), record.created - self.started)


def watch_processes(timeline: Timeline, stop: threading.Event) -> None:
    before = {entry.name for entry in Path('/proc').glob('[0-9]*')}
    while not stop.wait(0.05):
        for entry in Path('/proc').glob('[0-9]*'):
            if entry.name in before:
                continue
            try:
                command = (entry / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
            except OSError:
                continue
            for step, text in PROCESSES:
                if step not in timeline.steps and text in command:
                    timeline.mark(step)


def measure(launcher: Launcher, library: Library, code: str, logon: bool, settle: float) -> dict[str, float]:
    executable = library.executable(code)
    timeline, stop = Timeline(), threading.Event()
    events.log.addHandler(timeline)
    watcher = threading.Thread(target=watch_processes, args=(timeline, stop), daemon=True)
    watcher.start()

    def status(text: str) -> None:
        timeline.mark('phase: ' + text)
        if text == 'Logging in' and not logon:
            # The bridge has started the game. Ending it here ends the wait for its logon.
            deadline = time.monotonic() + 20
            while not (running := system.game_processes(executable)) and time.monotonic() < deadline:
                time.sleep(0.05)
            launcher.runtime.close(executable, running, force=True)
    try:
        process = launcher.play(code, terminal_sign_in, status=status)
    finally:
        stop.set()
        watcher.join()
        events.log.removeHandler(timeline)
    if not logon:
        process.wait(60)
        return timeline.steps
    time.sleep(settle)          # the list is drawn and the logs are written
    launcher.runtime.close(executable, system.game_processes(executable))
    deadline = time.monotonic() + 20
    while system.game_processes(executable) and time.monotonic() < deadline:
        time.sleep(0.2)
    launcher.runtime.close(executable, system.game_processes(executable), force=True)
    process.wait(60)
    for step, at in game_steps(executable.parent / 'Logs', timeline.started).items():
        timeline.mark(step, at)
    return timeline.steps


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('client')
    parser.add_argument('--runs', type=int, default=1)
    parser.add_argument('--logon', action='store_true', help='Go on to the character list')
    parser.add_argument('--settle', type=float, default=5, help='Seconds to stay at the character list')
    parser.add_argument('--json', type=Path, help='Append each run to this file')
    args = parser.parse_args()
    events.setup()
    settings = Settings.load()
    library = Library(Path(settings.root))
    runs = []
    with exclusive():
        for number in range(args.runs):
            runs.append(measure(Launcher(settings, library), library, args.client,
                                args.logon, args.settle))
            if args.json:
                with args.json.open('a') as handle:
                    handle.write(json.dumps(runs[-1]) + '\n')
            print(f'\nRun {number + 1}', flush=True)
            previous = 0.0
            for step, at in sorted(runs[-1].items(), key=lambda item: item[1]):
                print(f'{at:7.2f}  {at - previous:+6.2f}  {step}', flush=True)
                previous = at
    if len(runs) > 1:
        print(f'\nMedian of {len(runs)} runs')
        shared = [step for step in runs[0] if all(step in run for run in runs)]
        for step in sorted(shared, key=lambda step: statistics.median(run[step] for run in runs)):
            print(f'{statistics.median(run[step] for run in runs):7.2f}  {step}')


if __name__ == '__main__':
    main()
