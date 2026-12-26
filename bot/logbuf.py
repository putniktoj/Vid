import logging
from collections import deque
from . import config

BUF: deque = deque(maxlen=400)


class RingHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            if config.BOT_TOKEN:
                msg = msg.replace(config.BOT_TOKEN, "***")
            BUF.append((record.levelname, msg))
        except Exception:
            pass
