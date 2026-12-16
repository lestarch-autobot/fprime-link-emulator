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

The emulator is TCP only. Design and requirements: [docs/sdd.md](docs/sdd.md).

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
