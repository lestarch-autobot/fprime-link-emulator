# fprime-link-emulator — Software Design Document

## Introduction

`fprime-link-emulator` is a ground-side man-in-the-middle proxy placed on the byte link
between F Prime flight software and its ground system. It forwards traffic in both
directions and degrades it on command: limited rate, delay, corruption, loss and
communication windows. It needs no change to flight or ground code, is commandable while
running, and logs every injected fault so anomalies can be traced to their cause.

The package also conducts a run against a pass plan (`conduct/`): it runs the test of each
pass at its time, keeps the record, and judges and reports it for a repeating job. That part
uses the pass plan only; it does not need the proxy.

"Downlink" is flight-to-ground; "uplink" is ground-to-flight. A "com window" is a period
in which the link passes data.

## Requirements

| ID | Requirement | Verification |
|---|---|---|
| LE-001 | The proxy shall forward bytes between a flight-side and a ground-side endpoint. | Integration Test |
| LE-002 | Each endpoint shall be configurable as TCP listener or TCP connector. | Integration Test |
| LE-003 | The proxy shall retry a failed or lost connector endpoint until connected. | Integration Test |
| LE-004 | Shaping settings shall be independent for uplink and downlink. | Unit Test |
| LE-005 | The proxy shall limit each direction to a configured bit rate with a token bucket. | Unit Test |
| LE-006 | The proxy shall delay each direction by a configured latency plus seeded random jitter. | Unit Test |
| LE-007 | Delayed data shall keep its original order. | Unit Test |
| LE-008 | The proxy shall corrupt forwarded data at a configured bit-error rate or per-unit probability. | Unit Test |
| LE-009 | The proxy shall drop forwarded units at a configured probability. | Unit Test |
| LE-010 | With rate, delay, corruption and drop disabled, forwarded bytes shall equal received bytes. | Unit Test |
| LE-011 | The proxy shall never close a link connection because a com window is closed. | Integration Test |
| LE-012 | With the window closed, no data shall be forwarded in either direction. | Integration Test |
| LE-013 | Closed-window behavior shall be selectable: discard received data, or hold it. | Unit Test |
| LE-014 | In hold mode the proxy shall stop reading once a configured buffer limit fills. | Integration Test |
| LE-015 | Held data shall be forwarded in order when the window opens. | Unit Test |
| LE-016 | The proxy shall open and close the window from a schedule of timed entries. | Unit Test |
| LE-017 | Schedule entries shall accept seeded random variation of start time and duration. | Unit Test |
| LE-018 | Identical seed, configuration and input shall produce identical fault decisions. | Unit Test |
| LE-019 | An operator command shall open or close the window immediately, overriding the schedule. | Unit Test |
| LE-020 | The proxy shall accept commands while running over a local control channel. | Integration Test |
| LE-021 | Commands shall set and get every shaping setting per direction. | Integration Test |
| LE-022 | Commands shall load a schedule, set the seed, and query status and counters. | Integration Test |
| LE-023 | An invalid command or value shall be rejected with an error and change nothing. | Unit Test |
| LE-024 | The control channel shall bind to loopback unless configured otherwise. | Unit Test |
| LE-025 | The proxy shall load initial settings from a YAML or JSON configuration file. | Unit Test |
| LE-026 | An invalid configuration file shall stop start-up with a message naming the fault. | Unit Test |
| LE-027 | The proxy shall log each forward, drop, corruption, hold and window transition with a timestamp. | Unit Test |
| LE-028 | The proxy shall count bytes and units forwarded, dropped, corrupted and held per direction. | Unit Test |
| LE-029 | The default mode shall be `raw`. In `fprime` mode the proxy shall delimit F Prime protocol frames; in `ccsds` mode, TM transfer frames on the downlink, with the uplink shaped as in `raw` mode. | Unit Test |
| LE-036 | The frame-aware modes shall find, validate and take apart frames and packets only through the `fprime-gds` framing classes. | Inspection |
| LE-030 | In the frame-aware modes drops and corruption shall apply to whole frames. | Unit Test |
| LE-031 | In the frame-aware modes the proxy shall count, per direction, the packets of each type carried by the frames. | Unit Test |
| LE-032 | In the frame-aware modes faults shall be restrictable to frames carrying selected packet types. | Unit Test |
| LE-033 | Bytes that match no frame shall be forwarded and counted as unframed. | Unit Test |
| LE-034 | In raw mode, and for bytes outside frames, the proxy shall shape units of at most a configured size. | Unit Test |
| LE-035 | The measured maximum loopback throughput shall be recorded in the README. | Inspection |
| LE-037 | An `fprime-gds` start-up plugin shall start the emulator as a process of the launch when a flight-side endpoint is given, and shall not start the emulator otherwise. | Unit Test |
| LE-038 | The plugin shall default the ground-side endpoint to the TCP server of the communication adapter selected for the launch. | Unit Test |
| LE-039 | A drop shall lose a run of consecutive units whose length is drawn, seeded, from 1 to a configured maximum; a maximum of 1 shall leave the drop decisions unchanged. | Unit Test |
| LE-040 | A tool shall generate a pass plan from a seed: for each day a short morning pass, a configured range of short passes and a long evening pass, at times and durations drawn within configured ranges, in order and separated by a minimum gap. | Unit Test |
| LE-041 | The passes of a day in a pass plan shall depend on the seed, the date and the rules only. | Unit Test |
| LE-042 | The proxy shall accept a pass plan as its schedule and open the window only inside the plan's passes, by the wall clock. | Unit Test |
| LE-043 | A pass plan whose passes overlap, are out of order, lack a UTC offset, repeat a name, or name no time zone or an unknown one shall be rejected, and the generator shall refuse rules that can give such a plan. | Unit Test |
| LE-044 | Each pass of a pass plan shall be open-loop or closed-loop. After an open-loop pass the proxy shall discard data and keep both connections. After a closed-loop pass the proxy shall close the flight connection, refuse connections from flight and discard data for flight until the next pass starts, and keep the ground connection. | Unit Test |
| LE-045 | A pass may name a time before its planned end at which its radio stops; the pass shall be over at that time. | Unit Test |
| LE-046 | The generator shall draw the loop of each pass and the early radio stop of short and evening passes from the seed and the date, at configured chances, without changing the pass times of that seed. | Unit Test |
| LE-047 | An operator window override shall not take the flight connection down, and shall restore a refused one. | Unit Test |
| LE-048 | A pass of a pass plan may name a disturbance; the proxy shall not act on it. | Unit Test |
| LE-050 | The conductor shall run the test command of each pass of the plan once, a configured time before the pass starts, and record its verdict; a pass that ended untested since the conductor first started shall be recorded as missed, a test ended by a stop of the conductor as stopped, and a test that cannot be started as failed. | Unit Test |
| LE-051 | The conductor shall start a configured ground command before the first pass and stop it, and nothing else, when it ends. | Unit Test |
| LE-057 | The conductor shall stop its ground and start it again when the run asks for it and no pass is open or starts, less its lead, within a given time; the pass plan shall be given to the link emulator again. A ground that does not start shall be started again at each later pass, and the run shall go on. | Unit Test |
| LE-052 | With planning kinds configured, a pass of another kind shall be recorded as waiting, untested, until a pass of a planning kind has been tested in the run. | Unit Test |
| LE-053 | The conductor shall run the command of the disturbance a pass names at its configured time in the pass, unless the test has ended, and record whether it ran and its result. | Unit Test |
| LE-054 | The conductor shall record the failures of the test's JUnit report and what the test observed, and take a sample of resources after each tested pass; a sampler that fails shall not stop the run A sample cut short in the file shall cost that sample only. | Unit Test |
| LE-055 | The conductor shall switch flight software on inside configured wake windows and off outside them. | Unit Test |
| LE-056 | The conductor shall never send to flight software. | Inspection |
| LE-060 | A report shall judge the passes recorded in its window: with a window, those written to the record since the last such report, each once, by their place in the record; without, all. A line of the record cut short shall cost its own pass only. | Unit Test |
| LE-061 | A report shall fail on a failed or missed pass in its window, a rise of the start count beyond one for each disturbance that restarts and ran since the count was last read, a pass that ended in the window without a record, a conductor silent for longer than a given time, a conductor stopped on purpose for longer than that time when the report is of a window, and a judged pass without a later sample in a run that samples. | Unit Test |
| LE-062 | A failure covered by a known issue shall be stated and shall not fail the report; an entry shall name the address of its issue, and a failure text of at least 12 characters; only a failure stated by a test shall be covered, never a restart, a missed pass or a failed disturbance; a pass shall be let through only when all its failures are covered; the report shall count how often each entry was seen. | Unit Test |
| LE-063 | The report shall fit a line to each sampled series from at least 10 samples, state a rise only at R² ≥ 0.7, give the time the line reaches a configured limit, and fail on a rise only under a rule marked to fail. | Unit Test |
| LE-070 | A tool shall write the plan of a long run in blocks from an epoch: a planning pass, then data passes, each block depending on the seed, its index and the rules only, within a configured budget. | Unit Test |
| LE-071 | Each data pass shall carry at most one disturbance, drawn by weight or placed once in every N-th block; configured blocks shall be silent or carry one long undisturbed pass. | Unit Test |

## External References

| Document | Identifier / Revision | Type | Governs |
|---|---|---|---|
| F Prime frame format | `Svc/FprimeProtocol/FprimeProtocol.fpp`, nasa/fprime `devel` | ICD | start word, length field, CRC trailer |
| F Prime packet types | `ComCfg.Apid`, `default/config/ComCfg.fpp`, nasa/fprime `devel` | ICD | packet-type identifiers |

## Design

### Placement

```
 FSW Drv.TcpClient ──tcp──▶ [flight endpoint]  link emulator  [ground endpoint] ──tcp──▶ GDS / ground
 FSW Drv.TcpServer ◀──tcp── [flight endpoint]                 [ground endpoint] ◀──tcp── GDS / ground
                                     ▲
                       control channel (text lines, JSON replies)
```

Each endpoint is independently a TCP listener or a TCP connector, so the emulator sits in
the link whichever side is the TCP server. A link that is not TCP (for example the UDP
link of the YAMCS reference deployment) needs a TCP hop in front of the emulator; the
emulator itself is TCP only.

### Modules (`src/fprime_link_emulator/`)

| Module | Responsibility |
|---|---|
| `config.py` | Settings dataclasses, validation, YAML/JSON loading |
| `framing.py` | Splits a byte stream into units: F Prime frames, unframed runs, or raw chunks |
| `shaping.py` | Token bucket, seeded fault decisions, and `DirectionShaper` (one per direction) |
| `schedule.py` | Com-window schedule, seeded variation, manual override |
| `passplan.py` | Pass plan: generation from a seed, the plan document, and its use as the schedule |
| `stats.py` | Counters per direction and per packet type |
| `eventlog.py` | Timestamped JSON-lines event log |
| `proxy.py` | asyncio sockets: endpoints, reader and sender tasks, back-pressure |
| `control.py` | Control channel server and command interpreter |
| `cli.py` | `fprime-link-emulator` and `fprime-link-emulator-ctl` entry points |
| `gds_plugin.py` | `fprime-gds` start-up plugin (`GdsApp`): builds the emulator command line from the options of the launch |
| `conduct/conductor.py` | The conductor: timing, the test of each pass, ground, power, disturbances, samples |
| `conduct/records.py` | The record of a run (`passes.jsonl`), safe against a cut last line |
| `conduct/report.py` | Judging and the Markdown report: windows, known issues, restarts, trends |
| `conduct/known.py` | Known issues: entries tied to the address of an issue |
| `conduct/trend.py` | Samples and least-squares trends of resources |
| `conduct/stressplan.py` | Plan of a long run: seeded blocks with disturbances |
| `conduct/settings.py` | A run described in a YAML file; `fprime-link-emulator-conduct` |

`conduct/` imports `passplan.py` and, only to hand the plan to a running emulator, the
control client of `cli.py`. It imports no ground system: tests, ground and sampler are
commands of the project.

`DirectionShaper`, the schedule and the framer never touch sockets or the wall clock; the
caller passes the time in. They are the units under unit test, and they are what makes a
run reproducible from a seed.

### Per-direction data path

```
socket read ─▶ unitize ─▶ drop? ─▶ corrupt? ─▶ queue (release time = now + latency ± jitter)
                                                   │
                     window closed: discard or hold ┤
                                                   ▼
                                  token bucket ─▶ socket write
```

- **Unit**: in the frame-aware modes a whole frame or a run of bytes that is not a frame;
  in `raw` mode a received chunk. Bytes outside frames are cut into units of at most
  `raw_unit_bytes`. Drop and corruption decisions are made per unit, in arrival order.
- **Frame handling** is delegated to `fprime-gds`; `gds.py` is the only module importing
  it, and it is imported only when a frame-aware mode or a packet-type name is used.
  `fprime` mode feeds `FpFramerDeframer` in both directions. `ccsds` mode feeds
  `SpaceDataLinkFramerDeframer` one fixed-size TM frame at a time on the downlink and
  splits the packets it returns with `SpacePacketSplitterFramerDeframer`; `fprime-gds`
  has no TC deframer, so the uplink is shaped raw. The deframers in `framing.py` only map
  what `fprime-gds` consumed and discarded back onto stream bytes, so every input byte
  leaves in exactly one unit. Packet types are read with the `fprime-gds`
  `FwPacketDescriptorType` (`fprime`) or `SpacePacketHeader` (`ccsds`) and named from its
  `ComCfg.Apid` enumeration; a deployment dictionary may be loaded to replace the defaults.
- **Consequences of the `fprime-gds` behaviour**: F Prime payloads of 4096 bytes or more
  are not frames; idle space packets are not counted; a packet spanning TM frames counts
  with the frame completing it; a TM frame out of virtual-channel sequence is still a
  frame, but a packet cut by the gap is not counted.
- **Fault decisions** are made when a unit arrives, from random generators derived from
  the seed, the direction and the fault kind. Changing one setting does not shift the
  random sequence of another.
- **Corruption** is either a bit-error rate applied to every forwarded bit, or a per-unit
  probability that flips a configured number of bits. Both can be active.
- **Latency** release times never decrease, which preserves order under jitter.
- **Window gate** is applied when a unit is due to be sent, so nothing leaves while the
  window is closed. `discard` throws due units away; `hold` keeps them queued.
- **Back-pressure**: when queued bytes reach `buffer_limit_bytes` the emulator stops
  reading that socket. A held window or a low rate therefore fills the sender's TCP
  buffer, as a stalled link would. The same applies while the far endpoint is not connected.
- **Rate limit**: token bucket in bits per second with a configurable burst. A unit larger
  than the burst is sent once the bucket is full and leaves it in debt.
- **Drop bursts**: a drop decided by `drop_prob` loses a run of 1 to `drop_burst_max`
  consecutive units, the length drawn uniformly from a generator of its own. Units inside a
  run take no drop decision, and units that `target_types` excludes neither end nor shorten
  it. The log gives `reason` `random` for the first unit of a run and `burst` for the rest.
  A run counts units, not time, so it continues after an idle link or a closed window. It
  ends early on a targeted unit that arrives while `drop_prob` is 0 and on a reseed, and a
  lower `drop_burst_max` shortens it to at most the new maximum.
- **Targeting**: `target_types` restricts drop and corruption to frames carrying a packet
  of a listed type; unframed data is then left untouched. The unit is still the frame: a
  TM frame carrying telemetry and events is lost whole when telemetry is targeted.
- **Framer resynchronisation**: a start word followed by an oversize length or a bad CRC
  is treated as unframed data; an incomplete frame older than `frame_timeout_s`, or cut
  short by a disconnect, is flushed as unframed so a false frame start cannot stall the link.

### Com windows

The window is open unless a schedule or an operator says otherwise. A schedule is a list
of open intervals measured from the moment it is loaded, optionally repeating. Each entry
may carry start and duration variation, drawn from a generator derived from the seed, the
entry index and the repetition number. `window open|close [seconds]` overrides the
schedule, for the given time or until `window auto`. Connections are never closed by the
window.

A pass plan is the other form of schedule: a document of dated passes
(`fprime-link-emulator-plan`), each with a start and end as ISO 8601 times with a UTC
offset. The same document is given to the operations team, which schedules flight activity
from it. The passes of a day are drawn from a generator derived from the seed and the
date, so a plan regenerated for a later range of days holds the same passes for the days
in common. Short passes are placed between the morning and evening passes; those that do
not fit with the minimum gap are dropped. A plan is evaluated against the wall clock at
each call, which is the one place the core reads it (`EmulatorCore.wall_clock`), because
a plan of several days must follow the clock flight software uses. A new seed does not
change a loaded plan.

Each pass is open-loop or closed-loop (`loop`) and may stop its radio before the planned
end (`radio_end`); the window closes at the radio stop. Open-loop is the plain closed
window: discard, connections kept, flight told nothing. After a closed-loop pass the plan
also reports the flight link down (`PassPlanSchedule.is_down`) until the next pass starts.
The window task then tells the flight endpoint to refuse its connection
(`Endpoint.set_allowed`): the current connection is closed, a listening endpoint closes
its listener and a connecting endpoint stops connecting, so flight software sees the loss
and cannot reconnect. The sender toward flight keeps polling its shaper while the link is
down, so data from the ground is discarded and nothing waits for the next pass. The link
is not down before the first pass of a plan, and never under an operator override. The
loop and radio stop come from a second generator (seed and date), so they do not disturb
the pass times.

### Control channel

Line-oriented text over TCP (loopback by default) or a Unix socket. One command per line,
one JSON object per reply (`{"ok": true, ...}` or `{"ok": false, "error": "..."}`).

| Command | Effect |
|---|---|
| `status` | Settings, window state, connections, counters |
| `get <dir>.<key>` | Read a setting (`dir` = `uplink` or `downlink`) |
| `set <dir>.<key> <value>` | Change a setting (`dir` may also be `both`) |
| `window open\|close [seconds]` / `window auto` | Override or return to the schedule |
| `schedule load <file>` / `schedule clear` / `schedule show` | Manage the schedule |
| `seed <integer>` | Reseed every generator |
| `stats reset` | Zero the counters |
| `help` / `shutdown` | List commands / stop the emulator |

Settings keys: `rate_bps`, `burst_bytes`, `latency_s`, `jitter_s`, `drop_prob`, `drop_burst_max`,
`corrupt_prob`, `corrupt_bits`, `ber`, `closed_action`, `target_types`.

The channel is unauthenticated: it is an operator console for a test bench. It binds to
loopback unless configured otherwise.

### Event log

One JSON object per line: UTC timestamp, monotonic seconds since start, event name,
direction and event fields. Events: `forward`, `drop`, `corrupt`, `hold`, `window`,
`connect`, `disconnect`, `command`, `schedule`, `seed`. `log_forwards: false` suppresses
the per-unit `forward` line for high-rate runs; counters are unaffected.

## Test Design

Unit tests (`tests/`), written from the requirements and this design:

| Test file | Requirements | Cases |
|---|---|---|
| `test_shaping.py` | LE-004–010, 013, 015, 018, 027, 028, 030, 032, 034, 039 | token bucket: long-run rate, burst, oversize unit, rate change, unlimited; transparency; latency and order under jitter; drop and corruption; drop bursts: length bound, seed, skipping untargeted frames; bit-error rate; type targeting; discard versus hold; hold release order; seed reproducibility; unit size limit; counters; logged events |
| `test_framing.py` | LE-029, 031, 033 | F Prime and TM frames: single, split and coalesced; packet types, several per TM frame; garbage before and between frames; bad CRC; oversize length; wrong spacecraft or virtual channel; packet spanning TM frames; fprime-gds type names; fprime-gds missing; stale partial flush; flush on source close |
| `test_schedule.py` | LE-016, 017, 019 | interval edges; repetition; seeded variation and reproducibility; override, timed override, return to schedule |
| `test_passplan.py` | LE-040–046 | loop and radio stop seeded, both loops drawn, early stops only on short and evening passes and inside the pass, pass times unchanged by the chances; bad loop, radio stop and chances rejected; the window closes at the radio stop and the link is down only after a closed-loop pass; every day has a morning and an evening pass and 0 to 3 short passes within the rule ranges and the gap; a day is the same in overlapping plans; short passes that do not fit are dropped; daylight-saving change; invalid rules and plans rejected; open only inside a pass by the wall clock; the core loads a plan and keeps it on a new seed; the command writes YAML and JSON the emulator reads |
| `test_config_control.py` | LE-019, 021–027 | YAML and JSON load; defaults; each invalid field rejected; loopback default; every command; invalid command, key and value leave state unchanged; event record format; forward suppression |
| `test_gds_plugin.py` | LE-037, 038 | registered as a `gds_app` plugin; no flight endpoint starts nothing; ground endpoint from the `ip` and `tcp-fast-server` adapters; explicit options passed on; adapter without a TCP server; each invalid option rejected |
| `test_conduct.py` | LE-048, 050–057, 060–063, 070, 071 | record with a cut last line; known issues: one thing and an issue per entry, event by name, failure by substring; trends: rise, limit date, too few samples, noise, constant, reset; report: window and history, each record judged once, known failure covered and counted, uncovered failure, restart with and without a disturbance that restarts, failed disturbance command, silent conductor, pass without a record by window, rising series with and without `fail`, waiting passes; stress plan: reproducible valid blocks within budget, share left alone, placed disturbances, silent and drain blocks, plan file contents, invalid rules; conductor with real processes: order and verdicts, missed, waiting, JUnit failures and observations, disturbance timing, samples, planner, ground start and stop, ground started again between passes only, stop on purpose, power; settings file read and invalid settings refused |

Integration tests (`tests/test_integration.py`), real sockets on loopback:

| Test | Requirements |
|---|---|
| Bytes pass both ways in each listener/connector combination | LE-001, 002 |
| Connector retries until the far end appears, and after it is lost | LE-003 |
| Closed window forwards nothing and both connections stay up | LE-011, 012 |
| Hold mode stops reading at the buffer limit, then delivers in order | LE-014, 015 |
| Control channel commands over a socket while data flows | LE-020–022 |
| Rate limit observed end to end | LE-005 |
| After an open-loop pass nothing is forwarded and both connections stay up | LE-044, 045 |
| After a closed-loop pass the flight connection closes and is refused, the ground connection stays, and at the next pass flight reconnects and receives nothing sent in the gap | LE-044, 045 |
| A window override restores a refused flight connection | LE-047 |
| The closed-loop drop is not propagated to the ground with `propagate_close` set | LE-044 |
| A flight endpoint that connects out is closed and does not reconnect until the next pass | LE-044 |
| A flight port taken in the gap is listened on again once it is free | LE-044 |

System check (manual, recorded in the README): the `Ref` deployment and `fprime-gds` with
the emulator between them; commands and telemetry pass, a closed window stops telemetry
without a disconnect, and held downlink is delivered when the window opens. LE-035 is met
by `examples/benchmark.py`.
