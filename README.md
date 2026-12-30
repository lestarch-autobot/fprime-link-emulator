# fprime-link-emulator

> **Prototype code.** This is an experimental prototype, not flight software and not an
> official F Prime product. It is provided as-is, has had limited review and testing, and
> its interfaces may change.

A man-in-the-middle TCP proxy that makes the link between F Prime flight software and its
ground system behave like a radio link: limited rate, delay, loss, corruption and com
windows. It runs on the ground computer between FSW's `Drv.TcpClient`/`Drv.TcpServer` and
the ground system. Neither flight nor ground code changes; only a port number does.

```
 FSW Drv.TcpClient ──tcp──▶ flight endpoint ┐               ┌ ground endpoint ──tcp──▶ GDS
                                            │ link emulator │
 FSW Drv.TcpServer ◀──tcp── flight endpoint ┘               └ ground endpoint ◀──tcp── GDS
                                                    ▲
                                  control channel: text commands, JSON replies
```

- Independent uplink and downlink shaping: token-bucket rate limit, latency and jitter,
  drop probability with seeded bursts, bit corruption.
- Com windows. Outside a window, data is discarded (RF outage) or held (back-pressure
  into FSW) and the TCP connections stay up. Windows follow a seeded schedule or ad-hoc
  commands. A pass plan can also end a pass closed-loop: the flight connection is dropped
  and refused until the next pass, so flight software sees the link go.
- Commandable while running; every setting in the configuration file is also a command.
- A timestamped JSON-lines log of every forward, drop, corruption and window change, and
  counters per direction and per packet type.
- Works on the raw TCP byte stream by default. Optional frame awareness for F Prime and
  CCSDS TM framing adds whole-frame faults, per-packet-type counters and faults
  targeted by packet type.

It also plays the ground operator of a pass plan ([Conducted runs](#conducted-runs)): a
conductor runs the test of each pass at its time, keeps the record, and a report judges it.
That part needs the pass plan only, not the proxy, so it also serves a run over a real radio.

The proxy is TCP only. Design and requirements: [docs/sdd.md](docs/sdd.md).

## Install

```
pip install git+https://github.com/lestarch-autobot/fprime-link-emulator
pip install "fprime-link-emulator[framing] @ git+https://github.com/lestarch-autobot/fprime-link-emulator"
```

Python 3.10 or newer. The first line is enough for raw mode and needs only PyYAML. The
second adds `fprime-gds`, which the frame-aware modes and packet-type names require: all
frame and packet handling is done by the `fprime-gds` framing classes, not by this tool.

## Quick start

```
python examples/loopback_demo.py
```

The demo starts a stand-in ground server, the emulator and a stand-in FSW client on
loopback, then exercises rate limiting, targeted drops, corruption, both closed-window
behaviors and a schedule, printing the counters after each step.

## Topologies

The default `raw` mode treats the link as a TCP byte stream and works with any framing:
rate, latency and windows act on the stream, and a drop or corruption hits a chunk of
`raw_unit_bytes` (1024) wherever it falls. The commands below work without `--mode`.

Frame awareness is optional. It never changes forwarded bytes; it makes a fault hit one
whole frame, and names packet types in counters, the log and `target_types`.

| `--mode` | Use |
|---|---|
| `raw` (default) | Any TCP stream |
| `ccsds` | `ComCcsds` subtopology (the `Ref` deployment): TM frames down; the uplink is shaped raw, because `fprime-gds` has no TC deframer |
| `fprime` | `ComFprime` subtopology: F Prime protocol frames |

A frame-aware mode that does not match the link still forwards every byte; data is merely
counted as `UNFRAMED`. In `ccsds` mode set `tm_frame_size` and `spacecraft_id` if the
project changed `ComCfg.TmFrameFixedSize` (1024) or `ComCfg.SpacecraftId` (0x44).

### FSW (TCP client) ↔ fprime-gds

The GDS keeps its TCP server on port 50000. The emulator listens on 50001 and FSW is
pointed at that port instead.

```
fprime-gds -n --dictionary <dictionary.json> --ip-port 50000
fprime-link-emulator --flight listen:0.0.0.0:50001 --ground connect:127.0.0.1:50000
./Ref -a 127.0.0.1 -p 50001
```

Add `--mode ccsds` for frame awareness with `Ref`. Start order does not matter: the connecting endpoint retries until its peer is up, and
FSW's `Drv.TcpClient` retries by itself.

### Started by fprime-gds (plugin)

With the `framing` extra installed, `fprime-gds` loads a start-up plugin that runs the
emulator as one of its processes, in front of its own TCP server. The plugin does not start the emulator
until `--link-emulator-flight` is given, so installing the package does not change a launch.

```
fprime-gds --link-emulator-flight listen:127.0.0.1:50001 \
    --link-emulator-config link.yml --application-arguments -a 127.0.0.1 -p 50001
```

| Option | Meaning | Default |
|---|---|---|
| `--link-emulator-flight MODE:HOST:PORT` | Flight-side endpoint; starts the emulator | not started |
| `--link-emulator-ground MODE:HOST:PORT` | Ground-side endpoint | connect to the `ip` or `tcp-fast-server` adapter of the launch |
| `--link-emulator-config FILE` | Configuration file | built-in defaults |
| `--link-emulator-mode MODE` | `raw`, `fprime` or `ccsds` | configuration file |
| `--link-emulator-control HOST:PORT\|unix:PATH\|off` | Control channel | configuration file |
| `--disable-link-emulator` | Do not start it, whatever else is set | |

`--application-arguments` points the deployment that `fprime-gds` starts at the emulator
instead of at the GDS. The dictionary of the launch is passed on, and the event log goes to
`link-emulator/link-emulator-events.jsonl` in the log directory of the launch. The same
options can sit in `fprime-gds.yml`, so that a plain `fprime-gds` runs the whole chain:

```yaml
command-line-options:
  link-emulator-flight: listen:127.0.0.1:50001
  link-emulator-config: link.yml
  application-arguments: ["-a", "127.0.0.1", "-p", "50001"]
```

`fprime-yamcs` after 0.2.4 starts fprime-gds start-up plugins too and takes the same
options; the emulator then connects to the `fprime-comm-bridge` of that launch (see
FSW ↔ YAMCS). `fprime-yamcs` 0.2.4 and before rejects these options: start the emulator
beside it.

### FSW (TCP server) ↔ fprime-gds

When FSW runs `Drv.TcpServer`, the emulator dials FSW and the GDS dials the emulator.

```
fprime-link-emulator --flight connect:<fsw-host>:50000 --ground listen:127.0.0.1:50001
fprime-gds -n --dictionary <dictionary.json> --communication-selection tcp-fast-client \
    --tcp-fast-address 127.0.0.1 --tcp-fast-port 50001
```

### FSW ↔ YAMCS

YAMCS data links are UDP, and the emulator is TCP only, so the TCP hop is provided by
`fprime-comm-bridge` (part of `fprime-gds`), which `fprime-yamcs` already starts for a TCP
deployment. The emulator goes between FSW and the bridge:

```
 FSW Drv.TcpClient ─tcp:50001─▶ link emulator ─tcp:50000─▶ fprime-comm-bridge ─udp─▶ YAMCS
```

With `fprime-yamcs` after 0.2.4 the plugin starts the emulator:

```
fprime-yamcs -n --dictionary <dictionary.json> --link-emulator-flight listen:0.0.0.0:50001
./Ref -a 127.0.0.1 -p 50001
```

With `fprime-yamcs` 0.2.4 and before:

```
fprime-yamcs -n --dictionary <dictionary.json>          # bridge serves TCP 50000
fprime-link-emulator --flight listen:0.0.0.0:50001 --ground connect:127.0.0.1:50000
./Ref -a 127.0.0.1 -p 50001
```

To run the bridge alone:

```
fprime-comm-bridge --dictionary <dictionary.json> \
    --udp-fast-address 127.0.0.1 --udp-fast-send-port 50000 --udp-fast-recv-port 50001
```

A TCP data link configured in YAMCS can take the bridge's place: point it at the
emulator's ground endpoint (not tested here). A deployment that talks UDP directly to
YAMCS cannot use the emulator.

## Configuration

Every option is optional. `fprime-link-emulator -c config.yaml` loads YAML or JSON;
command-line options override the file. [examples/config.yaml](examples/config.yaml)
lists every key with comments.

```yaml
flight: {mode: listen, host: 0.0.0.0, port: 50001}
ground: {mode: connect, host: 127.0.0.1, port: 50000}
control: {host: 127.0.0.1, port: 50100}     # or {unix_socket: /tmp/link.sock}
seed: 42
downlink: {rate_bps: 256000, latency_s: 0.5, jitter_s: 0.05, drop_prob: 0.01}
uplink: {rate_bps: 2000, latency_s: 0.5}
schedule:
  repeat_period_s: 600
  windows:
    - {start_s: 30, duration_s: 240, start_jitter_s: 10, duration_jitter_s: 20}
log_file: link-emulator-events.jsonl
```

Per-direction settings (`uplink`, `downlink`):

| Key | Meaning | Default |
|---|---|---|
| `rate_bps` | Token-bucket rate in bits per second; 0 is unlimited | 0 |
| `burst_bytes` | Token-bucket depth | 4096 |
| `latency_s` | Fixed delay | 0 |
| `jitter_s` | Uniform ± variation of the delay; order is preserved | 0 |
| `drop_prob` | Probability that a unit outside a drop burst is dropped and starts one. With `drop_burst_max` above 1 the loss rate is higher than this value | 0 |
| `drop_burst_max` | A drop loses 1 to this many consecutive units, the length seeded and uniform | 1 |
| `corrupt_prob` | Probability a unit has `corrupt_bits` bits inverted | 0 |
| `corrupt_bits` | Bits inverted per corrupted unit | 1 |
| `ber` | Bit-error rate applied to every bit | 0 |
| `closed_action` | Outside a window: `discard` or `hold` | `discard` |
| `target_types` | Limit drops and corruption to frames carrying these packet types | all |

A unit is a chunk of `raw_unit_bytes` (1024) in raw mode, and one frame in the frame-aware
modes. `target_types` needs a frame-aware mode.

Packet types are those `fprime-gds` knows for `ComCfg.Apid`, or a number. Without a
dictionary these are `COMMAND`, `TELEM`, `LOG`, `FILE`, `PACKETIZED_TLM`, `IDLE`, `HAND`
and `UNKNOWN`; `--dictionary <deployment dictionary JSON>` (or `dictionary:` in the
configuration file) loads the types and descriptor width of the deployment. `fprime-gds`
accepts F Prime frames with payloads below 4096 bytes and drops idle packets, so larger
frames count as `UNFRAMED` and idle packets are not counted. A TM packet spanning frames
is counted with the frame that completes it. A CCSDS TM frame
usually carries several packets: it is counted under each type, and a targeted fault hits
the whole frame, so dropping `TELEM` frames also loses the events that share them.

`hold` keeps data queued up to `buffer_limit_bytes` (1 MiB per direction); the emulator
then stops reading, so the sender's TCP buffer fills and FSW sees back-pressure.

### Com windows

With no schedule and no command the window is open. A schedule lists windows in seconds
from when it was loaded; `repeat_period_s` repeats it. `start_jitter_s` and
`duration_jitter_s` vary each window by a seeded random amount, so a seed reproduces a
run. See [examples/schedule.yaml](examples/schedule.yaml).

### Pass plans

A pass plan is a schedule of dated passes, for a run of several days. One file serves the
emulator and the operations team: the emulator opens the window only inside the passes and
discards (or holds, `closed_action`) everything outside them; the team schedules flight
activity from the same times.

```sh
fprime-link-emulator-plan --start 2026-12-16 --days 3 --seed 1 \
    --timezone America/Los_Angeles -o pass-plan.yaml
fprime-link-emulator --schedule pass-plan.yaml ...        # or: -ctl schedule load pass-plan.yaml
```

Each day has a short morning pass, 0 to 3 short passes and a long evening pass:

| Rule (`--rules` file) | Meaning | Default |
|---|---|---|
| `morning_start_h` | Local hour the morning pass starts, `[lowest, highest]` | `[7.5, 8.5]` |
| `morning_minutes` | Length of the morning pass | `[8, 12]` |
| `short_count` | Number of short passes | `[0, 3]` |
| `short_minutes` | Length of a short pass | `[15, 30]` |
| `evening_start_h` | Local hour the evening pass starts | `[18, 19]` |
| `evening_minutes` | Length of the evening pass | `[60, 90]` |
| `min_gap_minutes` | Least time between two passes | `30` |
| `closed_loop_chance` | Chance, 0 to 1, that a pass is closed-loop | `0.5` |
| `early_stop_chance` | Chance that the radio of a short or evening pass stops before its end | `0.25` |
| `early_stop_fraction` | Part of the pass that runs before an early stop | `[0.5, 0.9]` |

Each pass has a `loop` and may have a `radio_end`:

| Field | Meaning |
|---|---|
| `loop: open` | When the pass is over, data is discarded and both TCP connections stay up: flight software is told nothing and sends into the void. The default of a pass written by hand. |
| `loop: closed` | When the pass is over, the flight connection is closed and connections from flight are refused (a listening endpoint stops listening, a connecting endpoint stops connecting) until the next pass starts. Data for flight is discarded meanwhile. The ground connection stays up. |
| `radio_end` | The time the radio stops, after `start` and not after `end`. The pass is over then, not at `end`. `end` stays the planned end, the only one the operations team may schedule from: an early stop is a surprise to flight. |

`status` reports `flight_link` `down` while the flight connection is refused. A `window`
command overrides the plan and only discards; it brings a refused flight connection back.
The loop and radio stop are drawn from the seed and date apart from the pass times, so
changing the three rules above never moves a pass.

The passes of a day depend on the seed, the date and the rules only, so tomorrow's plan
repeats today's passes for the days both cover. Times are ISO 8601 with a UTC offset and
are compared with the wall clock of the emulator's computer, which must agree with the
clock of flight software. Start hours are local hours on every day, also on a day with a
daylight-saving change. A plan may also be written by hand: `pass_plan: 1`, a `timezone` and a list of
`passes`, each with `start` and `end`, and optionally a `kind`, a `loop`, a `radio_end` and a
unique `name` of letters, digits, `.`, `_` and `-`. Rules that could give passes closer than the gap, also
from one day to the next, are refused. See [examples/pass-plan.yaml](examples/pass-plan.yaml).

## Conducted runs

A conducted run is a long run of flight software against a pass plan, with no person in it:
a soak. Three tools, all from the base install (PyYAML only):

| Tool | Does |
|---|---|
| `fprime-link-emulator-conduct soak.yml` | The conductor: starts the ground, runs the test of each pass at its time, records it, samples resources, applies disturbances. Runs until stopped. |
| `fprime-link-emulator-report RUN_DIR` | Judges the record and prints a Markdown report; exit 1 when it fails. For a repeating CI job. |
| `fprime-link-emulator-stressplan rules.yml plan.json` | Writes the pass plan of a long run from seeded rules. The conductor does this itself when its settings name the rules. |

The conductor never talks to flight software. The work of a pass is a test that the project
supplies (any command; exit 0 passes), so the ground system can be `fprime-gds`, YAMCS or
anything else.

### Settings of a run

```yaml
run_dir: run                       # paths are relative to this file
plan: run/pass-plan.json
test_cwd: test/ops
tests:                             # by kind of pass; `default` tests the others
  morning:
    command: [pytest, test_morning.py, --pass, "{name}", "--junitxml={results}/{name}.xml"]
    lead_s: 240                    # the test starts this long before its pass
  default:
    command: [pytest, test_pass.py, --pass, "{name}", "--junitxml={results}/{name}.xml"]
junit: "{results}/{name}.xml"      # failures of the test go into the record
observed: "{results}/{name}.json"  # what the test observed (JSON) goes into the record
planning_kinds: [morning]          # other passes are not judged before the first of these
ground:                            # started and stopped with the conductor
  command: [fprime-yamcs, -c, fprime-gds.yml]
  ready_url: http://localhost:8090/api/instances/fprime-project
control: 127.0.0.1:50100           # the link emulator is given the plan, again when it changes
stress: stress.yml                 # rules that keep the plan filled (below)
sample: [./sample.sh]              # prints a JSON object of numbers; run after each pass
known_issues: known-issues.yml
trend_rules: trends.yml
test_timeout_s: 1800               # a test still running this long after its pass ended is ended; the pass fails
power: {on: [./power.sh, "on"], off: [./power.sh, "off"], lead_s: 90, tail_s: 30}
disturbances:
  kill: {command: [./kill.sh], at_fraction: 0.5, restarts: true}
  loss:
    command: [fprime-link-emulator-ctl, set, downlink.drop_prob, "0.1"]
    after: [fprime-link-emulator-ctl, set, downlink.drop_prob, "0"]
```

Only `run_dir`, `plan` and `tests` are required. In a command, `{name}` and `{kind}` are of
the pass, `{run_dir}`, `{results}` and `{plan}` of the run, and `{here}` is the directory of
the settings file. `--check` reads the settings and the plan and conducts nothing. A project
that needs more than commands builds a `conduct.conductor.Run` in Python and calls
`conduct.conductor.conduct`.

The run directory holds `passes.jsonl` (one line per pass: `pass`, `fail`, `missed`,
`stopped` by a stop of the conductor, or `waiting` for the first planning pass),
`samples.jsonl`, `results/`, `conductor.json` and the reports. A pass that ended while the
conductor was down is recorded as `missed`. Stop the conductor with SIGTERM; a file
`stop-requested` in the run directory beforehand tells the report that the stop was meant.

### Plan of a long run

`stress` rules cut the run into blocks from an `epoch`. Each block opens with its planning
pass, the one uplink of the block, then data passes that only listen. Each data pass draws
at most one disturbance; most draw none. A block depends on the seed, its index and the
rules only, so a failure can be planned again exactly.

```yaml
epoch: 2026-12-30T00:00:00+00:00
timezone: America/Los_Angeles
seed: 20261221
block_s: 14400
budget: 58                          # what one planning pass may schedule, in units of `cost`
planning: {kind: morning, length_s: [420, 480], cost: 5, gap_s: 330}
data: {kind: short, length_s: [150, 360], gap_s: [240, 420], cost: 2}
long: {kind: evening, every: 8, min_length_s: 300, cost: 3}
drain: {every_blocks: 6, length_s: 1200}    # one long, undisturbed pass in every 6th block
silent_every_blocks: 6              # such a block has its planning pass only
disturbances:
  none: {weight: 80}
  radio-cut: {weight: 8, fraction: [0.3, 0.8]}   # built in: sets radio_end
  loss: {weight: 6}                 # any other name: the conductor's settings say what it does
  kill: {every_blocks: 2}           # not drawn: once in every 2nd block
```

`fprime-link-emulator-stressplan rules.yml plan.json --blocks 6` prints the first six blocks.
The plan file holds the blocks so far and the planning pass of the next. A pass carries its
`disturbance` in the plan, so its test can read what to expect.

### Report

```sh
fprime-link-emulator-report run --window --stale-hours 16
```

- **Each report judges its own window.** With `--window`, only passes recorded since the
  last `--window` report are judged. An earlier failure is history; it fails again only if
  it happens again. Without `--window` the whole run is judged.
- **What holds now is judged every time:** a conductor silent for `--stale-hours` (with
  `--window`, also one stopped on purpose for that long), a pass of the plan that ended
  without a record, a judged pass with no sample after it when `sample` is set, and a
  series that keeps rising.
- **Known issues do not fail.** `known_issues` lists outcomes that are reported as an issue:

  ```yaml
  - event: DataProducts.dpCat.DpFileXmitError     # an event by name
    issue: https://github.com/owner/repo/issues/15
    why: An open-loop pass whose radio stops early cuts the file in flight.
  - failure: no data product came down            # a failure text of a test, as a substring
    issue: https://github.com/owner/repo/issues/15
    why: The same cut can leave a short pass with nothing.
  ```

  An entry without the address of its issue is refused, and so is a `failure` text under
  12 characters. Only a failure a test stated can be known: a restart, a missed pass, a
  test that gave no failure and a disturbance whose command failed always fail. A failed pass is let through only
  when every failure of its test is covered. The report counts how often each entry was
  seen, so an entry that never fires is visible; take it out in the change that fixes the
  issue. Nothing reads the state of an issue. Event entries are for the test of a pass to
  apply; the report counts them.
- **A restart of flight software fails**, unless a disturbance with `restarts: true` ran
  since the start count was last read: each allows one rise, in its own pass or the next
  that reads the count. The report reads `boot_count_before` and `boot_count` from what the
  test observed; `report.restarts_pending(records)` gives a test the same allowance.
- **Growth.** `trend_rules` says what is asked of each sampled series:

  ```yaml
  - {name: memory_kb, rise_percent: 5, resets_on: boot_count}
  - {name: catalog_files, limit: 4096}
  - {name: disk_free_kb, limit: 0, fail: true, rise_percent: 5}
  ```

  A least-squares line is fitted over the whole run (from the last change of `resets_on`),
  from 10 samples and a fit of R² ≥ 0.7. A fitted rise of `rise_percent` is `rising`; it
  fails the report only with `fail: true`. With a `limit`, the report gives the date the
  line reaches it.

## Runtime control

The control channel takes one text command per line and answers each with one line of
JSON. It listens on `127.0.0.1:50100` by default and has no authentication: keep it on
loopback or use a Unix socket.

```
fprime-link-emulator-ctl status
fprime-link-emulator-ctl set downlink.rate_bps 9600
fprime-link-emulator-ctl window close 30
echo "status" | nc 127.0.0.1 50100
```

| Command | Effect |
|---|---|
| `status` | Settings, window state, connections, queue depth and counters |
| `get <dir>.<key>` | Read one setting; `<dir>` is `uplink` or `downlink` |
| `set <dir>.<key> <value>` | Change one setting; `<dir>` may also be `both` |
| `window open [seconds]` | Open the window now, optionally only for a time |
| `window close [seconds]` | Close the window now, optionally only for a time |
| `window auto` | Return control to the schedule |
| `schedule load <file>` | Load a schedule file and start it now |
| `schedule show` / `schedule clear` | Show or remove the schedule |
| `seed <integer>` | Reseed drops, corruption, jitter and schedule variation |
| `stats reset` | Zero the counters |
| `help` / `shutdown` | List commands / stop the emulator |

An invalid command returns `{"ok": false, "error": ...}` and changes nothing.

## Event log and counters

`log_file` receives one JSON object per line:

```json
{"time":"2026-12-08T20:04:28.264501+00:00","t":52.1,"event":"drop","dir":"downlink","type":"TELEM+SPP_IDLE","bytes":1024}
{"time":"2026-12-08T20:04:30.000112+00:00","t":53.8,"event":"window","state":"closed","source":"command"}
```

`time` is UTC, `t` is seconds since start. Events: `forward`, `drop`, `corrupt`, `hold`,
`window`, `connect`, `disconnect`, `command`, `schedule`, `seed`. `--no-log-forwards`
omits the per-unit `forward` line, which raises throughput 1.5 to 2.6 times (see the table below).

`status` reports, per direction, bytes and units received, forwarded, dropped, discarded
by a closed window, corrupted and held, and the same broken down by packet type.

## Throughput

`python examples/benchmark.py` measures loopback throughput with shaping disabled.
Measured on a 8-core x86-64 Linux VM, Python 3.12:

| Mode | Frame bytes | Event log | Mbit/s | Frames/s |
|---|---|---|---|---|
| raw | 1024 | off | 1203 | 147 000 |
| raw | 1024 | on | 458 | 56 000 |
| fprime | 1024 | off | 462 | 56 000 |
| fprime | 1024 | on | 315 | 38 000 |
| fprime | 128 | off | 67 | 66 000 |
| fprime | 128 | on | 46 | 45 000 |

Python sustains tens of thousands of frames per second, far above F Prime downlink rates,
so no compiled implementation is needed.

## Checked against F Prime

With the `Ref` deployment (nasa/fprime `devel`, `ComCcsds`) and `fprime-gds` through the
emulator in `ccsds` mode:

- Commands, events and telemetry pass; downlink frames are counted as `TELEM` and `LOG`,
  and the uplink as `RAW`.
- A closed window stops both directions with both TCP connections still up; commands sent
  meanwhile never reach FSW, and the next one after reopening executes.
- `hold` on the downlink queues telemetry frames and delivers them when the window opens.
- With `fprime-comm-bridge` in place of the GDS, TM frames leave the bridge as 1024-byte
  UDP datagrams and a TC frame sent to its UDP port executes on FSW.
- Started by the plugin under `fprime-yamcs` (a build of its `main` after 0.2.4, YAMCS
  5.14.2), native Linux: telemetry and events reach YAMCS, a command from YAMCS executes on
  FSW, and a CFDP class 1 uplink arrives intact, all through the emulator.

## Development

```
pip install -e .[dev]
pytest
ruff check . && ruff format --check .
```

## License

Apache-2.0
