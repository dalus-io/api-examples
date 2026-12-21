"""A small in-memory stand-in for the Dalus public API (v1), for this example's own tests.

It follows the documented read contract as far as the example uses it: bearer keys, the model and
branch listings, single-collection reads paged with `limit` and `nextOffset`, a branch `revision`
that changes with every edit, parts that own variables through `attributeIds`, and `valueStatus`.
"""

import hashlib
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import parse_qs, urlparse

API_KEY = "dal_" + "k3yThatShouldNeverAppearInAnyOutput"


class FakeDalus:
    def __init__(self):
        self.model_id = str(uuid.uuid4())
        self.branches = [
            {"branchId": str(uuid.uuid4()), "name": "main", "slug": "main", "status": "active"},
            {"branchId": str(uuid.uuid4()), "name": "Release 1", "slug": "release-1", "status": "frozen"},
        ]
        self.main = self.branches[0]["branchId"]
        self.parts = []
        self.variables = {}
        self.version = 0
        self.requests = []
        # Test hooks
        self.max_page_size = 500  # the documented maximum `limit`
        self.edit_after_requests = None  # (n, times): an edit lands after the n-th model read, `times` times
        self.rate_limits = 0  # answer this many requests with 429
        self.unavailable = 0  # answer this many requests with 503
        self.empty_last_page = False  # a broken server: the page after the first is empty and final
        self.deep_next_offset = False  # a broken server: nextOffset nested 200 arrays deep
        self.skip_on_next_offset = 0  # a broken server: nextOffset jumps past this many elements
        self.edit_action = None  # what a scheduled edit changes, beyond the revision
        self.redirect_to = None
        self.echo_key_in_errors = False  # a broken gateway that quotes the Authorization header back
        self.stuck_next_offset = False
        self.omit_revision = False
        self.branch_values = {}  # branchId -> {variable id: value} that differs from main
        self.branch_parts = {}  # branchId -> parts list that differs from main
        self.error_body = None  # raw body for every error response
        self.truncated_errors = 0  # answer this many requests with a 503 whose body is cut short
        self.empty_page_with_next = False  # a broken server: an empty page that still has nextOffset
        self.drop_collection_key = False  # a model read whose model object lacks the collection
        self.drip_seconds = None  # send a response one byte at a time, this far apart
        self.drip_errors = False  # ... only error responses
        self.duplicate_variable = None  # a variable id sent twice

    def add_part(self, label, part_id=None):
        part = {"id": part_id or str(uuid.uuid4()), "label": label, "attributeIds": []}
        self.parts.append(part)
        return part["id"]

    def add_variable(self, name, value, unit_name=None, prefix=None, part=None, **extra):
        var_id = extra.pop("id", None) or str(uuid.uuid4())
        variable = {"id": var_id, "name": name, "unitName": unit_name, "prefix": prefix, **extra}
        if value is not None:
            variable["value"] = value
        self.variables[var_id] = variable
        if part is not None:
            next(p for p in self.parts if p["id"] == part)["attributeIds"].append(var_id)
        return var_id

    def set_value(self, var_id, value):
        self.variables[var_id]["value"] = value
        self.version += 1

    def revision(self):
        state = json.dumps({"v": self.variables, "p": self.parts, "b": self.branch_values, "bp": self.branch_parts, "n": self.version}, sort_keys=True)
        return hashlib.sha256(state.encode()).hexdigest()[:16]

    def model_reads(self):
        return [path for method, path in self.requests if path.startswith("/api/v1/models/" + self.model_id + "?")]

    # ---- server plumbing -------------------------------------------------------------
    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body, headers=None):
                if fake.omit_revision and isinstance(body, dict):
                    body.pop("revision", None)
                data = json.dumps(body).encode()
                if fake.deep_next_offset and b'"nextOffset": ' in data:
                    data = data.replace(b'"nextOffset": ', b'"nextOffset": ' + b"[" * 200 + b"1" + b"]" * 200 + b', "x": ', 1)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if fake.drip_seconds is None or (fake.drip_errors and status < 400):
                    self.wfile.write(data)
                    return
                for i in range(len(data)):
                    try:
                        self.wfile.write(data[i : i + 1])
                        self.wfile.flush()
                    except OSError:
                        return
                    time.sleep(fake.drip_seconds)

            def _error(self, status, code, message, headers=None):
                if fake.error_body is not None:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(fake.error_body)))
                    for key, value in (headers or {}).items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(fake.error_body)
                    return
                if fake.echo_key_in_errors:
                    message += " (got Authorization: %s)" % self.headers.get("Authorization")
                self._send(status, {"code": code, "message": message, "requestId": "req-" + code}, headers)

            def do_GET(self):
                fake.requests.append(("GET", self.path))
                if fake.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", fake.redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != "Bearer " + API_KEY:
                    return self._error(401, "unauthorized", "Invalid API key")
                if fake.truncated_errors > 0:
                    fake.truncated_errors -= 1
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"code": "unav')
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if fake.unavailable > 0:
                    fake.unavailable -= 1
                    return self._error(503, "service_unavailable", "Try again", {"Retry-After": "0"})
                if fake.rate_limits > 0:
                    fake.rate_limits -= 1
                    return self._error(429, "rate_limited", "API rate limit exceeded", {"Retry-After": "0"})
                url = urlparse(self.path)
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                parts = url.path.strip("/").split("/")
                if parts == ["api", "v1", "models"]:
                    return self._send(200, {"models": [{"modelId": fake.model_id, "name": "Cubesat bus", "slug": "cubesat-bus"}]})
                if len(parts) == 5 and parts[:3] == ["api", "v1", "models"] and parts[4] == "branches":
                    if parts[3] != fake.model_id:
                        return self._error(404, "not_found", "Model not found")
                    offset = int(query.get("offset", 0))
                    body = {"modelId": fake.model_id, "branches": fake.branches[offset : offset + 1]}
                    if offset + 1 < len(fake.branches):
                        body["nextOffset"] = offset + 1
                    return self._send(200, body)
                if len(parts) == 4 and parts[:3] == ["api", "v1", "models"]:
                    if parts[3] != fake.model_id:
                        return self._error(404, "not_found", "Model not found")
                    if query.get("branchId") not in [b["branchId"] for b in fake.branches]:
                        return self._error(404, "not_found", "Branch not found")
                    collections = query.get("collections", "")
                    if collections not in ("parts", "variables"):
                        return self._error(400, "invalid_request", "This fake serves one collection at a time")
                    limit = int(query.get("limit", 100))
                    if limit > 500:
                        return self._error(400, "invalid_request", "limit is at most 500")
                    body = {"revision": fake.revision(), "model": {}}
                    overrides = fake.branch_values.get(query["branchId"], {})
                    items = fake.branch_parts.get(query["branchId"], fake.parts) if collections == "parts" else [self._public(dict(v, value=overrides.get(v["id"], v.get("value")))) for v in fake.variables.values()]
                    offset = int(query.get("offset", 0))
                    size = min(limit, fake.max_page_size)
                    body["model"][collections] = items[offset : offset + size]
                    if offset + size < len(items):
                        body["nextOffset"] = offset if fake.stuck_next_offset else offset + size
                    if "nextOffset" in body:
                        body["nextOffset"] += fake.skip_on_next_offset
                    if fake.empty_last_page and offset > 0:
                        body["model"][collections] = []
                        body.pop("nextOffset", None)
                    if fake.empty_page_with_next:
                        body["model"][collections] = []
                        body["nextOffset"] = offset + 1
                    if fake.duplicate_variable and collections == "variables":
                        twin = dict(fake.variables[fake.duplicate_variable], name="twin")
                        body["model"]["variables"] = body["model"]["variables"] + [self._public(twin)]
                    if fake.drop_collection_key:
                        body["model"] = {}
                    # The edit lands after this read was answered from the old state (serialised first, so
                    # an edit in place cannot leak into it) but before the answer goes out, so the client's
                    # next read always sees it.
                    body = json.loads(json.dumps(body))
                    if fake.edit_after_requests is not None:
                        n, times = fake.edit_after_requests
                        if len(fake.model_reads()) >= n and times > 0:
                            fake.version += 1
                            if fake.edit_action:
                                fake.edit_action()
                            fake.edit_after_requests = (len(fake.model_reads()) + 1, times - 1)
                    return self._send(200, body)
                self._error(404, "not_found", "Not found")

            @staticmethod
            def _public(variable):
                # unitName and prefix are always present, null included; other null fields are left out.
                return {k: v for k, v in variable.items() if v is not None or k in ("unitName", "prefix")}

        class Server(ThreadingHTTPServer):
            def server_bind(self):
                # Skip HTTPServer's reverse DNS lookup of the host name, which can take seconds.
                TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]

        self.server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
