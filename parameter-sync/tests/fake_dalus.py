"""A small in-memory stand-in for the Dalus public API (v1), for the example's own tests.

It follows the documented contract only as far as the example uses it: bearer keys,
paging with `nextOffset`, exact `ids` reads with `notFound`, a branch `revision` that
changes on every write, and `expectedRevision` on writes (409 `revision_conflict`).
"""

import hashlib
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import parse_qs, urlparse

API_KEY = "dal_" + "k3yThatStraddlesTheErrorCutoffForRedaction"  # long enough to cross the 200-character cut


def literal_state(value):
    """What Dalus's writer stores for a value-only write (ArchitectureService.updateVariable)."""
    as_expression = lambda v: json.dumps(v, separators=(",", ":")) if isinstance(v, (str, list)) else (str(v).lower() if isinstance(v, bool) else repr(v) if isinstance(v, float) else str(v))
    state = {"value": value, "expression": as_expression(value), "dataType": "array" if isinstance(value, list) else "primitive"}
    if isinstance(value, list):
        state["arrayExpressions"] = [as_expression(v) for v in value]
    else:
        state["arrayExpressions"] = None
    return state


class FakeDalus:
    def __init__(self):
        self.model_id = str(uuid.uuid4())
        self.branches = [
            {"branchId": str(uuid.uuid4()), "name": "main", "slug": "main", "status": "active"},
            {"branchId": str(uuid.uuid4()), "name": "Release 1", "slug": "release-1", "status": "frozen"},
        ]
        self.main = self.branches[0]["branchId"]
        self.parts = [{"id": "part-power", "label": "Power subsystem"}]  # parts carry their name in `label`
        self.variables = {}
        self.part_variables = {"part-power": []}
        self.version = 0
        self.requests = []
        # Test hooks
        self.conflicts_before_write = 0  # answer this many writes with 409 revision_conflict (after a foreign edit)
        self.rate_limits = 0  # answer this many requests with 429
        self.fail_ids = set()  # variable ids whose update fails at execution
        self.page_size = 100
        self.lose_write_responses = 0  # apply a write but answer 503, as if the response was lost
        self.max_ids_response_chars = None  # refuse an `ids` read whose body would be longer, as Dalus does (400)
        self.stuck_next_offset = False  # a broken server that keeps answering the same nextOffset
        self.statuses = []
        self.echo_key_in_errors = False  # a broken gateway that quotes the Authorization header back
        self.raw_error_echoing_key = False  # ... in a long non-JSON body
        self.ignore_writes_to = set()  # variables whose writes report success but do not stick
        self.omit_revision = False  # a malformed model read
        self.max_body_bytes = 1048576  # PUBLIC_API_MAX_BODY_BYTES on this deployment
        self.max_operations = 100  # PUBLIC_API_MAX_OPERATIONS on this deployment
        self.redirect_to = None  # base URL every request is redirected to
        self.drop_model = False  # a model read without its model object
        self.listing_extra_model = None  # an extra "model" field added to listings
        self.raw_numbers = {}  # variable id -> the number text JavaScript would send for its value
        self.refuse_writes_without_details = False  # a 422 no_changes_applied with no details
        self.write_response_override = None  # raw bytes sent instead of the success body
        self.write_response_sticky = False  # ... on every write, not only the next one

    def add_variable(self, name, value, unit_name=None, prefix=None, part="part-power", **extra):
        var_id = str(uuid.uuid4())
        self.variables[var_id] = {"id": var_id, "name": name, "value": value, "unitName": unit_name, "prefix": prefix, **extra}
        self.part_variables.setdefault(part, []).append(var_id)
        return var_id

    def revision(self):
        state = json.dumps({"v": self.variables, "n": self.version}, sort_keys=True)
        return hashlib.sha256(state.encode()).hexdigest()

    def foreign_edit(self):
        """Someone else edits the branch: the revision changes."""
        self.version += 1

    # ---- server plumbing -------------------------------------------------------------
    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body, headers=None):
                fake.statuses.append(status)
                if isinstance(body, dict) and "model" in body and fake.drop_model:
                    body = {k: v for k, v in body.items() if k != "model"}
                if isinstance(body, dict) and "model" not in body and fake.listing_extra_model is not None:
                    body = dict(body, model=fake.listing_extra_model, revision="listing-" + str(len(fake.requests)))
                if fake.omit_revision and isinstance(body, dict):
                    body = {k: v for k, v in body.items() if k != "revision"}
                data = json.dumps(body)
                for var_id, text in fake.raw_numbers.items():
                    value = fake.variables.get(var_id, {}).get("value")
                    data = data.replace('"value": %s' % json.dumps(value), '"value": %s' % text)
                data = data.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def _error(self, status, code, message, headers=None, details=None):
                if fake.raw_error_echoing_key:
                    data = ("<html>" + "x" * 150 + " Authorization: " + self.headers.get("Authorization", "") + " " + "y" * 300 + "</html>").encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if fake.echo_key_in_errors:
                    message += " (got Authorization: %s)" % self.headers.get("Authorization")
                body = {"code": code, "message": message, "error": message, "requestId": "req-" + code}
                if details:
                    body["details"] = details
                self._send(status, body, headers)

            def _guard(self):
                fake.requests.append((self.command, self.path))
                if fake.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", fake.redirect_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return False
                if self.headers.get("Authorization") != "Bearer " + API_KEY:
                    self._error(401, "unauthorized", "Invalid API key")
                    return False
                if fake.rate_limits > 0:
                    fake.rate_limits -= 1
                    self._error(429, "rate_limited", "API rate limit exceeded", {"Retry-After": "0"})
                    return False
                return True

            def do_GET(self):
                if not self._guard():
                    return
                url = urlparse(self.path)
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                parts = url.path.strip("/").split("/")
                if parts == ["api", "v1", "models"]:
                    return self._send(200, {"models": [{"modelId": fake.model_id, "name": "Cubesat", "slug": "cubesat"}]})
                if len(parts) == 5 and parts[4] == "branches":
                    if parts[3] != fake.model_id:
                        return self._error(404, "not_found", "Model not found")
                    offset = int(query.get("offset", 0))
                    page = fake.branches[offset : offset + 1]  # one per page, to exercise paging
                    body = {"modelId": fake.model_id, "branches": page}
                    if offset + 1 < len(fake.branches):
                        body["nextOffset"] = offset + 1
                    return self._send(200, body)
                if len(parts) == 4:
                    if parts[3] != fake.model_id:
                        return self._error(404, "not_found", "Model not found")
                    if query.get("branchId") not in [b["branchId"] for b in fake.branches]:
                        return self._error(404, "not_found", "Branch not found")
                    collections = query.get("collections", "")
                    body = {"revision": fake.revision(), "model": {}}
                    if "ids" in query:
                        ids = query["ids"].split(",")
                        body["model"]["variables"] = [fake.variables[i] for i in ids if i in fake.variables]
                        body["notFound"] = [i for i in ids if i not in fake.variables]
                        if fake.max_ids_response_chars and len(json.dumps(body)) > fake.max_ids_response_chars:
                            return self._error(400, "invalid_request", "The response would exceed the size limit; request fewer ids")
                        return self._send(200, body)
                    if collections == "parts":
                        items = fake.parts
                    elif "partId" in query:
                        if query["partId"] not in fake.part_variables:
                            body["model"]["variables"] = []
                            body["notFound"] = [query["partId"]]
                            return self._send(200, body)
                        items = [fake.variables[i] for i in fake.part_variables[query["partId"]]]
                    else:
                        items = list(fake.variables.values())
                    terms = [t.lower() for t in query.get("modelSearchTerms", "").split(",") if t]
                    if terms:
                        items = [i for i in items if any(t in i.get("name", "").lower() for t in terms)]
                    offset = int(query.get("offset", 0))
                    body["model"][collections or "variables"] = items[offset : offset + fake.page_size]
                    if offset + fake.page_size < len(items):
                        body["nextOffset"] = offset if fake.stuck_next_offset else offset + fake.page_size
                    return self._send(200, body)
                self._error(404, "not_found", "Not found")

            def do_POST(self):
                if not self._guard():
                    return
                parts = urlparse(self.path).path.strip("/").split("/")
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if len(parts) != 7 or parts[6] != "changes" or parts[3] != fake.model_id:
                    return self._error(404, "not_found", "Not found")
                branch = next((b for b in fake.branches if b["branchId"] == parts[5]), None)
                if branch is None:
                    return self._error(404, "not_found", "Branch not found")
                if branch["status"] != "active":
                    return self._error(409, "branch_read_only", "The branch is read-only")
                if fake.conflicts_before_write > 0:
                    fake.conflicts_before_write -= 1
                    fake.foreign_edit()
                if "expectedRevision" in body and body["expectedRevision"] != fake.revision():
                    return self._error(409, "revision_conflict", "The branch changed since it was read")
                if length > fake.max_body_bytes:
                    return self._error(413, "payload_too_large", "Request body too large")
                if len(body["operations"]) > fake.max_operations:
                    return self._error(400, "invalid_request", "Too many operations (max %d)" % fake.max_operations)
                if fake.refuse_writes_without_details:
                    return self._error(422, "no_changes_applied", "No changes applied")
                applied, failed = [], []
                for index, op in enumerate(body["operations"]):
                    var_id = op["input"]["id"]
                    if op["operation"] != "updateAttributeUsage" or var_id not in fake.variables or var_id in fake.fail_ids:
                        failed.append({"index": index, "operation": op["operation"], "phase": "execution", "path": "operations.%d" % index, "message": "Variable %s not found" % var_id})
                        continue
                    if var_id not in fake.ignore_writes_to:
                        fake.variables[var_id].update(literal_state(op["input"]["value"]))
                    applied.append({"index": index, "action": "updated", "elementType": "AttributeUsage", "id": var_id})
                if not applied:
                    return self._error(422, "no_changes_applied", "No changes applied", details=failed)
                fake.version += 1
                if fake.lose_write_responses > 0:
                    fake.lose_write_responses -= 1
                    return self._error(503, "service_unavailable", "Could not confirm the guarded write. Read the branch before retrying.")
                if fake.write_response_override is not None:
                    data = fake.write_response_override
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    if not fake.write_response_sticky:
                        fake.write_response_override = None
                    return
                self._send(200, {
                    "status": "applied" if not failed else "partially_applied",
                    "appliedOperationCount": len(applied),
                    "totalOperationCount": len(body["operations"]),
                    "operations": applied,
                    "failedOperations": failed,
                })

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
