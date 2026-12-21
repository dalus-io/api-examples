#!/usr/bin/env python3
"""Read parameters from a Dalus model live, where your code uses them.

Uses the Dalus public API (v1, alpha), read only. Nothing is copied into your repository: each run
reads the current values of the branch once, then answers every lookup from that one consistent read.

    from dalus_live import Dalus

    dalus = Dalus.from_env()  # DALUS_API_URL, DALUS_API_KEY, DALUS_MODEL, optional DALUS_BRANCH
    capacity = dalus.parameter("battery_capacity", part="Power subsystem", unit="watt hour").value

Run it as a script to find names:  models | branches | list [--search text] | get NAME [--part PART]

Python 3.9+, standard library only.
"""

import argparse
import difflib
import http.client
import ipaddress
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

USER_AGENT = "dalus-live-parameters-example/1.0"
PAGE_SIZE = 500  # the largest `limit` the API accepts; fewer pages means fewer reads of the model
MAX_RETRY_AFTER_SECONDS = 60
MAX_TRANSIENT_RETRIES = 3
MAX_READ_ATTEMPTS = 4  # the first read and up to 3 restarts
REQUEST_TIMEOUT_SECONDS = 60  # the longest wait for the next bytes
RESPONSE_DEADLINE_SECONDS = 300  # the longest a whole response may take, however it trickles in
MAX_SAFE_INTEGER = 2 ** 53 - 1  # Dalus numbers are JavaScript doubles
NON_FINITE = {"Infinity": math.inf, "-Infinity": -math.inf, "NaN": math.nan}
EXIT_OK, EXIT_ERROR = 0, 2


class DalusError(Exception):
    """Every error this module raises."""


class ConfigError(DalusError):
    pass


class NotFound(DalusError, LookupError):
    pass


class AmbiguousName(DalusError, LookupError):
    pass


class UnitMismatch(DalusError, ValueError):
    pass


class StaleValue(DalusError):
    """Dalus could not recalculate this formula or one of its inputs, so the value may be out of date."""


class ApiError(DalusError):
    def __init__(self, status, body, secret=None, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        self.body = body if isinstance(body, dict) else {}
        text_field = lambda key: self.body.get(key) if isinstance(self.body.get(key), str) else None
        self.code = text_field("code") or "http_%d" % status
        message = text_field("message") or text_field("error") or ""
        text = "%d %s: %s" % (status, self.code, message)
        if text_field("requestId"):
            text += " (requestId %s)" % text_field("requestId")
        super().__init__(text.replace(secret, "***") if secret else text)


# ---- HTTP ------------------------------------------------------------------------------


class _NoRedirect(urllib.request.BaseHandler):
    """urllib would follow a redirect and send the key to the new host. The API never redirects,
    so a redirect means a wrong DALUS_API_URL: stop, before urllib even parses the target."""

    def _refuse(self, req, fp, code, msg, headers):
        fp.close()
        raise ConfigError("%s answered with a redirect (%d) to %r. Set DALUS_API_URL to the final https origin."
                          % (req.full_url, code, _clean(headers.get("Location", ""))))

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _refuse


_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_ORIGIN = re.compile(r"https?://(?P<host>(?:%s\.)*%s|\[(?P<ipv6>[0-9A-Fa-f:.]+)\])(?::(?P<port>[0-9]{1,5}))?/?" % (_LABEL, _LABEL))


def _is_origin(url):
    """Only scheme://host[:port]: anything else (an empty label, a percent-escape, a path, a stray
    character) would make urllib or the TLS layer fail later with an error that is not a DalusError."""
    match = _ORIGIN.fullmatch(url)
    if not match:
        return False
    if match.group("ipv6"):
        try:
            ipaddress.IPv6Address(match.group("ipv6"))
        except ValueError:
            return False
    return match.group("port") is None or 0 < int(match.group("port")) <= 65535


class Client:
    """GET requests to the public API with a bearer key."""

    def __init__(self, base_url, api_key, sleep=None):
        if not base_url or not api_key:
            raise ConfigError("Set DALUS_API_URL and DALUS_API_KEY.")
        if not re.fullmatch(r"[\x21-\x7e]+", api_key):
            raise ConfigError("DALUS_API_KEY contains spaces, line breaks or other characters a key cannot have. Copy it again.")
        loopback = bool(re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?", base_url))
        if not base_url.startswith("https://") and not loopback:
            raise ConfigError("DALUS_API_URL must start with https:// (plain http only for localhost), so the key is never sent in clear text.")
        if not _is_origin(base_url):
            raise ConfigError("DALUS_API_URL %r is not an origin such as https://eu.app.dalus.io: a host name (internationalised "
                              "names in their xn-- form) or IP address, an optional port, and nothing else." % _clean(base_url))
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.sleep = sleep or time.sleep
        self.opener = urllib.request.OpenerDirector()
        # Loopback http never goes through a proxy, which would see the key in clear text.
        proxy = urllib.request.ProxyHandler({}) if loopback else urllib.request.ProxyHandler()
        for handler in (proxy, urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(), _NoRedirect()):
            self.opener.add_handler(handler)

    def _request(self, path, query):
        url = self.base_url + path
        if query:
            try:
                url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            except UnicodeEncodeError:
                raise DalusError("Cannot send %r in a request; Dalus sent an id that is not valid text." % query) from None
        request = urllib.request.Request(url, method="GET")
        request.add_header("Authorization", "Bearer " + self.api_key)
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        deadline = time.monotonic() + RESPONSE_DEADLINE_SECONDS
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                raw = _read_within_deadline(response, deadline)
        except urllib.error.HTTPError as error:
            try:
                with error:
                    raw = _read_within_deadline(error, deadline)
            except (OSError, http.client.HTTPException):
                raw = b""  # the error body was cut short; the status still says what happened
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                body = {"message": raw.decode("utf-8", "replace").replace(self.api_key, "***")[:200]}
            raise ApiError(error.code, body, self.api_key, error.headers.get("Retry-After")) from None
        except (OSError, http.client.HTTPException) as error:
            raise DalusError("Could not reach %s: %s" % (self.base_url, error)) from None
        try:
            body = json.loads(raw.decode("utf-8"), parse_int=_javascript_int)
        except (ValueError, RecursionError) as error:
            raise DalusError("Dalus sent a response that is not JSON: %s" % error) from None
        if not isinstance(body, dict):
            raise DalusError("Dalus sent a response that is not a JSON object")
        _check_depth(body)
        return body

    def get(self, path, query=None):
        """Reads change nothing, so 429 and 503 are retried after Retry-After."""
        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            try:
                return self._request(path, query)
            except ApiError as error:
                if error.status not in (429, 503) or attempt == MAX_TRANSIENT_RETRIES:
                    raise
                self.sleep(_retry_after(error))

    def pages(self, path, query, key):
        """Every item of a paged listing, following nextOffset."""
        items, offset = [], 0
        while True:
            page = self.get(path, dict(query, offset=offset))
            found = _list(page, key)
            items.extend(found)
            offset = _next_offset(page, offset, len(found))
            if offset is None:
                return items


def _read_within_deadline(response, deadline):
    """The whole body, or an error once the exchange has taken RESPONSE_DEADLINE_SECONDS: the socket
    timeout alone lets a server that sends a byte now and then hold the program forever."""
    chunks = []
    while True:
        chunk = response.read1(65536) if hasattr(response, "read1") else response.read(65536)
        if time.monotonic() > deadline:
            raise DalusError("Dalus took more than %g seconds to send one response; stopping." % RESPONSE_DEADLINE_SECONDS)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


MAX_JSON_DEPTH = 64  # far deeper than any Dalus response; deep enough nesting breaks printing and copying


def _check_depth(body):
    """Refuse a response nested deeper than MAX_JSON_DEPTH once, where it arrives, instead of letting
    a field printed or copied later raise RecursionError. Iterative, so it cannot recurse itself.
    A variable's value is left out: _value refuses a deep one at lookup, so one odd variable does not
    make the rest of the branch unreadable."""
    model = body.get("model")
    variables = model.get("variables") if isinstance(model, dict) else None
    variable_objects = {id(v) for v in variables if isinstance(v, dict)} if isinstance(variables, list) else set()
    stack = [(body, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise DalusError("Dalus sent a response nested deeper than %d levels" % MAX_JSON_DEPTH)
        if isinstance(item, dict):
            skip_value = id(item) in variable_objects
            children = [x for k, x in item.items() if not (skip_value and k == "value")]
        else:
            children = item if isinstance(item, list) else ()
        stack.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))


def _javascript_int(text):
    """Dalus is JavaScript: an integer beyond 2^53 it sends is really a double, so read it as one."""
    number = int(text)
    return number if abs(number) <= MAX_SAFE_INTEGER else float(text)


def _retry_after(error):
    try:
        seconds = float(error.retry_after)
    except (TypeError, ValueError):
        return 5
    return min(max(seconds, 0), MAX_RETRY_AFTER_SECONDS) if math.isfinite(seconds) else 5


def _list(container, key):
    items = container.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise DalusError("Dalus sent no list of objects under %r" % key)
    return items


def _next_offset(page, offset, count):
    """Where the next page starts, or None. A page that names a next page holds at least one
    element and moves forward; anything else would loop forever."""
    next_offset = page.get("nextOffset")
    if next_offset is None:
        if offset > 0 and count == 0:  # a later page holds at least one element; an empty one hid the rest
            raise DalusError("Dalus sent an empty page at offset %d; stopping instead of guessing the list ended." % offset)
        return None
    # Dalus sends exactly offset + count: anything else would skip elements or loop.
    if not isinstance(next_offset, int) or isinstance(next_offset, bool) or count == 0 or next_offset != offset + count:
        raise DalusError("Dalus returned nextOffset %r after %d elements at offset %d; stopping instead of looping." % (next_offset, count, offset))
    return next_offset


def model_path(model_id):
    return "/api/v1/models/" + urllib.parse.quote(model_id, safe="")


def _is_uuid(value):
    if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", value):
        return False
    uuid.UUID(value)
    return True


def resolve_branch(client, model_id, branch):
    """A branchId or a branch slug such as `main`. An id never falls back to a slug that equals it."""
    branches = client.pages(model_path(model_id) + "/branches", {}, "branches")
    by_id = {b["branchId"] for b in branches if isinstance(b.get("branchId"), str) and b["branchId"].lower() == branch.lower()}
    by_slug = {b["branchId"] for b in branches if b.get("slug") == branch and isinstance(b.get("branchId"), str)}
    if len(by_id | by_slug) > 1:
        raise ConfigError("%r is one branch's id and another branch's slug; use the other value" % branch)
    if _is_uuid(branch):
        if by_id:
            return by_id.pop()
        raise NotFound("No branch with id %r." % branch)
    if by_slug:
        return by_slug.pop()
    raise NotFound("No branch with slug %r. Branches: %s" % (branch, ", ".join(str(b.get("slug")) for b in branches)))


# ---- parameters ------------------------------------------------------------------------


ANY = object()  # parameter(unit=ANY): do not check the unit


class Parameter:
    """One variable of the model as it was when the branch was read."""

    __slots__ = ("id", "name", "part", "parts", "value", "unit", "prefix", "status", "revision")

    def __init__(self, id, name, part, parts, value, unit, prefix, status, revision):
        self.id, self.name, self.part, self.parts, self.value = id, name, part, parts, value
        self.unit, self.prefix, self.status, self.revision = unit, prefix, status, revision

    @property
    def quantity(self):
        """The value with its SI prefix and unit, as Dalus shows it: `0.12 kilo watt hour`."""
        value = "(no value)" if self.value is None else _show(self.value)
        return " ".join(str(x) for x in (value, self.prefix, self.unit) if x is not None)

    def __repr__(self):
        return "<Parameter %s/%s = %s>" % (self.part, self.name, self.quantity)


def _show(value):
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


class _TooDeep(DalusError):
    pass


MAX_VALUE_DEPTH = 32  # arrays inside arrays; deeper than any parameter, shallower than Python's recursion limit


def _value(variable):
    """A fresh copy of the variable's value, so a caller changing a list cannot change the next
    lookup, with Infinity, -Infinity and NaN, which JSON cannot carry, made floats at any depth."""
    convert = variable.get("valueStatus") in ("nonFinite", "stale")  # stale takes precedence over nonFinite

    def plain(item, depth):
        if isinstance(item, (list, dict)) and depth >= MAX_VALUE_DEPTH:  # entering one more level, empty or not
            raise _TooDeep("Dalus sent variable %s with a value nested deeper than %d levels" % (variable["id"], MAX_VALUE_DEPTH))
        if isinstance(item, list):
            return [plain(x, depth + 1) for x in item]
        if isinstance(item, dict):
            return {k: plain(x, depth + 1) for k, x in item.items()}
        if convert and isinstance(item, str):
            return NON_FINITE.get(item, item)
        return item

    return plain(variable.get("value"), 0)


class _Snapshot:
    """One consistent read of a branch: every part and variable at one revision."""

    def __init__(self, revision, parts, variables):
        self.revision = revision
        for kind, elements in (("part", parts), ("variable", variables)):
            ids = [element.get("id") for element in elements]
            if not all(isinstance(i, str) for i in ids):
                raise DalusError("Dalus sent a %s without an id" % kind)
            if len(set(ids)) != len(ids):
                raise DalusError("Dalus sent a %s id more than once" % kind)
        text_or_none = lambda value: value is None or isinstance(value, str)
        for variable in variables:
            if not ("unitName" in variable and "prefix" in variable):
                raise DalusError("Dalus sent variable %s without unitName and prefix" % variable["id"])
            fields = (variable.get("name"), variable["unitName"], variable["prefix"], variable.get("valueStatus"))
            if not all(text_or_none(field) for field in fields):
                raise DalusError("Dalus sent variable %s with a name, unit, prefix or valueStatus that is not text" % variable["id"])
        self.parts = {p["id"]: p for p in parts}
        self.variables = {v["id"]: v for v in variables}
        self.owners = {}  # variable id -> ids of the parts that own it
        for part in self.parts.values():
            attribute_ids = part.get("attributeIds", [])
            if not isinstance(attribute_ids, list) or not all(isinstance(a, str) for a in attribute_ids):
                raise DalusError("Dalus sent part %s with attributeIds that are not a list of ids" % part["id"])
            for var_id in dict.fromkeys(attribute_ids):
                if var_id in self.variables:
                    self.owners.setdefault(var_id, []).append(part["id"])

    def label(self, part_id):
        """How a part is shown: its label, or its id when it has none. Lookups match only real labels."""
        label = self.parts[part_id].get("label")
        return label if isinstance(label, str) and label else part_id

    def describe(self, var_id):
        owners = self.owners.get(var_id)
        where = " in " + ", ".join(self.label(p) for p in owners) if owners else " (in no part)"
        return "%s%s (id %s)" % (self.variables[var_id].get("name"), where, var_id)


class Dalus:
    """Live, read-only access to the parameters of one Dalus model branch.

    The first lookup reads the branch: every part and variable, at one revision. Later lookups are
    answered from that read until `refresh()`, or until it is older than `max_age` seconds.
    """

    def __init__(self, url, api_key, model, branch="main", max_age=None, clock=time.monotonic, sleep=None):
        if not model:
            raise ConfigError("Name the model: pass model=, or set DALUS_MODEL to its id (python dalus_live.py models).")
        if not re.fullmatch(r"[\x21-\x7e]+", model):
            raise ConfigError("DALUS_MODEL must be a model id (python dalus_live.py models); it has spaces or other characters an id cannot have.")
        self.client = Client(url, api_key, sleep)
        self.model = model
        self.branch = branch or "main"
        self.max_age = max_age
        self.clock = clock
        self._branch_id = None
        self._snapshot = None
        self._loaded_at = None

    @classmethod
    def from_env(cls, model=None, branch=None, environ=None, **kwargs):
        """DALUS_API_URL, DALUS_API_KEY, DALUS_MODEL and DALUS_BRANCH (default `main`)."""
        environ = os.environ if environ is None else environ
        return cls(environ.get("DALUS_API_URL"), environ.get("DALUS_API_KEY"),
                   model or environ.get("DALUS_MODEL"), branch or environ.get("DALUS_BRANCH") or "main", **kwargs)

    @property
    def branch_id(self):
        if self._branch_id is None:
            self._branch_id = resolve_branch(self.client, self.model, self.branch)
        return self._branch_id

    @property
    def revision(self):
        """The revision the values come from; log it to know what a run used. Reading it never
        re-reads the branch (each Parameter also carries the revision it was read at)."""
        if self._snapshot is None:
            self.refresh()
        return self._snapshot.revision

    def refresh(self):
        """Find the branch and read it again. On failure the previous values stay in place."""
        started = self.clock()  # max_age counts from when the read began, so a slow read does not stretch it
        branch_id = resolve_branch(self.client, self.model, self.branch)
        snapshot = self._read(branch_id)
        self._branch_id, self._snapshot, self._loaded_at = branch_id, snapshot, started

    def _current(self):
        if self._snapshot is None or (self.max_age is not None and self.clock() - self._loaded_at > self.max_age):
            self.refresh()
        return self._snapshot

    def _collection(self, branch_id, name, revision=None):
        """Every element of one collection and the revision it was read at, or None if the branch
        changed while its pages were read (or is not at `revision`, when given)."""
        items, offset = [], 0
        query = {"branchId": branch_id, "collections": name, "limit": PAGE_SIZE}
        while True:
            page = self.client.get(model_path(self.model), dict(query, offset=offset))
            if not (isinstance(page.get("revision"), str) and isinstance(page.get("model"), dict)):
                raise DalusError("Dalus sent a model read without a revision or model")
            if revision is None:
                revision = page["revision"]
            elif page["revision"] != revision:
                return None, None  # stop at the first page that shows a change
            found = _list(page["model"], name)
            items.extend(found)
            offset = _next_offset(page, offset, len(found))
            if offset is None:
                return items, revision

    def _read(self, branch_id):
        for _ in range(MAX_READ_ATTEMPTS):
            parts, parts_revision = self._collection(branch_id, "parts")
            if parts is None:
                continue
            variables, revision = self._collection(branch_id, "variables", parts_revision)
            if variables is not None:
                return _Snapshot(revision, parts, variables)
        raise DalusError("The model kept changing while it was being read; try again.")

    def parameters(self):
        """Every variable of the branch, once each. A stale value is listed as it is; a value nested
        too deep to read is listed with value None and status "tooDeep" (parameter() refuses it)."""
        snapshot = self._current()
        return [self._parameter(snapshot, var_id, (snapshot.owners.get(var_id) or [None])[0], listing=True) for var_id in snapshot.variables]

    def parameter(self, name=None, *, part=None, id=None, unit=ANY, prefix=None, allow_stale=False):
        """One variable, by name (and the part that owns it, by label or id, when the name is not
        unique) or by id. Pass `unit` (and `prefix`, default none) to refuse a value whose unit or
        SI prefix changed in Dalus, instead of using 0.12 kWh as if it were 0.12 Wh."""
        if (name is None) == (id is None):
            raise ValueError("Pass a name or an id, not both.")
        if unit is ANY and prefix is not None:
            raise ValueError("prefix is checked together with unit; pass unit= as well.")
        snapshot = self._current()
        if id is not None:
            if id not in snapshot.variables:
                raise NotFound("No variable with id %r on this branch." % id)
            part_id = (snapshot.owners.get(id) or [None])[0]
            if part is not None:
                part_id = self._part(snapshot, part)
                if part_id not in snapshot.owners.get(id, []):
                    raise NotFound("%s is not owned by part %r." % (snapshot.describe(id), part))
        else:
            id, part_id = self._find(snapshot, name, part)
        found = self._parameter(snapshot, id, part_id, allow_stale=allow_stale)
        if unit is not ANY and (found.unit, found.prefix) != (unit, prefix):
            expected = " ".join(x for x in (prefix, unit) if x) or "no unit"
            raise UnitMismatch("%s in %s is %s in Dalus; this code expects %s." % (found.name, found.part or "the model", found.quantity, expected))
        return found

    def _find(self, snapshot, name, part):
        if part is None:
            matches = [v for v in snapshot.variables if snapshot.variables[v].get("name") == name]
        else:
            part_id = self._part(snapshot, part)
            owned = [v for v in snapshot.variables if part_id in snapshot.owners.get(v, [])]
            matches = [v for v in owned if snapshot.variables[v].get("name") == name]
        if len(matches) > 1:
            hint = "Pass part=." if part is None else "Use parameter(id=...)."
            raise AmbiguousName("%d variables are called %r: %s. %s" % (len(matches), name, "; ".join(snapshot.describe(v) for v in matches), hint))
        if matches:
            var_id = matches[0]
            return var_id, part_id if part is not None else (snapshot.owners.get(var_id) or [None])[0]
        elsewhere = [snapshot.describe(v) for v in snapshot.variables if snapshot.variables[v].get("name") == name]
        if elsewhere:
            raise NotFound("No %r in %s. Found: %s." % (name, part, "; ".join(elsewhere)))
        names = sorted({str(v.get("name")) for v in snapshot.variables.values()})
        close = difflib.get_close_matches(name, names, n=3)
        raise NotFound("No variable called %r on this branch.%s" % (name, " Did you mean: %s?" % ", ".join(close) if close else ""))

    def _part(self, snapshot, part):
        if _is_uuid(part):
            # A UUID names a part by id only: it never falls back to a part labelled with that text.
            if part in snapshot.parts:
                return part
            raise NotFound("No part with id %r on this branch." % part)
        labelled = [p for p, element in snapshot.parts.items() if element.get("label") == part]
        if part in snapshot.parts:
            if labelled and labelled != [part]:
                raise AmbiguousName("%r is one part's id and another part's label; pass the other part's id." % part)
            return part
        if len(labelled) > 1:
            raise AmbiguousName("%d parts are labelled %r; pass one of their ids as part=: %s." % (len(labelled), part, ", ".join(labelled)))
        if not labelled:
            raise NotFound("No part %r. Parts: %s." % (part, ", ".join(sorted(snapshot.label(p) for p in snapshot.parts))))
        return labelled[0]

    def _parameter(self, snapshot, var_id, part_id, allow_stale=False, listing=False):
        """A listing shows every value with its status; a lookup refuses a stale value unless
        allowed, and a valueStatus this script does not know, which may mean the value is unusable."""
        variable = snapshot.variables[var_id]
        status = variable.get("valueStatus")
        if status not in (None, "nonFinite", "stale") and not listing:
            raise DalusError("%s has valueStatus %r, which this script does not know; not using it." % (snapshot.describe(var_id), status))
        if status == "stale" and not (allow_stale or listing):
            raise StaleValue("Dalus could not recalculate %s, so its value may be out of date. Fix the formula in Dalus, or pass allow_stale=True." % snapshot.describe(var_id))
        parts = tuple(snapshot.label(p) for p in snapshot.owners.get(var_id, []))
        try:
            value = _value(variable)
        except _TooDeep:
            if not listing:
                raise
            value, status = None, "tooDeep"  # listed so the rest of the branch stays readable
        return Parameter(var_id, variable.get("name"), snapshot.label(part_id) if part_id else None, parts, value,
                         variable.get("unitName"), variable.get("prefix"), status, snapshot.revision)


# ---- command line ----------------------------------------------------------------------


def _clean(text):
    """One line of terminal output: control characters (line breaks included) escaped, spaces kept."""
    text = str(text)
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", lambda m: "\\u%04x" % ord(m.group()), text)


class _Redacting:
    def __init__(self, out, secret):
        self.out, self.secret = out, secret

    def write(self, text):
        text = text.replace(self.secret, "***") if self.secret else text
        encoding = getattr(self.out, "encoding", None)
        if encoding:  # a console that cannot show a character gets an escape instead of a crash
            text = text.encode(encoding, "backslashreplace").decode(encoding)
        return self.out.write(text)


def main(argv=None, environ=None, out=None):
    environ = os.environ if environ is None else environ
    out = _Redacting(out or sys.stdout, environ.get("DALUS_API_KEY"))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--model", help="model id (default: DALUS_MODEL)")
    common.add_argument("--branch", help="branch slug or id (default: DALUS_BRANCH, else main)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("models", allow_abbrev=False, help="list the models the key can read")
    commands.add_parser("branches", parents=[common], allow_abbrev=False, help="list the model's branches")
    listing = commands.add_parser("list", parents=[common], allow_abbrev=False, help="every parameter: part / name = value")
    listing.add_argument("--search", help="only names or parts containing this text")
    get = commands.add_parser("get", parents=[common], allow_abbrev=False, help="one parameter")
    get.add_argument("name")
    get.add_argument("--part")
    args = parser.parse_args(argv)
    try:
        if args.command == "models":
            client = Client(environ.get("DALUS_API_URL"), environ.get("DALUS_API_KEY"))
            for model in client.pages("/api/v1/models", {}, "models"):
                out.write("%s  %s\n" % (_clean(model.get("modelId")), _clean(model.get("name", ""))))
            return EXIT_OK
        dalus = Dalus.from_env(model=args.model, branch=args.branch, environ=environ)
        if args.command == "branches":
            for branch in dalus.client.pages(model_path(dalus.model) + "/branches", {}, "branches"):
                out.write("%s  %s  slug=%s  %s\n" % (_clean(branch.get("branchId")), _clean(branch.get("name", "")), _clean(branch.get("slug", "")), _clean(branch.get("status", ""))))
            return EXIT_OK
        if args.command == "get":
            found = dalus.parameter(args.name, part=args.part)
            out.write("%s / %s = %s\n" % (_clean(found.part), _clean(found.name), _clean(found.quantity)))
            return EXIT_OK
        out.write("# branch %s, revision %s\n" % (_clean(dalus.branch), _clean(dalus.revision)))
        rows = sorted(((_clean(part or "(no part)"), _clean(p.name), p.id, p) for p in dalus.parameters() for part in (p.parts or (None,))), key=lambda row: row[:3])
        term = (args.search or "").lower()
        for part, name, _, found in rows:
            if term in part.lower() or term in name.lower():
                status = {None: "", "nonFinite": "", "stale": "  (stale)", "tooDeep": "  (value nested too deep to read)"}.get(found.status, "  (valueStatus %s)" % _clean(found.status))
                out.write("%s / %s = %s%s\n" % (part, name, _clean(found.quantity), status))
        return EXIT_OK
    except DalusError as error:
        out.write("error: %s\n" % _clean(error))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
