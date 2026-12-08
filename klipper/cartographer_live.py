"""Klipper extra that publishes the Cartographer sample stream to API clients.

Installed by `python3 web_diagnostics.py --install-extra`, or by hand: copy to
klipper/klippy/extras/cartographer_live.py, add [cartographer_live] to
printer.cfg, then RESTART.

It adds one API endpoint on Klipper's unix socket:

    {"id": 1, "method": "cartographer_live/subscribe",
     "params": {"response_template": {"key": "carto"}}}

After that the client receives, about 20 times a second,

    {"key": "carto", "params": {"samples": [[time, frequency, temperature,
                                             x, y, z, raw_count], ...]}}

The probe is only asked to stream at full rate while a client is connected.
No stream session is opened, so the samples are not kept in memory and a bad
coil reading is reported to the client rather than shutting Klipper down.
"""

import logging

FIELDS = ["time", "frequency", "temperature", "x", "y", "z", "raw_count"]
MAX_PENDING = 20000      # samples held for a stalled client before the oldest are dropped
FULL_RATE_MIN = 100      # samples/second below which the stream is taken to be switched off


class CartographerLive:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.interval = config.getfloat("batch_interval", 0.05, minval=0.02, maxval=1.0)
        self.clients = {}
        self.pending = []
        self.mcu = None
        self.listening = False
        self.window_start = 0.0
        self.window_count = 0
        self.timer = self.reactor.register_timer(self._flush)
        webhooks = self.printer.lookup_object("webhooks")
        webhooks.register_endpoint("cartographer_live/subscribe", self._handle_subscribe)

    # -- API ------------------------------------------------------------------------
    def _handle_subscribe(self, web_request):
        carto = self.printer.lookup_object("cartographer", None)
        mcu = getattr(carto, "mcu", None)
        if mcu is None or not hasattr(mcu, "register_callback"):
            raise web_request.error("The [cartographer] plugin is not loaded, or is too old to stream.")
        self.mcu = mcu
        cconn = web_request.get_client_connection()
        self.clients[cconn] = web_request.get_dict("response_template", {})
        if not self.listening:
            self.listening = True
            self.pending = []
            mcu.register_callback(self._on_sample)
            self._set_streaming(True)
            now = self.reactor.monotonic()
            self.window_start, self.window_count = now, 0
            self.reactor.update_timer(self.timer, now + self.interval)
        web_request.send({"fields": FIELDS, "batch_interval": self.interval})

    # -- samples --------------------------------------------------------------------
    def _on_sample(self, sample):
        pos = sample.position
        self.pending.append((
            round(sample.time, 5), round(sample.frequency, 2), round(sample.temperature, 2),
            None if pos is None else round(pos.x, 4),
            None if pos is None else round(pos.y, 4),
            None if pos is None else round(pos.z, 4),
            sample.raw_count,
        ))
        if len(self.pending) > MAX_PENDING:
            del self.pending[:MAX_PENDING // 2]

    def _flush(self, eventtime):
        for cconn in [c for c in self.clients if c.is_closed()]:
            del self.clients[cconn]
        if not self.clients:
            self._stop()
            return self.reactor.NEVER
        batch, self.pending = self.pending, []
        if batch:
            self.window_count += len(batch)
            for cconn, template in list(self.clients.items()):
                msg = dict(template)
                msg["params"] = {"samples": batch}
                cconn.send(msg)
        # A scan or CARTOGRAPHER_STREAM that finishes switches the stream off again
        if eventtime - self.window_start >= 1.0:
            if self.window_count < FULL_RATE_MIN and not self._sessions_active():
                self._set_streaming(True)
            self.window_start, self.window_count = eventtime, 0
        return eventtime + self.interval

    def _stop(self):
        if not self.listening:
            return
        self.listening = False
        self.pending = []
        try:
            self.mcu.unregister_callback(self._on_sample)
        except Exception:
            logging.exception("cartographer_live: could not unregister")
        if not self._sessions_active():
            self._set_streaming(False)

    # -- probe ----------------------------------------------------------------------
    def _sessions_active(self):
        stream = getattr(self.mcu, "_stream", None)
        return bool(getattr(stream, "sessions", None))

    def _set_streaming(self, enable):
        if self.printer.is_shutdown():
            return
        try:
            if enable:
                self.mcu.start_streaming()
            else:
                self.mcu.stop_streaming()
        except Exception as e:  # probe disconnected or not yet configured
            logging.info("cartographer_live: stream %s failed: %s", "start" if enable else "stop", e)


def load_config(config):
    return CartographerLive(config)
