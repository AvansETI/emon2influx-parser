# Persistent session and acknowledge after processing (#4)

Status: approved 2026-12-27, built; not yet tried against a broker.

## 1. Now

`MQTT_CLEAN_SESSION` defaults to true, so the broker keeps nothing while the parser is down. paho acknowledges a QoS 1
message as soon as `on_message` returns, while the message is only in an in-memory queue. A crash, or a full queue, loses
it.

## 2. Design

### 2.1 Acknowledge when the data is safe

The client uses `manual_ack=True` (paho 2.x). A QoS 1 message is acknowledged only when:

| Case | Acknowledged when |
|---|---|
| Written to InfluxDB | the write succeeded |
| InfluxDB not reachable | the batch is in the spool (synced to disk) |
| InfluxDB rejects the data | it is in the quarantine file |
| Rejected or failing in the pipeline | after it is quarantined or counted |
| Spool write fails (disk full) | not yet; the batch stays in memory and is tried again (at most 100 000 lines) |
| QoS 0 | never; unchanged |

MQTT requires acknowledgements in the order of receipt, so every message goes through the sink, also one without points:
the sink keeps `(lines, ack)` entries and calls `ack` after the batch with those lines is safe. A message that spans a
batch border is acknowledged after its last line.

An acknowledgement that belongs to a previous connection is not sent; the broker delivers that message again, and the
idempotent write (#3) makes it one point. Kit event logs follow the same rule.

### 2.2 Bounded work

The broker sends at most `max_inflight_messages` unacknowledged messages, so the in-memory queue (10 000, logs 500) cannot
fill with QoS 1 messages. Drop-oldest remains for QoS 0. A dropped QoS 1 message is not acknowledged.

### 2.3 Stop

Order: process what was received, close the sink (write or spool, acknowledge), then disconnect. The parser never
unsubscribes, so the broker keeps queuing. What is not acknowledged is delivered again after the start.

### 2.4 Settings

`MQTT_CLEAN_SESSION` keeps the default `true`, so that a test or dry-run instance does not leave a queue on the broker.
Production sets `false`, with `MQTT_QOS=1` and an `MQTT_CLIENT_ID` that is unique per instance (two sites: see
`high-availability.md`).

### 2.5 Broker (documented here, configured elsewhere)

| Mosquitto setting | Value | Why |
|---|---|---|
| `persistence` | `true` | queues survive a broker restart |
| `max_queued_messages` | kits × 3 per minute × outage minutes, e.g. 20000 | default 1000 is too low for more than a few kits |
| `max_inflight_messages` | 100 | the default 20 slows down emptying a backlog |
| `persistent_client_expiration` | e.g. `7d` | removes sessions of instances that are gone |

### 2.6 Health

`health.json` and the summary get `unacked`, `redelivered` (DUP) and `oldest_unacked_s`.

## 3. Limits

A message that stops the whole process (for example by running out of memory) is delivered again after the restart.
Exceptions in the pipeline are already caught and quarantined (#7), so this is not handled separately.

## 4. Tests

Unit tests: no acknowledgement before write or spool, order, batch border, spool failure, poison message, old connection,
stop order, `clean_session=true` with QoS 0. With a local Mosquitto: parser stopped for 10 minutes, `kill -9` between
receive and write, two client ids.
