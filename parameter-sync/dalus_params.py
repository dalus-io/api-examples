#!/usr/bin/env python3
"""Keep software parameters in this repository and variables in a Dalus model in step.

Uses the Dalus public API (v1, alpha). Three commands:

  discover  find the ids to put in dalus-params.yaml (models, branches, parts, variables)
  check     compare every mapped parameter with Dalus; exit 1 on any difference
  push      write the repository's values into Dalus (dry run unless --apply)

Environment: DALUS_API_URL (your Dalus origin, e.g. https://app.dalus.io) and DALUS_API_KEY.
Python 3.9+, standard library only, plus PyYAML for .yaml/.yml files.
"""

import argparse
import collections
import decimal
import fractions
import http.client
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

USER_AGENT = "dalus-parameter-sync-example/1.0"
MAX_IDS_PER_READ = 100  # documented limit for the `ids` filter
MAX_OPERATIONS_PER_WRITE = 100  # documented default for PUBLIC_API_MAX_OPERATIONS
MAX_RETRY_AFTER_SECONDS = 60
MAX_TRANSIENT_RETRIES = 3
MAX_PUSH_ROUNDS = 5
MAX_PAGE_RESTARTS = 3
REQUEST_TIMEOUT_SECONDS = 60
MAX_BODY_BYTES = 900_000  # the API refuses bodies over 1 MiB; leave room
MAX_SAFE_INTEGER = 2 ** 53 - 1  # Dalus stores numbers as JSON/JavaScript doubles
MAX_ARRAY_ELEMENTS = 1000  # v1 write schema
MAX_STRING_LENGTH = 4096  # v1 write schema
class UnreadableResponse(Exception):
    """A response arrived but could not be read as a JSON object."""


# The write may have landed but no readable answer came back: URLError, timeouts and resets (OSError),
# a broken HTTP exchange, or a success body cut short.
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, json.JSONDecodeError, UnreadableResponse)
UNCONFIRMED_STATUSES = (500, 502, 503, 504)  # the server or a gateway failed; the write may have landed
WRITES_BEFORE_GIVING_UP = 2  # a value Dalus does not keep after this many confirmed writes is left alone
EXIT_OK, EXIT_DIFFERENT, EXIT_ERROR = 0, 1, 2


class ConfigError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status, body, retry_after=None):
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        self.code = self.body.get("code", "http_%d" % status)
        self.retry_after = retry_after
        message = self.body.get("message") or self.body.get("error") or ""
        request_id = self.body.get("requestId")
        text = "%d %s: %s" % (status, self.code, message)
        if request_id:
            text += " (requestId %s)" % request_id
        super().__init__(text)


# ---- HTTP ------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would follow a redirect and send the Authorization header to the new host. The API
    never redirects, so a redirect means a wrong DALUS_API_URL: stop instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ConfigError("%s answered with a redirect to %s. Set DALUS_API_URL to the final https origin." % (req.full_url, newurl))


class DalusClient:
    def __init__(self, base_url, api_key, sleep=None):
        if not base_url or not api_key:
            raise ConfigError("Set DALUS_API_URL and DALUS_API_KEY.")
        if not re.fullmatch(r"[\x21-\x7e]+", api_key):
            # Never echo it: the value is a secret, and a stray newline would otherwise surface in an error.
            raise ConfigError("DALUS_API_KEY contains spaces, line breaks or other characters a key cannot have. Copy it again.")
        parsed = urllib.parse.urlparse(base_url)
        # The whole origin, not urlparse's view of it: http.client splits a host differently.
        loopback = parsed.scheme == "http" and bool(re.fullmatch(r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?", base_url))
        if parsed.scheme != "https" and not loopback:
            raise ConfigError("DALUS_API_URL must start with https:// (plain http only for localhost), so the key is never sent in clear text.")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.sleep = sleep or time.sleep
        self.opener = urllib.request.OpenerDirector()
        # Loopback http never goes through a proxy, which would see the key in clear text.
        proxy = urllib.request.ProxyHandler({}) if loopback else urllib.request.ProxyHandler()
        for handler in (proxy, urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
                        urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(), _NoRedirect()):
            self.opener.add_handler(handler)

    def _request(self, method, path, query=None, body=None):
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, safe=",")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", "Bearer " + self.api_key)
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                raw = response.read() or b"{}"
            try:
                body = json.loads(raw.decode("utf-8"), parse_int=_javascript_int)
            except ValueError as error:  # includes a body cut inside a UTF-8 character
                raise UnreadableResponse("the response could not be read: %s" % error)
            if not isinstance(body, dict):
                raise UnreadableResponse("the response was not a JSON object")
            return body
        except urllib.error.HTTPError as error:
            with error:
                raw = error.read()
            try:
                parsed = json.loads(raw)
            except ValueError:
                # Redact before shortening: a cut through the key would no longer match it.
                parsed = {"message": raw.decode("utf-8", "replace").replace(self.api_key, "***")[:200]}
            raise ApiError(error.code, parsed, _retry_after(error.headers.get("Retry-After")))

    def get(self, path, query=None):
        """GETs change nothing, so 429 and 503 are retried after Retry-After."""
        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            try:
                return self._request("GET", path, query)
            except ApiError as error:
                if error.status not in (429, 503) or attempt == MAX_TRANSIENT_RETRIES:
                    raise
                self.sleep(error.retry_after)

    def post(self, path, body):
        """429 means nothing was done, so it is retried. Anything else goes back to the caller,
        which re-reads the branch before deciding: a 503 can mean the write landed."""
        for attempt in range(MAX_TRANSIENT_RETRIES + 1):
            try:
                return self._request("POST", path, body=body)
            except ApiError as error:
                if error.status != 429 or attempt == MAX_TRANSIENT_RETRIES:
                    raise
                self.sleep(error.retry_after)

    def pages(self, path, query, key, model_read=False):
        """Every item of a paged list, following nextOffset, and the last page. Model reads carry a
        revision: if it changes between pages the model changed underneath us, so start again."""
        for _ in range(MAX_PAGE_RESTARTS):
            items, offset, first_revision = [], 0, None
            while True:
                page = self.get(path, dict(query, offset=offset))
                if model_read:
                    # Model reads carry a revision: if it changes between pages, start again.
                    revision = model_page(page)["revision"]
                    if first_revision is None:
                        first_revision = revision
                    elif revision != first_revision:
                        break
                    container = page["model"]
                else:
                    container = page  # listings: the top-level list, whatever else the page carries
                items.extend(container.get(key, []))
                next_offset = page.get("nextOffset")
                if next_offset is None:
                    return items, page
                if not isinstance(next_offset, int) or next_offset <= offset:
                    raise ConfigError("Dalus returned nextOffset %r after offset %d; stopping instead of looping." % (next_offset, offset))
                offset = next_offset
        raise ConfigError("The model kept changing while it was being read; try again.")


def _retry_after(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 5
    return min(max(seconds, 0), MAX_RETRY_AFTER_SECONDS) if math.isfinite(seconds) else 5


# ---- Dalus reads -----------------------------------------------------------------------


def model_path(model_id):
    return "/api/v1/models/" + urllib.parse.quote(model_id, safe="")


def resolve_branch(client, model_id, branch):
    """Accept a branchId or a branch slug such as `main`. Always checked against the listing, so a
    value that is one branch's id and another's slug is refused rather than guessed."""
    branches, _ = client.pages(model_path(model_id) + "/branches", {}, "branches")
    by_id = [b["branchId"] for b in branches if isinstance(b.get("branchId"), str) and b["branchId"].lower() == branch.lower()]
    by_slug = [b["branchId"] for b in branches if b.get("slug") == branch]
    matches = set(by_id + by_slug)
    if len(matches) > 1:
        raise ConfigError("%r is one branch's id and another branch's slug; rename the branch or use the other value" % branch)
    if _is_uuid(branch):
        # An id must name an existing branch; it never falls back to a slug that happens to equal it.
        if by_id:
            return by_id[0]
        raise ConfigError("No branch with id %r." % branch)
    if matches:
        return matches.pop()
    names = ", ".join(b.get("slug", "?") for b in branches)
    raise ConfigError("No branch with slug %r. Branches: %s" % (branch, names))


def _read_ids(client, model_id, branch_id, ids):
    """One read by id, split in halves when Dalus refuses it for being over the response size limit."""
    try:
        page = client.get(model_path(model_id), {"branchId": branch_id, "collections": "variables", "ids": ",".join(ids)})
        return [model_page(page)]
    except ApiError as error:
        if error.status != 400:
            raise
        if len(ids) == 1:
            raise _TooLargeForIdRead()
        middle = len(ids) // 2
        return _read_ids(client, model_id, branch_id, ids[:middle]) + _read_ids(client, model_id, branch_id, ids[middle:])


def model_page(page):
    """A model read must carry a revision and a model object; anything else is not a state of the
    branch to compare or write against."""
    if not (isinstance(page.get("revision"), str) and isinstance(page.get("model"), dict)):
        raise ApiError(502, {"code": "invalid_response", "message": "a model read without a revision or model"})
    return page


class _TooLargeForIdRead(Exception):
    """One variable alone is over the response limit of a read by id."""


def _read_all_variables(client, model_id, branch_id, variable_ids):
    """Fallback for a variable too large for a read by id: the paged collection read (which returns
    one oversized element per page), restarted by `pages` if the revision changes in between."""
    variables, last_page = client.pages(model_path(model_id), {"branchId": branch_id, "collections": "variables"}, "variables", model_read=True)
    wanted = set(variable_ids)
    return {v["id"]: v for v in variables if v["id"] in wanted}, last_page["revision"]


def read_variables(client, model_id, branch_id, variable_ids):
    """Read variables by id. Returns (variables by id, revision). Retries if the revision
    changes between requests, so all values come from one state of the branch."""
    for _ in range(MAX_PAGE_RESTARTS):
        pages = []
        try:
            for start in range(0, len(variable_ids), MAX_IDS_PER_READ):
                pages.extend(_read_ids(client, model_id, branch_id, variable_ids[start : start + MAX_IDS_PER_READ]))
        except _TooLargeForIdRead:
            return _read_all_variables(client, model_id, branch_id, variable_ids)
        revisions = {page["revision"] for page in pages}
        if len(revisions) == 1:
            found = {}
            for page in pages:
                for variable in page["model"].get("variables", []):
                    found[variable["id"]] = variable
            return found, revisions.pop()
    raise ConfigError("The model kept changing while it was being read; try again.")


# ---- configuration ---------------------------------------------------------------------


def exact_number(text):
    """The float for a decimal number in a repository file, or ConfigError when Dalus, which keeps
    numbers as doubles, would show a different number than the one written: the shortest decimal
    that reads back as this double, or the double itself, must equal it. 0.1, 1.20e2 and 2^60 pass; 1e400, 1e-400,
    9007199254740993.0 and 119.9999999999999999 do not."""
    number = float(text)
    # Finiteness first: exact decimal arithmetic on a huge exponent would take seconds.
    written = decimal.Decimal(text)
    held = (written == decimal.Decimal(repr(number))  # the shortest form JavaScript prints back
            or (number != 0 and written == decimal.Decimal(number)))  # or the double itself, exactly
    if not math.isfinite(number) or not held:
        raise ConfigError("%s cannot be stored exactly as a number; quote it if it is text" % text)
    return number


def _javascript_int(text):
    """Dalus is JavaScript: an integer beyond 2^53 it sends is really a double, so read it as one."""
    number = int(text)
    return number if abs(number) <= MAX_SAFE_INTEGER else float(text)


def _refuse_json_constant(name):
    raise ConfigError("%s is not a number Dalus can store" % name)


# YAML 1.2 core schema, plus the YAML 1.1 spellings PyYAML would read differently, which are refused.
_YAML_AMBIGUOUS = re.compile(r"""^(?:
      [-+]?0b[0-9_]+                                     # 1.1 binary
    | [-+]?0[0-9_]+(?:\.[0-9_]*)?(?:[eE][-+]?[0-9]+)?    # 1.1 octal 010 (1.2 says 10)
    | (?=[^_]*_)[-+]?[0-9_.]*[0-9][0-9_.]*(?:[eE][-+]?[0-9_]+)?  # 1_000, 1.2_3
    | [-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?    # 1:30 sexagesimal
    | yes|Yes|YES|no|No|NO|on|On|ON|off|Off|OFF
    )$""", re.X)
_YAML_RESOLVERS = (
    ("!ambiguous", _YAML_AMBIGUOUS, "-+0123456789.yYnNoO"),
    ("tag:yaml.org,2002:null", re.compile(r"^(?:~|null|Null|NULL|)$"), ["~", "n", "N", ""]),
    ("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), "tTfF"),
    ("tag:yaml.org,2002:int", re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$"), "-+0123456789"),
    ("tag:yaml.org,2002:float", re.compile(
        r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"),
        "-+0123456789."),
    ("tag:yaml.org,2002:merge", re.compile(r"^<<$"), "<"),
)


def _yaml_loader():
    try:
        import yaml
    except ImportError:
        raise ConfigError("Reading YAML needs PyYAML: pip install pyyaml")

    class StrictLoader(yaml.SafeLoader):
        """Safe loading under the YAML 1.2 core schema, which is what JSON and most tools mean:
        1e-6 and -.5 are numbers, 2024-01-01 is text. Spellings YAML 1.1 reads differently (010 as 8,
        1:30 as 90, 1_000, 0b10, yes/no/on/off) are refused rather than guessed. A key given twice,
        merge sources included, is an error, and a number Dalus cannot hold exactly is refused."""

        yaml_implicit_resolvers = {}

        def _check_duplicates(self, node, deep):
            # Each mapping is checked once, as written: PyYAML flattens merges into the node in place,
            # and a flattened node may legitimately hold a merged key next to its override.
            checked = self.__dict__.setdefault("_checked_nodes", set())
            if id(node) in checked:
                return
            checked.add(id(node))
            seen, merges = set(), 0
            for key_node, value_node in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    merges += 1
                    if merges > 1:
                        raise ConfigError("two << merge keys at line %d; list the sources in one: <<: [*a, *b]" % (key_node.start_mark.line + 1))
                    sources = value_node.value if isinstance(value_node, yaml.SequenceNode) else [value_node]
                    for source in sources:
                        if isinstance(source, yaml.MappingNode):
                            self._check_duplicates(source, deep)
                    continue
                key = self.construct_object(key_node, deep=deep)
                if key in seen:
                    raise ConfigError("duplicate key %r at line %d" % (key, key_node.start_mark.line + 1))
                seen.add(key)

        def construct_mapping(self, node, deep=False):
            self._check_duplicates(node, deep)
            return super().construct_mapping(node, deep=deep)

        def construct_ambiguous(self, node):
            raise ConfigError("%r at line %d means different things in YAML 1.1 and 1.2; quote it if it is text, or write the number plainly"
                              % (node.value, node.start_mark.line + 1))

        def construct_core_int(self, node):
            text = node.value
            return int(text, 0) if text.lstrip("+-")[:2] in ("0o", "0x") else int(text)

        def construct_core_float(self, node):
            text = node.value
            if text.lower().lstrip("+-") in (".inf", ".nan"):
                return float(text.lower().replace(".", ""))
            try:
                return exact_number(text)
            except ConfigError as error:
                raise ConfigError("%s (line %d)" % (error, node.start_mark.line + 1))

    for tag, regexp, first in _YAML_RESOLVERS:
        StrictLoader.add_implicit_resolver(tag, regexp, list(first))
    StrictLoader.add_constructor("!ambiguous", StrictLoader.construct_ambiguous)
    StrictLoader.add_constructor("tag:yaml.org,2002:int", StrictLoader.construct_core_int)
    StrictLoader.add_constructor("tag:yaml.org,2002:float", StrictLoader.construct_core_float)
    return yaml, StrictLoader


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("duplicate key %r" % key)
        result[key] = value
    return result


# PyYAML ends a line at these, YAML 1.2 does not: a comment would turn into live keys.
_YAML_1_1_LINE_BREAKS = {"\u0085": "U+0085", "\u2028": "U+2028", "\u2029": "U+2029"}


def load_structured(path):
    try:
        with open(path, encoding="utf-8") as fh:
            if path.endswith((".yaml", ".yml")):
                yaml, loader = _yaml_loader()
                text = fh.read()
                for char, name in _YAML_1_1_LINE_BREAKS.items():
                    if char in text:
                        line = text.count("\n", 0, text.index(char)) + 1
                        raise ConfigError("line %d contains %s, which YAML versions read differently; remove it" % (line, name))
                try:
                    return yaml.load(text, Loader=loader)  # StrictLoader is a SafeLoader
                except yaml.YAMLError as error:
                    raise ConfigError("not valid YAML: %s" % error)
            try:
                return json.load(fh, object_pairs_hook=_no_duplicate_keys, parse_float=exact_number,
                                 parse_constant=_refuse_json_constant)
            except json.JSONDecodeError as error:
                raise ConfigError("not valid JSON: %s" % error)
    except ConfigError as error:
        raise ConfigError("%s: %s" % (path, error))


def _require(condition, path, message):
    if not condition:
        raise ConfigError("%s: %s" % (path, message))


def load_mapping(path):
    mapping = load_structured(path)
    _require(isinstance(mapping, dict), path, "expected a mapping with model, branch and parameters")
    _require(isinstance(mapping.get("model"), str) and mapping["model"], path, "`model` must be a model id")
    _require(isinstance(mapping.get("branch"), str) and mapping["branch"], path,
             "`branch` must be a branch slug or id; quote it if it looks like a number, e.g. branch: \"2024\"")
    parameters = mapping.get("parameters")
    _require(isinstance(parameters, list) and parameters, path, "`parameters` must be a non-empty list")
    base = os.path.dirname(os.path.abspath(path))
    entries, seen = [], set()
    for index, entry in enumerate(parameters):
        where = "parameters[%d]" % index
        _require(isinstance(entry, dict), path, "%s must be a mapping" % where)
        for field in ("file", "key", "variableId"):
            _require(isinstance(entry.get(field), str) and entry[field], path, "%s needs `%s` as text" % (where, field))
        for field in ("unitName", "prefix"):
            _require(field in entry, path, "%s is missing `%s` (use null for none)" % (where, field))
            _require(entry[field] is None or isinstance(entry[field], str), path, "%s `%s` must be text or null" % (where, field))
        tolerance = entry.get("tolerance", 0)
        _require(_is_number(tolerance) and math.isfinite(tolerance) and tolerance >= 0, path,
                 "%s `tolerance` must be a number, 0 or more" % where)
        _require(entry["variableId"] not in seen, path, "variable %s is mapped more than once" % entry["variableId"])
        seen.add(entry["variableId"])
        entries.append(dict(entry, file=os.path.join(base, entry["file"]), label=entry["key"], tolerance=tolerance))
    return mapping["model"], mapping["branch"], entries


def repo_value(entry, cache):
    if entry["file"] not in cache:
        cache[entry["file"]] = load_structured(entry["file"])
    node = cache[entry["file"]]
    for part in entry["key"].split("."):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError("%s has no key %s" % (entry["file"], entry["key"]))
        node = node[part]
    return node


# ---- comparison ------------------------------------------------------------------------


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


_KINDS = ((bool, "boolean"), (str, "string"))


def _scalar_kind(value):
    for kind, name in _KINDS:
        if isinstance(value, kind):
            return name
    return "number" if _is_number(value) else "none" if value is None else type(value).__name__


def _kind(value):
    """The kind of a value, arrays by their elements: "a number", "a list of strings"."""
    if isinstance(value, list):
        kinds = sorted({_scalar_kind(v) for v in value})
        return "a list of %s" % " and ".join(k + "s" for k in kinds) if kinds else "an empty list"
    return "a " + _scalar_kind(value)


def _exact(number):
    return fractions.Fraction(number)  # exact for int and float alike, however large


def values_equal(repo, dalus, tolerance):
    if isinstance(repo, list) and isinstance(dalus, list):
        return len(repo) == len(dalus) and all(values_equal(r, d, tolerance) for r, d in zip(repo, dalus))
    if _is_number(repo) and _is_number(dalus):
        if any(isinstance(n, float) and not math.isfinite(n) for n in (repo, dalus)):
            return False
        return abs(_exact(repo) - _exact(dalus)) <= _exact(tolerance)
    return type(repo) is type(dalus) and repo == dalus


def unwritable(value):
    """Why Dalus could not store this repository value exactly through the v1 write schema, if so."""
    if isinstance(value, list):
        if len(value) > MAX_ARRAY_ELEMENTS:
            return "an array longer than %d elements" % MAX_ARRAY_ELEMENTS
        if any(isinstance(v, (list, dict)) or v is None for v in value):
            return "array elements must be numbers, strings or booleans"
        reasons = [unwritable(v) for v in value]
        return next((r for r in reasons if r), None)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return "a number larger than %d, which Dalus cannot store exactly" % MAX_SAFE_INTEGER if abs(value) > MAX_SAFE_INTEGER else None
    if isinstance(value, float):
        return None if math.isfinite(value) else "a non-finite number"
    if isinstance(value, str):
        return "a string longer than %d characters" % MAX_STRING_LENGTH if len(value) > MAX_STRING_LENGTH else None
    return "%s, which is not a value Dalus stores" % _kind(value)


def _show_value(value):
    """A value as JSON, so the text "120" and the number 120 read differently."""
    return "none" if value is None else json.dumps(value)


def _show(value):
    return "none" if value is None else value if isinstance(value, str) else json.dumps(value)


def _literal_equals(expression, value):
    """Is this stored expression just the literal for `value`, as Dalus writes one (String(n),
    JSON.stringify(s or array))? Anything else, such as ${...} or arithmetic, is a formula."""
    if not isinstance(expression, str):
        return False
    try:
        literal = json.loads(expression, parse_int=_javascript_int)  # as Dalus reads it back
    except ValueError:
        return False
    return _kind(literal) == _kind(value) and values_equal(literal, value, 0)


def computed_by_expression(variable):
    """Writing a value replaces everything Dalus stores for it: expression, element expressions and
    data type. Push may do that only when they hold exactly the literal state Dalus's own writer leaves
    for the stored value; otherwise an engineer wrote something there, and a person must decide."""
    value = variable.get("value")
    expression = variable.get("expression")
    if expression is not None and not isinstance(expression, str):
        return True  # not a shape the writer leaves: fail closed
    if isinstance(expression, str) and expression.strip() and not _literal_equals(expression.strip(), value):
        return True
    data_type = variable.get("dataType")
    if data_type not in (None, "primitive", "array") or (data_type == "array") != isinstance(value, list):
        return True
    elements = variable.get("arrayExpressions")
    if elements is not None and not isinstance(elements, list):
        return True
    if elements:
        if not isinstance(value, list) or len(elements) != len(value):
            return True
        return not all(_literal_equals(e.strip() if isinstance(e, str) else e, v) for e, v in zip(elements, value))
    return False


def problems(entry, value, variable):
    """What keeps this parameter from matching. `value` problems can be fixed by push;
    the others (missing, stale, unit, prefix) need a person."""
    if variable is None:
        return [("missing", "not found in Dalus")]
    found = []
    if variable.get("valueStatus"):
        found.append(("status", "Dalus value is %s" % variable["valueStatus"]))
    for field in ("unitName", "prefix"):
        if variable.get(field) != entry[field]:
            found.append((field, "%s: expected %s, Dalus %s" % (field, _show(entry[field]), _show(variable.get(field)))))
    if not values_equal(value, variable.get("value"), entry["tolerance"]):
        found.append(("value", "value: repo %s, Dalus %s" % (_show_value(value), _show_value(variable.get("value")))))
    return found


def compare(client, model_id, branch_id, entries, cache):
    variables, revision = read_variables(client, model_id, branch_id, [e["variableId"] for e in entries])
    rows = []
    for entry in entries:
        value = repo_value(entry, cache)
        variable = variables.get(entry["variableId"])
        rows.append((entry, value, variable, problems(entry, value, variable)))
    return rows, revision


def report(rows, out):
    matching = 0
    for entry, _, _, found in rows:
        if found:
            out.write("DIFF  %s: %s\n" % (entry["label"], "; ".join(text for _, text in found)))
        else:
            matching += 1
            out.write("OK    %s\n" % entry["label"])
    out.write("%d of %d parameters match.\n" % (matching, len(rows)))
    return matching == len(rows)


# ---- commands --------------------------------------------------------------------------


def cmd_check(client, args, out):
    model_id, branch, entries = load_mapping(args.config)
    branch_id = resolve_branch(client, model_id, branch)
    rows, _ = compare(client, model_id, branch_id, entries, {})
    return EXIT_OK if report(rows, out) else EXIT_DIFFERENT


def write_blockers(value, variable, found):
    """Why push must not write this value, if it must not."""
    blockers = [text for kind, text in found if kind != "value"]
    if variable is None:
        return blockers
    if computed_by_expression(variable):
        blockers.insert(0, "Dalus computes it from an expression")
    stored = variable.get("value")
    if isinstance(value, list) and isinstance(stored, list):
        # Element by element where both have one; added or removed elements are plain edits.
        for index, (mine, theirs) in enumerate(zip(value, stored)):
            if _scalar_kind(mine) != _scalar_kind(theirs):
                blockers.append("element %d is a %s, Dalus a %s" % (index, _scalar_kind(mine), _scalar_kind(theirs)))
                break
    elif _kind(value) != _kind(stored):
        blockers.append("repo has %s, Dalus %s" % (_kind(value), _kind(stored)))
    reason = unwritable(value)
    if reason:
        blockers.append("repo value is %s" % reason if not reason.startswith("array") else reason)
    return blockers


def _operation(entry, value):
    return {"operation": "updateAttributeUsage", "input": {"id": entry["variableId"], "value": value}}


_ENVELOPE_BYTES = len(json.dumps({"expectedRevision": "0" * 64, "operations": []}))


def _too_large(entry, value):
    return _ENVELOPE_BYTES + len(json.dumps(_operation(entry, value))) > MAX_BODY_BYTES


def _first_batch(plan, cap=MAX_OPERATIONS_PER_WRITE):
    """As many planned writes as one request may carry: the operations cap and the body size limit."""
    batch, size = [], _ENVELOPE_BYTES
    for item in plan[:cap]:
        item_size = len(json.dumps(_operation(item[0], item[1])))
        if batch and size + item_size > MAX_BODY_BYTES:
            break
        batch.append(item)
        size += item_size + 1
    return batch


def record_failures(failures, batch, given_up, out):
    """Stop retrying operations Dalus rejected, and say which ones and why."""
    for failure in failures:
        index = failure.get("index")
        if isinstance(index, int) and 0 <= index < len(batch):
            entry = batch[index][0]
            given_up.add(entry["variableId"])
            out.write("failed %s: %s\n" % (entry["label"], failure.get("message", "")))
        else:
            # No position to tie it to: stop retrying this whole batch rather than loop on it.
            given_up.update(e["variableId"] for e, _, _ in batch)
            out.write("failed: %s\n" % failure.get("message", ""))


def cmd_push(client, args, out):
    """Make Dalus hold the repository's values. Each round reads the branch, plans the writes and
    sends them with that read's revision, so no write lands on a state of the branch this script
    has not read: Dalus answers 409 revision_conflict and the next round reads again. A change
    someone made before the read is overwritten, because the repository is the source here."""
    model_id, branch, entries = load_mapping(args.config)
    branch_id = resolve_branch(client, model_id, branch)
    cache, given_up = {}, set()
    written = collections.Counter()  # confirmed writes per variable, so a value Dalus drops is not retried forever
    retries = 0  # rounds that ended without a confirmed write: conflicts and lost answers
    cap = MAX_OPERATIONS_PER_WRITE  # halved if this deployment allows fewer operations per write
    unconfirmed = False  # did the last round end without a confirmed write?
    while retries <= MAX_PUSH_ROUNDS:
        rows, revision = compare(client, model_id, branch_id, entries, cache)
        plan = []
        for entry, value, variable, found in rows:
            if not found or entry["variableId"] in given_up:
                continue
            blockers = write_blockers(value, variable, found)
            if not blockers and written[entry["variableId"]] >= WRITES_BEFORE_GIVING_UP:
                blockers = ["Dalus did not keep the value after %d confirmed writes" % WRITES_BEFORE_GIVING_UP]
            if not blockers and _too_large(entry, value):
                blockers = ["the value is too large for one request"]
            if blockers:
                out.write("skip %s: %s\n" % (entry["label"], "; ".join(blockers)))
                given_up.add(entry["variableId"])
                continue
            plan.append((entry, value, variable))
        if not plan:
            unconfirmed = False
            break
        batch = _first_batch(plan, cap)
        for entry, value, variable in batch:
            out.write("plan %s: %s -> %s\n" % (entry["label"], _show_value(variable["value"]), _show_value(value)))
        if not args.apply:
            if len(plan) > len(batch):
                out.write("... and %d more in later batches.\n" % (len(plan) - len(batch)))
            out.write("Dry run: nothing was written. Run again with --apply.\n")
            return EXIT_DIFFERENT
        body = {
            "expectedRevision": revision,
            "operations": [_operation(e, v) for e, v, _ in batch],
        }
        refused = False  # set only by the 422 handler: Dalus applied nothing on purpose
        try:
            result = client.post(model_path(model_id) + "/branches/" + urllib.parse.quote(branch_id, safe="") + "/changes", body)
        except TRANSPORT_ERRORS as error:
            # The connection broke after sending: the write may have landed. Read again, never resend blindly.
            out.write("No readable answer to the write (%s); reading the branch again.\n" % type(error).__name__)
            retries += 1
            unconfirmed = True
            continue
        except ApiError as error:
            if error.code == "revision_conflict":
                out.write("The branch changed since it was read; nothing was written. Reading it again.\n")
                retries += 1
                unconfirmed = True
                continue
            if error.status in UNCONFIRMED_STATUSES:
                out.write("Dalus could not confirm the write (%s); reading the branch again.\n" % error)
                client.sleep(error.retry_after or 5)
                retries += 1
                unconfirmed = True
                continue
            if error.status == 413 and len(batch) == 1:
                out.write("skip %s: the value is too large for this deployment's requests\n" % batch[0][0]["label"])
                given_up.add(batch[0][0]["variableId"])
                continue
            if error.status in (400, 413) and len(batch) > 1:
                # Request validation failed, so nothing was applied. The likeliest cause is a deployment
                # whose caps (PUBLIC_API_MAX_OPERATIONS, PUBLIC_API_MAX_BODY_BYTES) are lower: halve and send again.
                cap = len(batch) // 2
                out.write("Dalus refused the batch (%s); sending smaller batches of %d.\n" % (error, cap))
                continue
            if error.code != "no_changes_applied":
                raise
            # With no per-operation details, the whole batch is given up rather than sent again.
            refused = True
            result = {"appliedOperationCount": 0,
                      "failedOperations": error.body.get("details") or [{"message": str(error)}]}
        applied = result.get("appliedOperationCount")
        if not (isinstance(applied, int) and not isinstance(applied, bool) and (applied >= 1 or refused and applied == 0)):
            # A 200 says at least one change applied; one that does not say so is no answer: read the branch instead.
            out.write("No readable answer to the write (no applied count); reading the branch again.\n")
            retries += 1
            unconfirmed = True
            continue
        unconfirmed = False
        out.write("Dalus applied %d of %d changes.\n" % (applied, len(batch)))
        record_failures(result.get("failedOperations", []), batch, given_up, out)
        failed = {i for i in (f.get("index") for f in result.get("failedOperations", [])) if isinstance(i, int)}
        if result.get("appliedOperationCount"):
            written.update(e["variableId"] for i, (e, _, _) in enumerate(batch) if i not in failed)
    if unconfirmed:
        out.write("Gave up after %d retries: the branch kept changing, or Dalus could not confirm the writes.\n" % MAX_PUSH_ROUNDS)
    out.write("Verifying:\n")
    rows, _ = compare(client, model_id, branch_id, entries, {})
    return EXIT_OK if report(rows, out) else EXIT_DIFFERENT


def _yaml_scalar(value):
    """Plain when this script's own loader reads it back as the same text (gram, watt hour, a UUID),
    JSON-quoted otherwise (sensor #1, 010, yes), so a pasted line means what was printed."""
    if value is None:
        return "null"
    try:
        yaml, loader = _yaml_loader()
        plain = "\n" not in value and yaml.load("k: " + value, Loader=loader) == {"k": value}
    except Exception:
        plain = False
    if plain:
        return value
    quoted = json.dumps(value, ensure_ascii=False)
    for char in _YAML_1_1_LINE_BREAKS:  # escaped, so the loader's raw-character refusal does not trip
        quoted = quoted.replace(char, "\\u%04x" % ord(char))
    return quoted


def _comment(value):
    """One line of a YAML comment: whitespace collapsed, other control characters escaped."""
    text = re.sub(r"\s+", " ", value)
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", lambda m: "\\u%04x" % ord(m.group()), text)


def cmd_discover(client, args, out):
    if args.what == "models":
        models, _ = client.pages("/api/v1/models", {}, "models")
        for model in models:
            out.write("%s  %s  (%s)\n" % (model["modelId"], _comment(model["name"]), model.get("slug", "")))
        return EXIT_OK
    if not args.model:
        raise ConfigError("discover %s needs --model" % args.what)
    if args.what == "branches":
        branches, _ = client.pages(model_path(args.model) + "/branches", {}, "branches")
        for branch in branches:
            out.write("%s  %s  slug=%s  %s\n" % (branch["branchId"], _comment(branch["name"]), branch["slug"], branch.get("status", "")))
        return EXIT_OK
    branch_id = resolve_branch(client, args.model, args.branch)
    if args.what == "parts":
        parts, _ = client.pages(model_path(args.model), {"branchId": branch_id, "collections": "parts", "modelSearchTerms": args.search}, "parts", model_read=True)
        for part in parts:
            out.write("%s  %s\n" % (part["id"], _comment(str(part.get("label") or part.get("name", "")))))
        return EXIT_OK
    args.part = args.part.strip() if args.part else args.part
    if args.part and args.search:
        raise ConfigError("Use either --part or --search, not both.")
    query = {"branchId": branch_id, "collections": "variables", "partId": args.part, "modelSearchTerms": args.search}
    variables, last_page = client.pages(model_path(args.model), query, "variables", model_read=True)
    if args.part and args.part in (last_page.get("notFound") or []):
        raise ConfigError("No part %s on this branch. List parts with: discover parts --model %s" % (args.part, args.model))
    out.write("# Paste the entries you need under `parameters:` and set file and key.\n")
    for variable in variables:
        out.write("- file: TODO\n  key: TODO  # %s = %s\n  variableId: %s\n  unitName: %s\n  prefix: %s\n" % (
            _comment(variable.get("name", "")), _comment(_show(variable.get("value"))), _yaml_scalar(variable["id"]),
            _yaml_scalar(variable.get("unitName")), _yaml_scalar(variable.get("prefix"))))
    return EXIT_OK


def _is_uuid(value):
    """Only the canonical hyphenated form counts as a branch id; anything else is a slug."""
    if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", value):
        return False
    uuid.UUID(value)
    return True


class _Redacting:
    """Everything the script prints goes through here, so the key cannot reach CI logs even when a
    server or gateway quotes it back in an error."""

    def __init__(self, out, secret):
        self.out, self.secret = out, secret

    def write(self, text):
        if self.secret:
            text = text.replace(self.secret, "***")
        return self.out.write(text)


def main(argv=None, environ=None, out=None):
    environ = os.environ if environ is None else environ
    out = out or sys.stdout
    # No abbreviations: `push --a` must not mean --apply.
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "push"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--config", default="dalus-params.yaml")
    commands.choices["push"].add_argument("--apply", action="store_true", help="write to Dalus (default: dry run)")
    discover = commands.add_parser("discover", allow_abbrev=False)
    discover.add_argument("what", choices=["models", "branches", "parts", "variables"])
    discover.add_argument("--model")
    discover.add_argument("--branch", default="main")
    discover.add_argument("--part", help="list one part's variables")
    discover.add_argument("--search", help="comma-separated search terms")
    args = parser.parse_args(argv)
    out = _Redacting(out, environ.get("DALUS_API_KEY"))
    try:
        client = DalusClient(environ.get("DALUS_API_URL"), environ.get("DALUS_API_KEY"))
        return {"check": cmd_check, "push": cmd_push, "discover": cmd_discover}[args.command](client, args, out)
    except (ConfigError, ApiError) as error:
        out.write("error: %s\n" % error)
    except Exception as error:  # network failures, a cut-off response, an unexpected body
        out.write("error: %s: %s\n" % (type(error).__name__, error))
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
