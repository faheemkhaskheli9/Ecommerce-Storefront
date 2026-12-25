"""Log format and optional error reporting, shared by the API and the email worker.

Nothing here may emit buyer data: exception messages are never logged or sent, because a SQLAlchemy error prints its
statement parameters.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone

EMAIL_PATTERN = re.compile(r"[^\s@=<>\"']+@[^\s@<>\"']+")
PHONE_PATTERN = re.compile(r"\+?\d[\d\s().-]{7,}\d")
LOG_FIELD = re.compile(r"(?:(\w+)=)?%([sd])")
TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
UNHANDLED_ERROR = "unhandled error"  # start of the log line for a 500; that error is reported on its own, with its stack


class JsonFormatter(logging.Formatter):
    """One JSON object per line. The `name=%s` pairs of a log call also become fields, so `route` or `request_id` can be
    searched without parsing the message."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        fields = LOG_FIELD.findall(record.msg) if isinstance(record.msg, str) else []
        if isinstance(record.args, tuple) and len(fields) == len(record.args):
            for (name, kind), value in zip(fields, record.args):
                if name:
                    entry.setdefault(name, int(value) if kind == "d" else value if isinstance(value, (int, float)) else str(value))
        if record.exc_info and record.exc_info[0]:
            entry["error"] = record.exc_info[0].__name__
        return json.dumps(entry, ensure_ascii=False)


def drop_exception_traces(record: logging.LogRecord) -> bool:
    """uvicorn prints the full trace, message included, of a 500 the app has already logged without buyer data."""
    return not record.exc_info


def configure_logging() -> None:
    """One basicConfig per process. Never log message bodies or exception text - both carry buyer data."""
    formatter = JsonFormatter() if os.getenv("LOG_FORMAT", "text").strip().lower() == "json" else logging.Formatter(TEXT_FORMAT)
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), handlers=[handler])
    # The app logs each request itself; uvicorn's own line repeats it with the raw path and query string.
    logging.getLogger("uvicorn.access").disabled = True
    if os.getenv("ENVIRONMENT", "development").lower() == "production":  # keep the trace for local debugging
        logging.getLogger("uvicorn.error").addFilter(drop_exception_traces)
    if isinstance(formatter, JsonFormatter):
        for uvicorn_handler in logging.getLogger("uvicorn").handlers:
            uvicorn_handler.setFormatter(formatter)


def scrub_text(value: str) -> str:
    return PHONE_PATTERN.sub("[phone]", EMAIL_PATTERN.sub("[email]", value))


def scrub_event(event: dict, _hint: dict | None = None) -> dict | None:
    """Rebuilds an error report from a short list of safe fields. Request data, headers, user, local variables,
    breadcrumbs and exception messages are left out by not being copied, so a new SDK field cannot leak."""
    logentry = event.get("logentry") or {}
    message = str(logentry.get("formatted") or logentry.get("message") or "")
    if message.startswith(UNHANDLED_ERROR):
        return None
    safe = {key: event[key] for key in ("event_id", "timestamp", "level", "logger", "platform", "release", "environment", "sdk") if key in event}
    if message:
        safe["logentry"] = {"message": scrub_text(message)}
    if event.get("tags"):
        safe["tags"] = {key: value for key, value in dict(event["tags"]).items() if key in ("request_id", "route", "method")}
    exceptions = []
    for item in (event.get("exception") or {}).get("values") or []:
        frames = [
            {key: frame[key] for key in ("filename", "module", "function", "lineno", "in_app") if key in frame}
            for frame in (item.get("stacktrace") or {}).get("frames") or []
        ]
        exceptions.append({"type": item.get("type"), "module": item.get("module"), "stacktrace": {"frames": frames}})
    if exceptions:
        safe["exception"] = {"values": exceptions}
    return safe


def drop_telemetry(_item: dict, _hint: dict | None = None) -> None:
    return None


def configure_error_reporting(release: str = "", **options) -> bool:
    """Reports ERROR log lines and unhandled errors to a Sentry-compatible service. Off unless SENTRY_DSN is set."""
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger

    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("ENVIRONMENT", "development"),
        release=release or None,
        before_send=scrub_event,
        # Separate streams that never pass through before_send, so nothing may leave by them.
        before_send_log=drop_telemetry,
        before_send_metric=drop_telemetry,
        before_send_span=drop_telemetry,
        auto_session_tracking=False,
        max_breadcrumbs=0,
        server_name="",
        # Only log lines and report_error(): the framework integrations attach request data.
        default_integrations=False,
        auto_enabling_integrations=False,
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=None)],
        **options,
    )
    ignore_logger("uvicorn.error")
    return True


def report_error(error: Exception, **tags: str) -> None:
    if not os.getenv("SENTRY_DSN", "").strip():
        return
    import sentry_sdk

    with sentry_sdk.new_scope() as scope:
        for key, value in tags.items():
            scope.set_tag(key, value)
        sentry_sdk.capture_exception(error)
