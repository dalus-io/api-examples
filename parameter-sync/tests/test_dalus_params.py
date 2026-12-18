import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import dalus_params  # noqa: E402
from fake_dalus import API_KEY, FakeDalus  # noqa: E402

REAL_SLEEP = time.sleep


class Base(unittest.TestCase):
    def setUp(self):
        self.dalus = FakeDalus()
        self.capacity = self.dalus.add_variable("battery_capacity", 120, "watt hour", None)
        self.mass = self.dalus.add_variable("dry_mass", 4.2, "gram", "kilo")
        self.dalus.start()
        self.addCleanup(self.dalus.stop)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.write("config/flight.yaml", """
            power:
              battery_capacity: 120
            structure:
              dry_mass: 4.2
        """)
        self.write_mapping()

    def write(self, rel, text):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(textwrap.dedent(text).lstrip())
        return path

    def write_mapping(self, branch="main", extra=""):
        self.mapping = self.write("dalus-params.yaml", """
            model: %s
            branch: %s
            parameters:
              - file: config/flight.yaml
                key: power.battery_capacity
                variableId: %s
                unitName: watt hour
                prefix: null
              - file: config/flight.yaml
                key: structure.dry_mass
                variableId: %s
                unitName: gram
                prefix: kilo
            %s
        """ % (self.dalus.model_id, branch, self.capacity, self.mass, extra))

    def run_cli(self, *args, key=API_KEY):
        out = io.StringIO()
        env = {"DALUS_API_URL": self.dalus.url, "DALUS_API_KEY": key}
        current = dalus_params.time.sleep
        sleep = (lambda seconds: None) if current is REAL_SLEEP else current  # keep a test's own recorder
        with unittest.mock.patch.object(dalus_params.time, "sleep", sleep):  # Retry-After waits, but not in tests
            code = dalus_params.main(list(args) + ["--config", self.mapping], environ=env, out=out)
        return code, out.getvalue()


class CheckTests(Base):
    def test_passes_when_repo_and_dalus_agree(self):
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)
        self.assertIn("2 of 2 parameters match", out)

    def test_resolves_branch_slug_across_pages(self):
        self.write_mapping(branch="release-1")
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)
        reads = [p for m, p in self.dalus.requests if m == "GET" and "ids=" in p]
        self.assertIn(self.dalus.branches[1]["branchId"], reads[0])

    def test_fails_on_value_mismatch(self):
        self.dalus.variables[self.capacity]["value"] = 110
        code, out = self.run_cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn("power.battery_capacity", out)
        self.assertIn("value: repo 120, Dalus 110", out)

    def test_fails_on_unit_or_prefix_mismatch_even_if_value_matches(self):
        self.dalus.variables[self.mass]["prefix"] = None
        code, out = self.run_cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn("prefix: expected kilo, Dalus none", out)

    def test_fails_on_stale_formula_and_missing_variable(self):
        self.dalus.variables[self.capacity]["valueStatus"] = "stale"
        del self.dalus.variables[self.mass]
        code, out = self.run_cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn("Dalus value is stale", out)
        self.assertIn("not found in Dalus", out)

    def test_tolerance_applies_to_numbers_only(self):
        self.dalus.variables[self.mass]["value"] = 4.2000000001
        self.assertEqual(self.run_cli("check")[0], 1)
        with open(self.mapping) as fh:
            text = fh.read()
        with open(self.mapping, "w") as fh:
            fh.write(text.replace("prefix: kilo", "prefix: kilo\n    tolerance: 0.000001"))
        self.assertEqual(self.run_cli("check")[0], 0)

    def test_retries_after_429(self):
        self.dalus.rate_limits = 1
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)

    def test_bad_key_exits_2_with_request_id(self):
        code, out = self.run_cli("check", key="dal_wrong")
        self.assertEqual(code, 2, out)
        self.assertIn("401 unauthorized", out)
        self.assertIn("req-unauthorized", out)

    def test_refuses_plain_http_except_on_localhost(self):
        out = io.StringIO()
        env = {"DALUS_API_URL": "http://dalus.example.com", "DALUS_API_KEY": API_KEY}
        self.assertEqual(dalus_params.main(["check", "--config", self.mapping], environ=env, out=out), 2)
        self.assertIn("https", out.getvalue())

    def test_plain_http_needs_a_literal_loopback_origin(self):
        for url in ("http://localhost:3011.example.test:80", "http://user@localhost:3011", "http://localhost.example.com"):
            with self.assertRaises(dalus_params.ConfigError, msg=url):
                dalus_params.DalusClient(url, API_KEY)
        dalus_params.DalusClient("http://127.0.0.1:3011/", API_KEY)

    def test_branch_ids_match_in_any_case(self):
        self.write_mapping(branch=self.dalus.main.upper())
        self.assertEqual(self.run_cli("push", "--apply")[0], 0)

    def test_never_follows_a_redirect_with_the_key(self):
        other = FakeDalus()
        other.start()
        self.addCleanup(other.stop)
        self.dalus.redirect_to = other.url
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertEqual(other.requests, [], "the key went to the redirect target")

    def test_rejects_a_variable_mapped_twice(self):
        with open(self.mapping) as fh:
            text = fh.read()
        with open(self.mapping, "w") as fh:
            fh.write(text.replace(self.mass, self.capacity))
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("mapped more than once", out)

    def test_a_single_oversized_variable_is_read_through_paging(self):
        self.dalus.variables[self.capacity]["value"] = 120
        one = {"revision": "x" * 64, "model": {"variables": [self.dalus.variables[self.mass]]}, "notFound": []}
        self.dalus.variables[self.capacity]["description"] = "x" * 500
        self.dalus.max_ids_response_chars = len(json.dumps(one)) + 50
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)

    def test_branch_slug_that_is_not_a_hyphenated_uuid_is_a_slug(self):
        self.assertFalse(dalus_params._is_uuid("0123456789abcdef0123456789abcdef"))
        self.assertTrue(dalus_params._is_uuid(self.dalus.main))

    def test_a_read_by_id_without_its_model_is_refused(self):
        self.dalus.drop_model = True
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("invalid_response", out)

    def test_extra_fields_on_listings_change_nothing(self):
        self.dalus.listing_extra_model = {"branches": [{"branchId": "elsewhere", "slug": "main", "status": "active"}]}
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)

    def test_a_non_string_expression_is_left_for_a_person(self):
        self.dalus.variables[self.capacity]["expression"] = {"ref": "other"}
        self.dalus.variables[self.capacity]["value"] = 110
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("computes it from an expression", out)

    def test_a_value_that_is_one_branch_id_and_another_slug_is_refused(self):
        self.dalus.branches.append({"branchId": "c0ffee00-0000-4000-8000-000000000001", "name": "x", "slug": self.dalus.main, "status": "active"})
        self.write_mapping(branch=self.dalus.main)
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("another branch's slug", out)

    def test_a_branch_id_never_falls_back_to_a_slug(self):
        gone = "c0ffee00-0000-4000-8000-000000000003"
        self.dalus.branches[0]["slug"] = gone  # main's slug is a deleted branch's id
        self.write_mapping(branch=gone)
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 2, out)
        self.assertFalse([r for r in self.dalus.requests if r[0] == "POST"])

    def test_comments_escape_control_characters(self):
        self.assertEqual(dalus_params._comment("a\x00b"), "a\\u0000b")

    def test_an_unknown_branch_id_is_refused(self):
        self.write_mapping(branch="c0ffee00-0000-4000-8000-000000000002")
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)

    def test_json_parameter_files_work(self):
        self.write("config/flight.json", json.dumps({"power": {"battery_capacity": 120}, "structure": {"dry_mass": 4.2}}))
        with open(self.mapping) as fh:
            text = fh.read()
        with open(self.mapping, "w") as fh:
            fh.write(text.replace("flight.yaml", "flight.json"))
        self.assertEqual(self.run_cli("check")[0], 0)


class InputTests(Base):
    """Config, repository files and the key are input from people: refuse what is ambiguous."""

    def replace_in_mapping(self, old, new):
        with open(self.mapping) as fh:
            text = fh.read()
        assert old in text, old
        with open(self.mapping, "w") as fh:
            fh.write(text.replace(old, new))

    def test_scientific_notation_in_yaml_is_a_number(self):
        self.dalus.variables[self.mass]["value"] = 0.000001
        self.write("config/flight.yaml", "power:\n  battery_capacity: 120\nstructure:\n  dry_mass: 1e-6\n")
        self.assertEqual(self.run_cli("check")[0], 0)

    def test_duplicate_yaml_keys_are_refused(self):
        self.write("config/flight.yaml", "power:\n  battery_capacity: 120\npower:\n  battery_capacity: 99\nstructure:\n  dry_mass: 4.2\n")
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("duplicate key", out)

    def test_empty_parameter_list_is_refused(self):
        self.mapping = self.write("dalus-params.yaml", "model: %s\nbranch: main\nparameters: []\n" % self.dalus.model_id)
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("parameters", out)

    def test_bad_tolerance_is_refused(self):
        for bad in ("true", ".inf", "-1", "null", "'0.1'"):
            self.write_mapping()
            self.replace_in_mapping("prefix: kilo", "prefix: kilo\n    tolerance: " + bad)
            code, out = self.run_cli("check")
            self.assertEqual(code, 2, bad + ": " + out)
            self.assertIn("tolerance", out)

    def test_unquoted_numeric_branch_is_refused(self):
        self.write_mapping(branch="010")
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("quote", out)

    def test_malformed_yaml_exits_2_without_traceback(self):
        self.write("config/flight.yaml", "power: [unclosed\n")
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertNotIn("Traceback", out)

    def test_key_with_control_characters_is_refused_without_echo(self):
        code, out = self.run_cli("check", key="dal_SECRET\n")
        self.assertEqual(code, 2, out)
        self.assertNotIn("dal_SECRET", out)

    def test_exact_comparison_for_large_integers(self):
        self.dalus.variables[self.capacity]["value"] = 1e21
        self.write("config/flight.yaml", "power:\n  battery_capacity: 1000000000000000000001\nstructure:\n  dry_mass: 4.2\n")
        self.assertEqual(self.run_cli("check")[0], 1)

    def test_loopback_http_bypasses_proxies(self):
        with unittest.mock.patch.dict(os.environ, {"http_proxy": "http://proxy.example:3128"}, clear=True):
            loopback = dalus_params.DalusClient("http://127.0.0.1:9", API_KEY)
            remote = dalus_params.DalusClient("https://dalus.example.com", API_KEY)
        proxies = lambda c: [h.proxies for h in c.opener.handlers if getattr(h, "proxies", None)]
        self.assertEqual(proxies(loopback), [])
        self.assertEqual(proxies(remote), [{"http": "http://proxy.example:3128"}])

    def test_oversized_id_reads_are_split(self):
        # Room for one variable per read, not two: the script must split the read and still match.
        one = {"revision": "x" * 64, "model": {"variables": [self.dalus.variables[self.capacity]]}, "notFound": []}
        self.dalus.max_ids_response_chars = len(json.dumps(one)) + 20
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)
        self.assertTrue(any(code == 400 for code in self.dalus.statuses))


class FidelityTests(Base):
    """Class A: a repository value is compared and written only as what the engineer wrote, and only
    when Dalus (JSON numbers, the v1 write schema) can hold it exactly."""

    def flight(self, capacity, mass="4.2"):
        self.write("config/flight.yaml", "power:\n  battery_capacity: %s\nstructure:\n  dry_mass: %s\n" % (capacity, mass))

    def test_yaml_1_1_spellings_are_refused_not_reinterpreted(self):
        for ambiguous in ("010", "0120", "off", "yes", "1:30", "1_000"):
            self.flight(ambiguous)
            code, out = self.run_cli("check")
            self.assertEqual(code, 2, ambiguous + ": " + out)
            self.assertIn("quote it", out)

    def test_numbers_follow_yaml_1_2_and_other_spellings_are_text_or_refused(self):
        refused = ("0b10", "1.2_3", "0010")
        for text in refused:
            self.flight(text)
            code, out = self.run_cli("check")
            self.assertEqual(code, 2, text + ": " + out)
        for text, number in (("-.5", -0.5), ("0o10", 8), ("0x10", 16), ("1.5E3", 1500.0)):
            self.dalus.variables[self.capacity]["value"] = number
            self.flight(text)
            code, out = self.run_cli("check")
            self.assertEqual(code, 0, text + ": " + out)

    def test_numbers_that_a_double_cannot_hold_are_refused(self):
        for text in ("9007199254740993e0", "9007199254740993.0", "1e-400", "1e400"):
            self.flight(text)
            code, out = self.run_cli("check")
            self.assertEqual(code, 2, text + ": " + out)
            self.assertIn("exactly", out)

    def test_json_numbers_get_the_same_check(self):
        self.write("config/flight.json", '{"power": {"battery_capacity": 1e-400}, "structure": {"dry_mass": 4.2}}')
        with open(self.mapping) as fh:
            text = fh.read()
        with open(self.mapping, "w") as fh:
            fh.write(text.replace("flight.yaml", "flight.json"))
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)

    def test_duplicate_keys_inside_a_merge_source_are_refused(self):
        self.write("config/flight.yaml", "power:\n  <<: {battery_capacity: 40, battery_capacity: 120}\nstructure:\n  dry_mass: 4.2\n")
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("duplicate key", out)

    def test_chained_merges_are_not_duplicates(self):
        self.write("config/flight.yaml", "d: &d {dry_mass: 1, battery_capacity: 1}\npower: &p {<<: *d, battery_capacity: 120}\nstructure: {<<: *p, dry_mass: 4.2}\n")
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)

    def test_two_merge_keys_in_one_mapping_are_refused(self):
        self.write("config/flight.yaml", "a: &a {battery_capacity: 120}\nb: &b {battery_capacity: 200}\npower:\n  <<: *a\n  <<: *b\nstructure:\n  dry_mass: 4.2\n")
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)

    def test_extra_digits_a_double_drops_are_refused(self):
        for text in ("119.9999999999999999", "9007199254740992.5"):
            self.flight(text)
            code, out = self.run_cli("check")
            self.assertEqual(code, 2, text + ": " + out)
            self.assertIn("exactly", out)
        for text in ("0.1", "1.20e2", "0.30000000000000004", "1e-6"):
            self.dalus.variables[self.capacity]["value"] = float(text)
            self.flight(text)
            self.assertEqual(self.run_cli("check")[0], 0, text)

    def test_a_huge_exponent_is_refused_quickly(self):
        self.flight("1e4000000000")
        started = time.monotonic()
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertLess(time.monotonic() - started, 1)

    def test_an_integer_too_large_for_a_double_is_skipped_not_a_crash(self):
        self.flight(str(10 ** 309))
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("larger than", out)

    def test_large_dalus_numbers_are_read_as_doubles(self):
        self.dalus.variables[self.capacity]["value"] = 2 ** 60  # JavaScript sends 1152921504606847000
        self.dalus.raw_numbers = {self.capacity: "1152921504606847000"}
        self.flight("1152921504606846976.0")
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)

    def test_line_breaks_yaml_1_2_does_not_know_are_refused(self):
        for char in ("\u2028", "\u2029", "\u0085"):
            self.write("config/flight.yaml", "power:\n  battery_capacity: 120  # old%s  dry_mass: 1\nstructure:\n  dry_mass: 4.2\n" % char)
            code, out = self.run_cli("check")
            self.assertEqual(code, 2, repr(char) + ": " + out)
            self.assertIn("U+", out)

    def test_yaml_merge_keys_still_work(self):
        self.write("config/flight.yaml", "base: &base\n  dry_mass: 4.2\npower:\n  battery_capacity: 120\nstructure:\n  <<: *base\n")
        code, out = self.run_cli("check")
        self.assertEqual(code, 0, out)

    def test_large_integers_compare_exactly_even_with_tolerance(self):
        self.dalus.variables[self.capacity]["value"] = 1e21
        self.flight("1000000000000000000001")
        with open(self.mapping) as fh:
            text = fh.read()
        with open(self.mapping, "w") as fh:
            fh.write(text.replace("prefix: null", "prefix: null\n    tolerance: 0.1", 1))
        self.assertEqual(self.run_cli("check")[0], 1)

    def test_values_dalus_cannot_hold_exactly_are_not_written(self):
        for value, reason in (("9007199254740993", "larger than"), ("[1, null]", "array elements"), ("[[1], [2]]", "array elements")):
            self.flight(value)
            code, out = self.run_cli("push", "--apply")
            self.assertEqual(code, 1, value + ": " + out)
            self.assertIn(reason, out)
        self.assertFalse([r for r in self.dalus.requests if r[0] == "POST"])

    def test_array_element_kinds_are_compared_by_position(self):
        self.dalus.variables[self.capacity].update(value=[1, True], expression="[1,true]", dataType="array", arrayExpressions=["1", "true"])
        self.flight("[true, 1]")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("element 0", out)

    def test_an_emptied_array_can_be_filled_again(self):
        self.dalus.variables[self.capacity].update(value=[], expression="[]", dataType="array", arrayExpressions=[])
        self.flight("[1, 2]")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)

    def test_string_and_number_are_told_apart_in_the_report(self):
        self.flight("'120'")
        code, out = self.run_cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn('value: repo "120", Dalus 120', out)

    def test_array_element_kinds_must_match(self):
        self.dalus.variables[self.capacity].update(value=[1, 2], expression="[1,2]", dataType="array", arrayExpressions=["1", "2"])
        self.flight('["1", "2"]')
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("element 0 is a string, Dalus a number", out)


class OverwriteTests(Base):
    """Class B: push overwrites only the literal state Dalus's own writer leaves for a value."""

    def setUp(self):
        super().setUp()
        self.write("config/flight.yaml", "power:\n  battery_capacity: [5, 10, 15]\nstructure:\n  dry_mass: 4.2\n")
        self.dalus.variables[self.capacity].update(value=[5, 10], expression="[5,10]", dataType="array", arrayExpressions=["5", "10"])

    def test_plain_arrays_are_pushed_and_pushed_again(self):
        self.assertEqual(self.run_cli("push", "--apply")[0], 0)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], [5, 10, 15])
        self.write("config/flight.yaml", "power:\n  battery_capacity: [6]\nstructure:\n  dry_mass: 4.2\n")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], [6])

    def test_a_plain_value_beyond_2_53_is_not_a_formula(self):
        variable = {"value": float(2 ** 60), "expression": "1152921504606847000", "dataType": "primitive"}
        self.assertFalse(dalus_params.computed_by_expression(variable))

    def test_inconsistent_array_state_is_left_for_a_person(self):
        self.dalus.variables[self.capacity].update(value=120, expression="120", dataType="array", arrayExpressions=["120", "7"])
        self.write("config/flight.yaml", "power:\n  battery_capacity: 150\nstructure:\n  dry_mass: 4.2\n")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("skip power.battery_capacity: Dalus computes it from an expression", out)

    def test_literal_expression_must_equal_the_stored_value(self):
        self.dalus.variables[self.capacity].update(value=[5, 10], expression="[5,11]")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("computes it from an expression", out)


class PushTests(Base):
    def setUp(self):
        super().setUp()
        self.write("config/flight.yaml", """
            power:
              battery_capacity: 150
            structure:
              dry_mass: 4.2
        """)

    def test_dry_run_changes_nothing(self):
        code, out = self.run_cli("push")
        self.assertEqual(code, 1, out)
        self.assertIn("plan power.battery_capacity: 120 -> 150", out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 120)
        self.assertFalse([r for r in self.dalus.requests if r[0] == "POST"])

    def test_apply_writes_with_expected_revision_and_verifies(self):
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 150)
        self.assertIn("2 of 2 parameters match", out)

    def test_retries_after_revision_conflict(self):
        self.dalus.conflicts_before_write = 1
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("changed since it was read", out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 150)

    def test_gives_up_after_repeated_conflicts(self):
        self.dalus.conflicts_before_write = 99
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 120)
        self.assertIn("Gave up", out)

    def test_success_on_the_last_round_is_not_reported_as_giving_up(self):
        self.dalus.conflicts_before_write = dalus_params.MAX_PUSH_ROUNDS - 1
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Gave up", out)

    def test_a_failure_without_an_index_is_still_reported(self):
        out = io.StringIO()
        batch = [({"label": "power.battery_capacity", "variableId": "x"}, 1, {})]
        given_up = set()
        dalus_params.record_failures([{"message": "boom"}], batch, given_up, out)
        self.assertIn("failed: boom", out.getvalue())
        self.assertEqual(given_up, {"x"})

    def test_lost_response_is_reread_not_resent_blindly(self):
        self.dalus.lose_write_responses = 1
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        posts = [r for r in self.dalus.requests if r[0] == "POST"]
        self.assertEqual(len(posts), 1, "the re-read showed the write landed, so nothing is resent")

    def test_refuses_unit_mismatch_and_formulas(self):
        self.dalus.variables[self.mass]["unitName"] = "pound"
        self.dalus.variables[self.capacity]["expression"] = "${x} * 2"
        self.write("config/flight.yaml", """
            power:
              battery_capacity: 150
            structure:
              dry_mass: 5
        """)
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("skip power.battery_capacity: Dalus computes it from an expression", out)
        self.assertIn("skip structure.dry_mass: unitName: expected gram, Dalus pound", out)
        self.assertFalse([r for r in self.dalus.requests if r[0] == "POST"])

    def test_pushes_typed_numbers_that_dalus_stores_as_constant_expressions(self):
        # The app stores a typed 120 as expression "120"; only `${...}` references make a formula.
        self.dalus.variables[self.capacity]["expression"] = "120"
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 150)

    def test_refuses_to_change_the_kind_of_value(self):
        # A YAML string must never be written over a number (or the reverse).
        self.write("config/flight.yaml", "power:\n  battery_capacity: '150'\nstructure:\n  dry_mass: 4.2\n")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("skip power.battery_capacity: repo has a string, Dalus a number", out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 120)

    def test_refuses_array_element_formulas_and_other_expressions(self):
        self.dalus.variables[self.capacity]["arrayExpressions"] = ["${a}", "7"]
        self.dalus.variables[self.mass]["expression"] = "2 + 2.2"
        self.write("config/flight.yaml", "power:\n  battery_capacity: 150\nstructure:\n  dry_mass: 5\n")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("skip power.battery_capacity: Dalus computes it from an expression", out)
        self.assertIn("skip structure.dry_mass: Dalus computes it from an expression", out)
        self.assertFalse([r for r in self.dalus.requests if r[0] == "POST"])

    def test_reports_applied_counts_from_the_response(self):
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("plan power.battery_capacity: 120 -> 150", out)
        self.assertIn("Dalus applied 1 of 1 changes", out)

    def test_lost_connection_after_a_write_is_reread(self):
        calls = []
        real_post = dalus_params.DalusClient.post

        def flaky_post(client, path, body):
            calls.append(path)
            result = real_post(client, path, body)
            if len(calls) == 1:
                raise ConnectionResetError("connection reset after the write landed")
            return result

        with unittest.mock.patch.object(dalus_params.DalusClient, "post", flaky_post):
            code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1, "the re-read showed it landed; nothing resent")

    def test_waits_retry_after_before_the_next_round_after_503(self):
        self.dalus.lose_write_responses = 1
        slept = []
        with unittest.mock.patch.object(dalus_params.time, "sleep", slept.append):
            code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertTrue(slept, "slept before reading again")

    def test_the_key_never_appears_in_output(self):
        self.dalus.echo_key_in_errors = True
        self.write_mapping(branch="release-1")  # the write gets a 409 whose message quotes the header
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 2, out)
        self.assertIn("branch_read_only", out)
        self.assertNotIn(API_KEY, out)

    def test_gateway_timeout_and_unreadable_success_are_reread(self):
        for broken in ("504", "truncated"):
            self.setUp()
            calls = []
            real_post = dalus_params.DalusClient.post

            def flaky_post(client, path, body):
                calls.append(path)
                result = real_post(client, path, body)
                if len(calls) == 1:
                    if broken == "504":
                        raise dalus_params.ApiError(504, {"code": "gateway_timeout", "message": "upstream timed out"})
                    raise json.JSONDecodeError("Unterminated string", "{", 1)
                return result

            with unittest.mock.patch.object(dalus_params.DalusClient, "post", flaky_post):
                code, out = self.run_cli("push", "--apply")
            self.assertEqual(code, 0, broken + ": " + out)
            self.assertEqual(len(calls), 1, broken + ": re-read showed it landed; nothing resent")

    def test_many_large_batches_are_not_cut_short_by_the_retry_budget(self):
        with unittest.mock.patch.object(dalus_params, "MAX_BODY_BYTES", 300):
            extra = "".join("  - file: config/flight.yaml\n    key: many.v%d\n    variableId: %s\n    unitName: null\n    prefix: null\n"
                            % (i, self.dalus.add_variable("v%d" % i, 0)) for i in range(14))
            with open(self.mapping, "a") as fh:
                fh.write(extra)
            self.write("config/flight.yaml", "power:\n  battery_capacity: 150\nstructure:\n  dry_mass: 4.2\nmany:\n" + "".join("  v%d: %d\n" % (i, i + 1) for i in range(14)))
            code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Gave up", out)

    def test_a_value_dalus_does_not_keep_is_given_up_not_looped(self):
        self.dalus.ignore_writes_to = {self.capacity}
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("Dalus did not keep", out)

    def test_a_single_operation_too_large_for_a_request_is_skipped(self):
        with unittest.mock.patch.object(dalus_params, "MAX_BODY_BYTES", 50):
            code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("too large for one request", out)

    def test_the_key_is_redacted_before_an_error_body_is_shortened(self):
        self.dalus.raw_error_echoing_key = True
        self.write_mapping(branch="release-1")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 2, out)
        self.assertNotIn(API_KEY[:12], out)

    def test_a_refused_write_without_details_is_given_up_once(self):
        self.dalus.refuse_writes_without_details = True
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertNotIn("did not keep", out)
        self.assertEqual(len([r for r in self.dalus.requests if r[0] == "POST"]), 1)

    def test_unreadable_success_bodies_are_reread(self):
        for body in (b"null", b'{"applied\xe2'):
            self.setUp()
            self.dalus.write_response_override = body
            code, out = self.run_cli("push", "--apply")
            self.assertEqual(code, 0, repr(body) + ": " + out)
            self.assertIn("No readable answer", out)

    def test_abbreviated_options_are_not_accepted(self):
        with self.assertRaises(SystemExit):
            self.run_cli("push", "--a")
        self.assertFalse([r for r in self.dalus.requests if r[0] == "POST"])

    def test_a_success_without_an_applied_count_is_not_trusted(self):
        for body in (b"{}", b'{"appliedOperationCount": 0}', b'{"appliedOperationCount": 0, "refused": true}'):
            self.setUp()
            self.dalus.write_response_override = body
            self.dalus.write_response_sticky = True
            self.dalus.ignore_writes_to = {self.capacity}  # nothing landed: the re-read must show it
            code, out = self.run_cli("push", "--apply")
            self.assertEqual(code, 1, repr(body) + ": " + out)
            self.assertLessEqual(len([r for r in self.dalus.requests if r[0] == "POST"]), dalus_params.MAX_PUSH_ROUNDS + 1)

    def test_a_model_page_without_a_revision_is_refused(self):
        self.dalus.omit_revision = True
        code, out = self.run_cli("check")
        self.assertEqual(code, 2, out)
        self.assertIn("revision", out)

    def test_a_lower_operations_cap_halves_the_batch(self):
        self.dalus.max_operations = 1
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.write("config/flight.yaml", "power:\n  battery_capacity: 160\nstructure:\n  dry_mass: 4.3\n")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("smaller batches", out)

    def test_a_lower_body_cap_halves_the_batch(self):
        self.write("config/flight.yaml", "power:\n  battery_capacity: 160\nstructure:\n  dry_mass: 4.3\n")
        self.dalus.max_body_bytes = 230  # one operation fits, two do not
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("smaller batches", out)

    def test_an_operation_too_large_for_the_deployment_is_skipped(self):
        self.dalus.max_body_bytes = 50
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertIn("too large for this deployment", out)

    def test_reports_partial_failure(self):
        self.write("config/flight.yaml", """
            power:
              battery_capacity: 150
            structure:
              dry_mass: 5
        """)
        self.dalus.fail_ids = {self.mass}
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.dalus.variables[self.capacity]["value"], 150)
        self.assertIn("failed structure.dry_mass", out)

    def test_read_only_branch_stops(self):
        self.write_mapping(branch="release-1")
        code, out = self.run_cli("push", "--apply")
        self.assertEqual(code, 2, out)
        self.assertIn("branch_read_only", out)


class DiscoverTests(Base):
    def run_discover(self, *args):
        out = io.StringIO()
        env = {"DALUS_API_URL": self.dalus.url, "DALUS_API_KEY": API_KEY}
        return dalus_params.main(["discover"] + list(args), environ=env, out=out), out.getvalue()

    def test_lists_models_branches_parts_and_variables(self):
        self.assertIn("Cubesat", self.run_discover("models")[1])
        code, out = self.run_discover("branches", "--model", self.dalus.model_id)
        self.assertIn("release-1", out)
        self.assertIn("Power subsystem", self.run_discover("parts", "--model", self.dalus.model_id, "--branch", "main")[1])
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--branch", "main", "--part", "part-power")
        self.assertEqual(code, 0, out)
        self.assertIn(self.capacity, out)
        self.assertIn("variableId: " + self.mass, out)
        self.assertIn("prefix: kilo", out)

    def test_part_and_search_cannot_be_combined(self):
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--part", "part-power", "--search", "a")
        self.assertEqual(code, 2, out)
        self.assertIn("either --part or --search", out)

    def test_unknown_part_is_an_error(self):
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--part", "no-such-part")
        self.assertEqual(code, 2, out)
        self.assertIn("no-such-part", out)

    def test_paging_stops_if_next_offset_does_not_advance(self):
        self.dalus.stuck_next_offset = True
        self.dalus.page_size = 1
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--search", "a")
        self.assertEqual(code, 2, out)

    def test_part_id_is_trimmed(self):
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--part", " part-power ")
        self.assertEqual(code, 0, out)
        self.assertIn(self.capacity, out)

    def test_quoted_ids_keep_characters_outside_the_basic_plane(self):
        self.assertEqual(dalus_params._yaml_scalar("\U0001F680 #1"), '"\U0001F680 #1"')

    def test_a_paged_model_read_without_a_revision_is_refused(self):
        self.dalus.omit_revision = True
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--search", "battery")
        self.assertEqual(code, 2, out)
        self.assertIn("revision", out)

    def test_listings_need_no_revision(self):
        self.dalus.omit_revision = True
        code, out = self.run_discover("branches", "--model", self.dalus.model_id)
        self.assertEqual(code, 0, out)

    def test_line_break_characters_are_escaped_in_pasteable_output(self):
        printed = dalus_params._yaml_scalar("watt\u2028hour")
        self.assertNotIn("\u2028", printed)
        path = os.path.join(self.dir, "pasted.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("unit: %s\n" % printed)
        self.assertEqual(dalus_params.load_structured(path), {"unit": "watt\u2028hour"})

    def test_ids_are_quoted_in_pasteable_output(self):
        self.dalus.variables["sensor #1"] = {"id": "sensor #1", "name": "odd", "value": 1, "unitName": None, "prefix": None}
        self.dalus.part_variables["part-power"].append("sensor #1")
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--part", "part-power")
        self.assertIn('variableId: "sensor #1"', out)

    def test_variables_page_through_results(self):
        self.dalus.page_size = 1
        code, out = self.run_discover("variables", "--model", self.dalus.model_id, "--branch", "main", "--search", "a")
        self.assertIn(self.capacity, out)
        self.assertIn(self.mass, out)


if __name__ == "__main__":
    unittest.main()
