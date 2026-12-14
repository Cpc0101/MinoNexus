import logging
import os
import threading
from datetime import datetime
import contextvars

current_run_id = contextvars.ContextVar("run_id", default=None)
current_flow_id = contextvars.ContextVar("flow_id", default=None)
current_node_id = contextvars.ContextVar("node_id", default=None)

RESET = "\033[0m"
RED = "\033[91m"
YELLOW = "\033[93m"
WHITE = "\033[37m"
LIGHT_WHITE = "\033[97m"

class LogFormatter(logging.Formatter):
    def format(self, record):
        date_str = datetime.now().strftime("%m-%d %H:%M:%S.") + datetime.now().strftime("%f")[:3]
        process_id = os.getpid()
        thread_id = threading.get_ident()
        level = record.levelname[0]
        tag = getattr(record, 'tag', 'default_tag')

        if level == 'D': color = WHITE
        elif level == 'I': color = LIGHT_WHITE
        elif level == 'W': color = YELLOW
        elif level == 'E': color = RED
        else: color = RESET

        from mino_nexus.core.secret_redaction import sanitize
        return sanitize(f"{color}{date_str}  {process_id}  {thread_id} {level} {tag}: {record.getMessage()}{RESET}")

logger = logging.getLogger("MinoNexus")
logger.setLevel(logging.DEBUG)
logger.propagate = False
if not logger.handlers:
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(LogFormatter())
    logger.addHandler(console_handler)

for _noisy in ("huggingface_hub", "urllib3", "httpx", "filelock", "open_clip"):
    logging.getLogger(_noisy).setLevel(logging.ERROR)

class SLog:
    _db_write_callback = None

    @classmethod
    def set_log_callback(cls, callback):
        cls._db_write_callback = callback

    @classmethod
    def _log(cls, level, tag, message):
        extra = {'tag': tag}
        if level == 'debug': logger.debug(message, extra=extra)
        elif level == 'info': logger.info(message, extra=extra)
        elif level == 'warning': logger.warning(message, extra=extra)
        elif level == 'error': logger.error(message, extra=extra)

        run_id = current_run_id.get()
        if cls._db_write_callback and run_id:
            try:
                flow_id = current_flow_id.get()
                node_id = current_node_id.get()
                cls._db_write_callback(run_id, flow_id, node_id, level.upper(), tag, message)
            except Exception:
                pass

    @staticmethod
    def d(tag, message): SLog._log('debug', tag, message)
    @staticmethod
    def i(tag, message): SLog._log('info', tag, message)
    @staticmethod
    def w(tag, message): SLog._log('warning', tag, message)
    @staticmethod
    def e(tag, message): SLog._log('error', tag, message)
