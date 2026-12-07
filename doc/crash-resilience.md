# Crash resilience (design)

Status: **approved (2026-12-07), implemented in #7.**

Goal: one unexpected error while processing a single message must not stop the parser for all
kits, and when something does go wrong the cause must be traceable from the log files and the
quarantine.

## 1. Current behaviour

| Situation                                   | What happens today                                                                                               |
| ------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| Process exits (crash, SIGTERM)              | systemd restarts it after 5 s (`Restart=always`, `RestartSec=5`); the queue is drained and the last batch flushed |
| InfluxDB or network down                    | Batches go to the spool (about three weeks by default); the writer thread catches every error and logs it        |
| `RejectedMessage` in `Pipeline.process`     | Counted, logged within the rate limit, raw message quarantined; processing continues                             |
| **Any other exception in `Pipeline.process`** | Leaves `Worker.run`, stops the whole service. Traceback only on stderr (journald)                              |
| Hung process (no crash)                     | Not noticed by systemd; `health.json` is only read by the updater at install time                                |

The marked row is the gap. A bug in a decoder or in the telegram parser, or a telegram of an
unexpected shape, raises something that is not a `RejectedMessage`. All kits stop together for
the restart gap and their messages in that gap are lost. The offending message is not
quarantined, so it is hard to reproduce. If one kit repeats that message every 20 s the service
restarts about every 20 s (a restart loop, not an endless replay: `MQTT_CLEAN_SESSION` defaults
to true).

Once issue #4 acknowledges messages after processing, this matters more: a message that raises
must still be acknowledged after it is quarantined, or the broker redelivers it forever. The
catch below is therefore a prerequisite for #4.

## 2. Design

### 2.1 Catch per message in the pipeline

`Pipeline.process` gets a second handler next to `RejectedMessage`:

```python
except Exception as error:  # a bug or an unexpected shape must not stop all kits
    self.metrics.incr("rejected")
    event = ErrorEvent(Category.INTERNAL, f"{type(error).__name__}: {error}",
                       signature=signature.value if signature else None,
                       traceback=traceback.format_exc())
    self.reporter.report(event, raw=raw, quarantine=True)
    return []
```

- It lives in the pipeline, not in the worker, so `run` and `drain` (shutdown) are covered by the
  same code and the `messages`/`rejected` counters stay consistent.
- New category `Category.INTERNAL = "internal"`. It appears in the hourly summary as
  `errors={internal: N}`, so no separate counter is needed. The `crashed` counter named in the
  issue is replaced by this category.
- `ErrorEvent` gets an optional `traceback: str | None`. `ErrorLog` writes it when the event is
  logged in full, so the traceback ends up in `errors.log`. The existing rate limiter (per kit
  and category, per clock hour) applies: a kit that repeats the failure is logged in full a
  limited number of times per hour and then only counted. The quarantine keeps the raw message.
- Only `Exception` is caught. `KeyboardInterrupt`, `SystemExit` and `MemoryError` still end the
  process, as do startup and configuration errors (before the loop starts); systemd restarts it.

### 2.2 The rest of the worker loop

`Worker.run` also calls `summary.maybe_report()` and `health.maybe_write()` every second. A
failure there (for example a full disk while writing `health.json`) currently ends the service
too. Both calls are wrapped: `log.exception` once per failing call site per hour, loop continues.
(To be checked in the implementation: whether `HealthReporter.write` already handles `OSError`.)

### 2.3 Systemd watchdog

A hung process, for example a deadlock or a parser stuck in a loop, is not a crash and is not
restarted. A watchdog covers it:

- Unit: `WatchdogSec=120`, `NotifyAccess=main` (type stays `simple`).
- The parser sends `WATCHDOG=1` to the socket in `$NOTIFY_SOCKET` (an `AF_UNIX` datagram; the
  unit already allows `AF_UNIX`). No new dependency: a few lines with the `socket` module, a
  no-op when `NOTIFY_SOCKET` is not set (development, tests).
- The ping is sent from `Worker.run`, once per loop iteration at most every 30 s (next to the
  health write). The loop iterates at least once per second even without messages
  (`queue.get(timeout=1.0)`), so a quiet broker does not trigger the watchdog; a message that
  hangs inside the pipeline does.
- On expiry systemd kills the process (SIGABRT, so Python can print the thread stacks if
  `faulthandler` is enabled in `__main__`) and restarts it. The reason is in journald.

This is the only part with a real trade-off (a false positive restarts a healthy service), so it
is optional. It is **not** needed for the goal of the issue; recommended: build 2.1 and 2.2 first,
add 2.3 in the same issue only if approved.

## 3. Where to find the cause afterwards

| What you want to know                 | Where                                                                |
| ------------------------------------- | -------------------------------------------------------------------- |
| That something went wrong             | Hourly summary: `errors={internal: N}` (`emon2influx-parser.log`)    |
| What exception, in which code         | `errors.log`: category `internal`, message, full traceback           |
| The message that caused it            | `quarantine.jsonl`: the raw message plus the event                   |
| Process-level failures (startup, OOM) | `journalctl -u emon2influx-parser`                                   |

## 4. Tests

- Pipeline with a decoder or parser that raises `ValueError`: returns `[]`, quarantine entry
  exists, `errors.log` contains the traceback, `errors={internal: 1}`, and the next message is
  processed normally.
- `Worker.run` and `Worker.drain` with such a message: no exception escapes, later messages are
  still written.
- Rate limit: the same failing kit repeated beyond the limit is counted but not logged in full;
  the process does not exit.
- A failing `health.maybe_write` or `summary.maybe_report` does not end `Worker.run` (2.2).
- Watchdog (if approved): the notify helper writes `WATCHDOG=1` to a temporary Unix socket and is
  a no-op without `NOTIFY_SOCKET`.
- Existing tests pass unchanged; `Category` is listed in the fields/error documentation check.

## 5. Documentation

`doc/architecture.md`: §6 (lifecycle: what is caught, what still stops the process), §8
(diagnostics: the `internal` category and where the traceback goes) and, if 2.3 is approved,
§11 (the unit file).

## 6. Decisions

1. The watchdog (2.3) is built in this issue.
2. `WatchdogSec=120`; the ping is sent at most every 30 s.
3. `HealthReporter.write` already handles `OSError` itself; the wrapper in 2.2 covers any other exception.
