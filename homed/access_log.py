"""Access records must never contain OAuth query strings or cookie values."""
from werkzeug.serving import WSGIRequestHandler


class SafeRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        # Strip queries for every path, including encoded auth paths and 404s.
        # Keep percent escapes intact and never fall back to raw requestline.
        path = getattr(self, "path", "-").split("?", 1)[0].split("#", 1)[0]
        message = f'{getattr(self, "command", "-")} {path} {getattr(self, "request_version", "-")}'
        self.log("info", '"%s" %s %s', message.translate(self._control_char_table), code, size)

    def log_error(self, format, *args):
        # HTTP parser diagnostics can embed raw request lines and header values.
        # The separate sanitized access record retains the response status.
        self.log("error", "HTTP request error (request details omitted)")
