"""MQTT source: subscribes in on_connect (so a reconnect resubscribes), reconnects by itself and
only queues raw payloads, so the network thread never blocks (doc/architecture.md §6). QoS 1
messages are acknowledged later, by whoever made their data safe (doc/persistent-session.md)."""

import contextlib
import logging
import queue
import ssl
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.reasoncodes import ReasonCode

from ..config import Settings
from ..kitlog import looks_like_log
from .acks import Ack, AckTracker

log = logging.getLogger("emon2influx")

Message = tuple[bytes, datetime, Ack | None]


class MqttSource:
    def __init__(
        self,
        settings: Settings,
        messages: "queue.Queue[Message]",
        on_drop: Callable[[], None],
        logs: "queue.Queue[Message] | None" = None,
        on_log_drop: Callable[[], None] = lambda: None,
        on_redelivery: Callable[[], None] = lambda: None,
    ) -> None:
        self.settings = settings
        self.messages = messages
        self.on_drop = on_drop
        self.logs = logs
        self.on_log_drop = on_log_drop
        self.on_redelivery = on_redelivery
        self._receiving = True
        self.client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=settings.mqtt_client_id,
            clean_session=settings.mqtt_clean_session,
            manual_ack=True,
        )
        self.acks = AckTracker(self.client.ack)
        if settings.mqtt_username:
            self.client.username_pw_set(settings.mqtt_username, settings.mqtt_password)
        if settings.mqtt_tls:
            self.client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def start(self) -> None:
        log.info(
            "connecting to MQTT broker %s:%d as %s",
            self.settings.mqtt_host,
            self.settings.mqtt_port,
            self.settings.mqtt_client_id,
        )
        self.client.connect_async(self.settings.mqtt_host, self.settings.mqtt_port, keepalive=30)
        self.client.loop_start()

    def stop_receiving(self) -> None:
        """New messages are ignored and not acknowledged; the connection stays up for acks.
        Never unsubscribe: the broker would stop queuing for a persistent session."""
        self._receiving = False

    def stop(self) -> None:
        self.client.disconnect()
        self.client.loop_stop()

    def is_connected(self) -> bool:
        return self.client.is_connected()

    def _on_connect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason: ReasonCode, properties: Any
    ) -> None:
        if reason.is_failure:
            log.error("MQTT connection refused: %s", reason)
            return
        client.subscribe(self.settings.mqtt_topic, qos=self.settings.mqtt_qos)
        log.info("connected to MQTT broker; subscribed to %s", self.settings.mqtt_topic)

    def _on_disconnect(
        self, client: mqtt.Client, userdata: Any, flags: Any, reason: ReasonCode, properties: Any
    ) -> None:
        self.acks.connection_lost()
        if reason.is_failure:
            log.error("MQTT connection lost (%s); reconnecting", reason)
        else:
            log.info("disconnected from MQTT broker")

    def _on_message(self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage) -> None:
        if not self._receiving:
            return
        if message.dup:
            self.on_redelivery()
        payload = bytes(message.payload)
        item = (payload, datetime.now(UTC), self.acks.received(message.mid, message.qos))
        if self.logs is not None and looks_like_log(payload):
            # Own bounded queue: a burst of kit logs can never push out meter data.
            self._put(self.logs, item, self.on_log_drop)
        else:
            self._put(self.messages, item, self.on_drop)

    @staticmethod
    def _put(target: "queue.Queue[Message]", item: Message, on_drop: Callable[[], None]) -> None:
        try:
            target.put_nowait(item)
        except queue.Full:
            # Drop the oldest so the newest data keeps flowing; counted in the summary.
            with contextlib.suppress(queue.Empty):
                target.get_nowait()
            on_drop()
            try:
                target.put_nowait(item)
            except queue.Full:
                on_drop()
