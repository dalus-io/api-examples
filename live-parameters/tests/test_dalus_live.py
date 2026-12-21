import io
import math
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import dalus_live  # noqa: E402
import power_budget  # noqa: E402
from dalus_live import Dalus  # noqa: E402
from fake_live_dalus import API_KEY, FakeDalus  # noqa: E402


class FakeTestCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDalus().start()
        self.addCleanup(self.fake.stop)
        f = self.fake
        self.power = f.add_part("Power subsystem")
        self.payload = f.add_part("Payload")
        self.avionics = f.add_part("Avionics")
        self.orbit = f.add_part("Orbit")
        self.capacity = f.add_variable("battery_capacity", 120, "watt hour", None, self.power)
        self.max_dod = f.add_variable("max_depth_of_discharge", 30, "percentage", None, self.power)
        self.payload_power = f.add_variable("power", 18, "watt", None, self.payload)
        self.avionics_power = f.add_variable("power", 9, "watt", None, self.avionics)
        self.eclipse = f.add_variable("eclipse_duration", 2100, "second", None, self.orbit)
        self.slept = []

    def dalus(self, **kwargs):
        kwargs.setdefault("model", self.fake.model_id)
        return Dalus(self.fake.url, API_KEY, sleep=self.slept.append, **kwargs)

    def environ(self, **extra):
        env = {"DALUS_API_URL": self.fake.url, "DALUS_API_KEY": API_KEY, "DALUS_MODEL": self.fake.model_id}
        env.update(extra)
        return env

    def run_cli(self, *argv, **env):
        out = io.StringIO()
        code = dalus_live.main(list(argv), environ=self.environ(**env), out=out)
        return code, out.getvalue()


class LookupTests(FakeTestCase):
    def test_reads_a_parameter_by_part_and_name(self):
        dalus = self.dalus()
        p = dalus.parameter("battery_capacity", part="Power subsystem")
        self.assertEqual((p.value, p.unit, p.prefix, p.name, p.part, p.id), (120, "watt hour", None, "battery_capacity", "Power subsystem", self.capacity))
        self.assertEqual(dalus.revision, self.fake.revision())
        self.assertEqual(dalus.branch_id, self.fake.main)

    def test_a_unique_name_needs_no_part(self):
        self.assertEqual(self.dalus().parameter("eclipse_duration").value, 2100)

    def test_the_same_name_in_two_parts_is_refused_without_a_part(self):
        with self.assertRaises(dalus_live.AmbiguousName) as caught:
            self.dalus().parameter("power")
        self.assertIn("Payload", str(caught.exception))
        self.assertIn("Avionics", str(caught.exception))

    def test_the_part_picks_one_of_two_same_named_variables(self):
        dalus = self.dalus()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
        self.assertEqual(dalus.parameter("power", part="Avionics").value, 9)

    def test_a_part_can_be_named_by_id(self):
        self.assertEqual(self.dalus().parameter("power", part=self.avionics).value, 9)

    def test_two_parts_with_one_label_are_refused_and_their_ids_work(self):
        second = self.fake.add_part("Payload")
        self.fake.add_variable("power", 4, "watt", None, second)
        dalus = self.dalus()
        with self.assertRaises(dalus_live.AmbiguousName) as caught:
            dalus.parameter("power", part="Payload")
        self.assertIn(second, str(caught.exception))
        self.assertEqual(dalus.parameter("power", part=second).value, 4)

    def test_an_unknown_name_suggests_close_ones(self):
        with self.assertRaises(dalus_live.NotFound) as caught:
            self.dalus().parameter("battery_capacty")
        self.assertIn("battery_capacity", str(caught.exception))

    def test_a_name_in_another_part_is_not_found_in_this_one(self):
        with self.assertRaises(dalus_live.NotFound) as caught:
            self.dalus().parameter("battery_capacity", part="Payload")
        self.assertIn("Power subsystem", str(caught.exception))

    def test_an_unknown_part_lists_the_parts(self):
        with self.assertRaises(dalus_live.NotFound) as caught:
            self.dalus().parameter("power", part="Thermal")
        self.assertIn("Avionics", str(caught.exception))

    def test_by_id(self):
        p = self.dalus().parameter(id=self.avionics_power)
        self.assertEqual((p.value, p.part), (9, "Avionics"))
        with self.assertRaises(dalus_live.NotFound):
            self.dalus().parameter(id="no-such-id")

    def test_an_id_with_a_part_that_does_not_own_it_is_refused(self):
        with self.assertRaises(dalus_live.NotFound) as caught:
            self.dalus().parameter(id=self.payload_power, part="Avionics")
        self.assertIn("Payload", str(caught.exception))
        p = self.dalus().parameter(id=self.payload_power, part="Payload")
        self.assertEqual((p.value, p.part), (18, "Payload"))

    def test_attribute_ids_that_are_not_ids_are_an_error(self):
        self.fake.parts[1]["attributeIds"] = [self.payload_power, {"id": "bad"}]
        with self.assertRaisesRegex(dalus_live.DalusError, "attributeIds"):
            self.dalus().parameter("power", part="Payload")

    def test_a_part_is_found_by_its_label_only_not_by_another_field(self):
        self.fake.parts[1]["label"] = "Camera"  # Payload renamed
        self.fake.parts[2].update(label="", name="Payload")  # Avionics with no label but a name
        with self.assertRaises(dalus_live.NotFound):
            self.dalus().parameter("power", part="Payload")

    def test_a_malformed_origin_is_a_config_error(self):
        for url in ("https://[::1", "https://", "https://:443", "https://eu.app.dalus.io\u200b", "https://模型.example",
                    "https://eu.app.dalus.io%E2%80%8B", "https://app..dalus.io", "https://-x.dalus.io", "https://x.io:0",
                    "https://x.io:99999", "https://x.io/api", "https://[zz::1]", "https://user@x.io", "https://x.io?a"):
            with self.subTest(url=url), self.assertRaises(dalus_live.ConfigError):
                Dalus(url, API_KEY, model="m")

    def test_an_edit_before_the_variables_restarts_after_one_variables_page(self):
        self.fake.max_page_size = 2
        reads = []
        original = dalus_live.Dalus._collection

        def edit_after_parts(dalus, branch_id, name, revision=None):
            result = original(dalus, branch_id, name, revision)
            reads.append(name)
            if name == "parts" and len(reads) == 1:
                self.fake.set_value(self.payload_power, 60)
            return result

        dalus_live.Dalus._collection = edit_after_parts
        self.addCleanup(setattr, dalus_live.Dalus, "_collection", original)
        self.assertEqual(self.dalus().parameter("power", part="Payload").value, 60)
        self.assertEqual(len(self.fake.model_reads()), 2 + 1 + 2 + 3)  # parts, 1 variables page, then a full read

    def test_a_uuid_names_a_part_by_id_only(self):
        gone = "22222222-2222-4222-8222-222222222222"
        self.fake.parts[2]["label"] = gone  # Avionics relabelled with a deleted part's id
        with self.assertRaises(dalus_live.NotFound):
            self.dalus().parameter("power", part=gone)

    def test_a_uuid_is_the_part_with_that_id_even_when_another_part_is_labelled_with_it(self):
        impostor = self.fake.add_part(self.payload)  # labelled with the Payload part's id
        self.fake.add_variable("power", 1, "watt", None, impostor)
        self.assertEqual(self.dalus().parameter("power", part=self.payload).value, 18)

    def test_a_non_uuid_id_that_is_another_parts_label_is_ambiguous(self):
        self.fake.add_part("Payload", part_id="Avionics")
        with self.assertRaises(dalus_live.AmbiguousName):
            self.dalus().parameter("power", part="Avionics")

    def test_name_and_id_together_are_refused(self):
        with self.assertRaises(ValueError):
            self.dalus().parameter("power", id=self.avionics_power)
        with self.assertRaises(ValueError):
            self.dalus().parameter()

    def test_a_variable_outside_any_part_is_found_by_name(self):
        self.fake.add_variable("mission_lifetime", 3, "year")
        p = self.dalus().parameter("mission_lifetime")
        self.assertEqual((p.value, p.part), (3, None))

    def test_a_variable_owned_by_two_parts_is_one_parameter(self):
        self.fake.parts[0]["attributeIds"].append(self.eclipse)  # also listed under Power subsystem
        self.assertEqual(self.dalus().parameter("eclipse_duration").value, 2100)
        shared = [p for p in self.dalus().parameters() if p.id == self.eclipse]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0].parts, ("Power subsystem", "Orbit"))
        p = self.dalus().parameter("eclipse_duration", part="Power subsystem")
        self.assertEqual((p.value, p.part), (2100, "Power subsystem"))
        self.assertEqual(self.dalus().parameter("eclipse_duration", part="Orbit").part, "Orbit")

    def test_a_variable_without_a_value_reads_as_none(self):
        self.fake.add_variable("tbd", None, None, None, self.power)
        self.assertIsNone(self.dalus().parameter("tbd").value)

    def test_a_caller_changing_an_array_value_does_not_change_the_next_lookup(self):
        self.fake.add_variable("limits", [3, 1, 2], None, None, self.power)
        dalus = self.dalus()
        dalus.parameter("limits").value.sort()
        self.assertEqual(dalus.parameter("limits").value, [3, 1, 2])

    def test_each_parameter_carries_the_revision_it_was_read_at(self):
        self.assertEqual(self.dalus().parameter("eclipse_duration").revision, self.fake.revision())

    def test_lists_every_parameter(self):
        names = sorted((p.part, p.name) for p in self.dalus().parameters())
        self.assertIn(("Avionics", "power"), names)
        self.assertEqual(len(names), 5)


class UnitTests(FakeTestCase):
    def test_a_matching_unit_passes(self):
        self.assertEqual(self.dalus().parameter("battery_capacity", unit="watt hour").value, 120)

    def test_a_different_unit_is_refused(self):
        with self.assertRaises(dalus_live.UnitMismatch) as caught:
            self.dalus().parameter("battery_capacity", unit="ampere hour")
        self.assertIn("watt hour", str(caught.exception))

    def test_a_prefix_change_is_refused_even_with_the_same_unit(self):
        self.fake.variables[self.capacity].update(value=0.12, prefix="kilo")
        with self.assertRaises(dalus_live.UnitMismatch) as caught:
            self.dalus().parameter("battery_capacity", unit="watt hour")
        self.assertIn("0.12 kilo watt hour", str(caught.exception))
        self.assertEqual(self.dalus().parameter("battery_capacity", unit="watt hour", prefix="kilo").value, 0.12)

    def test_no_unit_given_means_no_check(self):
        self.assertEqual(self.dalus().parameter("battery_capacity").unit, "watt hour")

    def test_unit_none_means_no_unit(self):
        self.fake.add_variable("count", 4, None, None, self.power)
        self.assertEqual(self.dalus().parameter("count", unit=None).value, 4)
        with self.assertRaises(dalus_live.UnitMismatch):
            self.dalus().parameter("battery_capacity", unit=None)


class ValueStatusTests(FakeTestCase):
    def test_a_stale_value_is_refused_unless_allowed(self):
        self.fake.variables[self.capacity]["valueStatus"] = "stale"
        with self.assertRaises(dalus_live.StaleValue):
            self.dalus().parameter("battery_capacity")
        p = self.dalus().parameter("battery_capacity", allow_stale=True)
        self.assertEqual((p.value, p.status), (120, "stale"))

    def test_non_finite_values_arrive_as_floats(self):
        self.fake.variables[self.capacity].update(value="Infinity", valueStatus="nonFinite")
        self.fake.add_variable("limits", ["-Infinity", 3, "NaN"], None, None, self.power, valueStatus="nonFinite")
        dalus = self.dalus()
        self.assertEqual(dalus.parameter("battery_capacity").value, math.inf)
        low, three, nan = dalus.parameter("limits").value
        self.assertEqual((low, three), (-math.inf, 3))
        self.assertTrue(math.isnan(nan))

    def test_a_stale_non_finite_value_arrives_as_a_float(self):
        self.fake.variables[self.capacity].update(value="Infinity", valueStatus="stale")
        self.assertEqual(self.dalus().parameter("battery_capacity", allow_stale=True).value, math.inf)

    def test_an_integer_beyond_2_53_is_the_double_dalus_holds(self):
        self.fake.variables[self.capacity]["value"] = 1152921504606847000  # how JavaScript writes 2**60
        value = self.dalus().parameter("battery_capacity").value
        self.assertEqual(value, float(2 ** 60))
        self.assertIsInstance(value, float)

    def test_a_status_that_is_not_text_is_an_error(self):
        self.fake.variables[self.capacity]["valueStatus"] = ["stale"]
        code_out = io.StringIO()
        self.assertEqual(dalus_live.main(["list"], environ=self.environ(), out=code_out), 2)

    def test_a_variable_sent_twice_is_an_error(self):
        self.fake.duplicate_variable = self.payload_power
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("more than once", str(caught.exception))

    def test_nested_values_are_copies_with_non_finite_converted_at_every_depth(self):
        self.fake.add_variable("table", [[1, "NaN"], ["Infinity", 2]], None, None, self.power, valueStatus="nonFinite")
        dalus = self.dalus()
        table = dalus.parameter("table").value
        self.assertTrue(math.isnan(table[0][1]))
        self.assertEqual(table[1][0], math.inf)
        table[1].append(99)
        self.assertEqual(len(dalus.parameter("table").value[1]), 2)

    def test_a_value_nested_too_deep_is_refused_and_the_rest_stays_readable(self):
        empty = []
        for _ in range(32):
            empty = [empty]  # 33 lists, the innermost empty
        self.fake.add_variable("empty33", empty, None, None, self.power)
        with self.assertRaisesRegex(dalus_live.DalusError, "value nested deeper than 32"):
            self.dalus().parameter("empty33")
        for levels in (33, 61, 600):
            with self.subTest(levels=levels):
                deep = 1
                for _ in range(levels):
                    deep = [deep]
                self.fake.add_variable("deep%d" % levels, deep, None, None, self.power)
                dalus = self.dalus()
                with self.assertRaisesRegex(dalus_live.DalusError, "value nested deeper than 32"):
                    dalus.parameter("deep%d" % levels)
                self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
                listed = {p.name: p for p in dalus.parameters()}
                self.assertEqual((listed["deep%d" % levels].value, listed["deep%d" % levels].status), (None, "tooDeep"))
                for search in ([], ["--search", "power"]):
                    code, out = self.run_cli("list", *search)
                    self.assertEqual(code, 0, out)
                    self.assertIn("Payload / power = 18 watt", out)
                self.assertIn("deep%d = (no value)  (value nested too deep to read)" % levels, self.run_cli("list")[1])

    def test_an_unknown_status_is_refused(self):
        self.fake.variables[self.capacity]["valueStatus"] = "somethingNew"
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("battery_capacity")
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("battery_capacity", allow_stale=True)
        listed = {p.name: p.status for p in self.dalus().parameters()}
        self.assertEqual(listed["battery_capacity"], "somethingNew")

    def test_a_listing_shows_stale_values_with_their_status(self):
        self.fake.variables[self.capacity]["valueStatus"] = "stale"
        code_out = io.StringIO()
        self.assertEqual(dalus_live.main(["list"], environ=self.environ(), out=code_out), 0)
        self.assertIn("120 watt hour  (stale)", code_out.getvalue())

    def test_a_unit_mismatch_outside_any_part_names_the_model(self):
        self.fake.add_variable("mission_lifetime", 3, "year")
        with self.assertRaises(dalus_live.UnitMismatch) as caught:
            self.dalus().parameter("mission_lifetime", unit="month")
        self.assertIn("in the model is 3 year", str(caught.exception))


class SnapshotTests(FakeTestCase):
    def test_reads_once_then_answers_from_memory(self):
        dalus = self.dalus()
        dalus.parameter("battery_capacity")
        before = len(self.fake.requests)
        dalus.parameter("power", part="Payload")
        dalus.parameters()
        self.assertEqual(len(self.fake.requests), before)

    def test_refresh_reads_the_current_values(self):
        dalus = self.dalus()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
        self.fake.set_value(self.payload_power, 60)
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
        dalus.refresh()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 60)
        self.assertEqual(dalus.revision, self.fake.revision())

    def test_max_age_reloads_an_old_snapshot(self):
        now = [1000.0]
        dalus = self.dalus(max_age=60, clock=lambda: now[0])
        dalus.parameter("power", part="Payload")
        self.fake.set_value(self.payload_power, 60)
        now[0] += 59
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
        now[0] += 2
        self.assertEqual(dalus.parameter("power", part="Payload").value, 60)

    def test_max_age_counts_from_when_the_read_began(self):
        now = [1000.0]
        dalus = self.dalus(max_age=60, clock=lambda: now[0])
        read = dalus._read

        def slow_read(branch_id):  # the read itself takes 45 s
            now[0] += 45
            return read(branch_id)

        dalus._read = slow_read
        dalus.parameter("power", part="Payload")  # began at 1000, loaded at 1045
        self.fake.set_value(self.payload_power, 60)
        now[0] += 20  # 1065: 65 s after the read began, 20 s after it finished
        self.assertEqual(dalus.parameter("power", part="Payload").value, 60)

    def test_a_parameter_keeps_the_owners_of_its_own_revision(self):
        dalus = self.dalus()
        value = dalus.parameter("power", part="Payload")
        payload, avionics = self.fake.parts[1], self.fake.parts[2]
        payload["attributeIds"], avionics["attributeIds"] = avionics["attributeIds"], payload["attributeIds"]
        dalus.refresh()
        self.assertEqual(value.parts, ("Payload",))

    def test_reading_the_revision_never_reloads(self):
        now = [1000.0]
        dalus = self.dalus(max_age=60, clock=lambda: now[0])
        value = dalus.parameter("power", part="Payload")
        self.fake.set_value(self.payload_power, 60)
        now[0] += 120
        self.assertEqual(dalus.revision, value.revision)

    def test_an_edit_between_the_parts_and_the_variables_restarts_the_read(self):
        reads = []
        original = dalus_live.Dalus._collection

        def swap_owners_after_parts(dalus, branch_id, name, revision=None):
            result = original(dalus, branch_id, name, revision)
            reads.append(name)
            if name == "parts" and reads.count("parts") == 1:
                # Someone moves the two `power` variables between Payload and Avionics.
                payload, avionics = self.fake.parts[1], self.fake.parts[2]
                payload["attributeIds"], avionics["attributeIds"] = avionics["attributeIds"], payload["attributeIds"]
            return result

        dalus_live.Dalus._collection = swap_owners_after_parts
        self.addCleanup(setattr, dalus_live.Dalus, "_collection", original)
        dalus = self.dalus()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 9)  # old parts + new variables would say 18
        self.assertEqual(reads.count("parts"), 2)
        self.assertEqual(dalus.revision, self.fake.revision())

    def test_three_inconsistent_reads_then_a_good_one(self):
        self.fake.max_page_size = 2
        self.fake.edit_after_requests = (1, 5)  # attempts 1-3 each see an edit between pages
        self.assertEqual(self.dalus().parameter("power", part="Payload").value, 18)
        # 3 failed attempts of 2 parts pages, then 2 parts pages and 3 variables pages
        self.assertEqual(len(self.fake.model_reads()), 3 * 2 + 2 + 3)

    def test_an_edit_between_variables_pages_restarts_the_read(self):
        self.fake.max_page_size = 2
        # Parts take 2 pages; variables page 2 (read 4) carries Payload's 18 W; the edit to 60 W lands after it.
        self.fake.edit_after_requests = (4, 1)
        self.fake.edit_action = lambda: self.fake.variables[self.payload_power].update(value=60)
        dalus = self.dalus()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 60)
        self.assertEqual(dalus.revision, self.fake.revision())
        self.assertEqual(len(self.fake.model_reads()), (2 + 3) * 2)

    def test_a_next_offset_that_skips_elements_is_an_error(self):
        self.fake.max_page_size = 1
        self.fake.skip_on_next_offset = 1
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("stopping instead of looping", str(caught.exception))

    def test_an_empty_last_page_is_an_error_not_the_end(self):
        self.fake.max_page_size = 2
        self.fake.empty_last_page = True
        with self.assertRaisesRegex(dalus_live.DalusError, "empty page"):
            self.dalus().parameter("power", part="Payload")

    def test_a_response_nested_too_deep_is_a_dalus_error(self):
        self.fake.max_page_size = 2
        self.fake.deep_next_offset = True
        with self.assertRaisesRegex(dalus_live.DalusError, "nested deeper"):
            self.dalus().parameter("power", part="Payload")

    def test_an_error_whose_fields_are_not_text_is_still_an_api_error(self):
        # A 503 whose code is a number and whose message is nested too deep to print.
        self.fake.error_body = b'{"code": 5, "message": ' + b"[" * 100000 + b"]" * 100000 + b"}"
        self.fake.unavailable = 10
        with self.assertRaises(dalus_live.ApiError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertEqual(caught.exception.code, "http_503")

    def test_an_empty_page_with_a_next_offset_is_an_error_not_a_loop(self):
        self.fake.empty_page_with_next = True
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("stopping instead of looping", str(caught.exception))
        self.assertEqual(len(self.fake.model_reads()), 1)

    def test_a_model_read_without_the_collection_is_an_error(self):
        self.fake.drop_collection_key = True
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("no list of objects", str(caught.exception))

    def test_a_variable_without_unit_name_or_prefix_is_an_error(self):
        del self.fake.variables[self.capacity]["prefix"]
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("battery_capacity", unit="watt hour")

    def test_pages_are_followed(self):
        self.fake.max_page_size = 2
        for i in range(7):
            self.fake.add_variable("extra_%d" % i, i, None, None, self.power)
        self.assertEqual(self.dalus().parameter("extra_6").value, 6)
        self.assertEqual(len(self.dalus().parameters()), 12)

    def test_reads_with_the_largest_page_size(self):
        self.dalus().parameter("power", part="Payload")
        reads = self.fake.model_reads()
        self.assertTrue(reads)
        self.assertTrue(all("limit=500" in path for path in reads))

    def test_an_edit_between_pages_restarts_the_read(self):
        self.fake.max_page_size = 2
        self.fake.edit_after_requests = (1, 1)  # one edit lands after the first page
        dalus = self.dalus()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
        self.assertEqual(dalus.revision, self.fake.revision())
        self.assertGreater(len(self.fake.model_reads()), 5)  # 2 + 3 pages, then read again after the edit

    def test_a_model_that_never_holds_still_is_an_error(self):
        self.fake.max_page_size = 2
        self.fake.edit_after_requests = (1, 100)
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("kept changing", str(caught.exception))
        self.assertEqual(len(self.fake.model_reads()), 4 * 2)  # 4 attempts, each stopped on its second parts page

    def test_a_server_repeating_next_offset_is_an_error_not_a_loop(self):
        self.fake.max_page_size = 2
        self.fake.stuck_next_offset = True
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("stopping instead of looping", str(caught.exception))
        self.assertEqual(len(self.fake.model_reads()), 1)

    def test_a_model_read_without_a_revision_is_an_error(self):
        self.fake.omit_revision = True
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("power", part="Payload")

    def test_a_failed_refresh_keeps_nothing_half_read(self):
        dalus = self.dalus()
        dalus.parameter("power", part="Payload")
        revision = dalus.revision
        # New parts (owners swapped) read fine; the variables then fail validation.
        payload, avionics = self.fake.parts[1], self.fake.parts[2]
        payload["attributeIds"], avionics["attributeIds"] = avionics["attributeIds"], payload["attributeIds"]
        self.fake.duplicate_variable = self.eclipse
        with self.assertRaises(dalus_live.DalusError):
            dalus.refresh()
        self.assertEqual(dalus.revision, revision)
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)
        self.fake.duplicate_variable = None
        dalus.refresh()
        self.assertEqual(dalus.parameter("power", part="Payload").value, 9)


class BranchAndTransportTests(FakeTestCase):
    def test_branch_by_slug_and_by_id(self):
        release = self.fake.branches[1]["branchId"]
        self.assertEqual(self.dalus(branch="release-1").branch_id, release)
        self.assertEqual(self.dalus(branch=release.upper()).branch_id, release)

    def test_reads_the_named_branch(self):
        release = self.fake.branches[1]["branchId"]
        self.fake.branch_values[release] = {self.payload_power: 12}
        self.assertEqual(self.dalus(branch="release-1").parameter("power", part="Payload").value, 12)
        self.assertEqual(self.dalus().parameter("power", part="Payload").value, 18)

    def test_reads_the_named_branchs_parts(self):
        release = self.fake.branches[1]["branchId"]
        renamed = [dict(p, label="Camera") if p["id"] == self.payload else p for p in self.fake.parts]
        self.fake.branch_parts[release] = renamed
        self.assertEqual(self.dalus(branch="release-1").parameter("power", part="Camera").value, 18)
        with self.assertRaises(dalus_live.NotFound):
            self.dalus().parameter("power", part="Camera")

    def test_a_503_with_deeply_nested_json_is_retried_then_a_dalus_error(self):
        self.fake.error_body = b"[" * 100000 + b"]" * 100000
        self.fake.unavailable = 10
        with self.assertRaises(dalus_live.ApiError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(self.slept, [0] * dalus_live.MAX_TRANSIENT_RETRIES)

    def test_a_branch_id_that_is_not_valid_text_is_a_dalus_error(self):
        self.fake.branches[0]["branchId"] = "bad\ud800"
        self.fake.branches[0]["slug"] = "main"
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("power", part="Payload")

    def test_an_unknown_id_is_not_matched_to_a_slug_that_spells_it(self):
        spelled = "00000000-0000-4000-8000-000000000000"
        self.fake.branches[1]["slug"] = spelled
        with self.assertRaises(dalus_live.NotFound):
            self.dalus(branch=spelled).parameter("power", part="Payload")

    def test_a_503_with_a_cut_off_body_is_retried_then_a_dalus_error(self):
        self.fake.truncated_errors = 1
        self.assertEqual(self.dalus().parameter("power", part="Payload").value, 18)
        self.fake.truncated_errors = 10
        with self.assertRaises(dalus_live.ApiError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertEqual(caught.exception.status, 503)

    def test_an_unknown_branch_lists_the_branches(self):
        with self.assertRaises(dalus_live.NotFound) as caught:
            self.dalus(branch="nope").parameter("power", part="Payload")
        self.assertIn("release-1", str(caught.exception))

    def test_an_unknown_branch_id_never_falls_back_to_a_slug(self):
        with self.assertRaises(dalus_live.NotFound):
            self.dalus(branch="00000000-0000-4000-8000-000000000000").parameter("power", part="Payload")

    def test_429_is_retried(self):
        self.fake.rate_limits = 2
        self.assertEqual(self.dalus().parameter("power", part="Payload").value, 18)
        self.assertEqual(self.slept, [0, 0])

    def test_a_wrong_key_is_an_api_error(self):
        with self.assertRaises(dalus_live.ApiError) as caught:
            Dalus(self.fake.url, "dal_wrong", model=self.fake.model_id).parameter("power", part="Payload")
        self.assertEqual(caught.exception.status, 401)

    def test_valid_origins_are_accepted(self):
        for url in ("https://eu.app.dalus.io", "https://eu.app.dalus.io/", "https://xn--fsqu00a.example:8443",
                    "https://10.0.0.5", "https://[2001:db8::1]:443", "http://127.0.0.1:3011", "http://[::1]"):
            with self.subTest(url=url):
                Dalus(url, API_KEY, model="m")

    def test_a_model_id_that_is_not_an_id_is_a_config_error(self):
        for model in ("model\udcff", "two words", "x\n"):
            with self.subTest(model=model), self.assertRaises(dalus_live.ConfigError):
                Dalus(self.fake.url, API_KEY, model=model)

    def test_plain_http_is_refused_except_for_loopback(self):
        with self.assertRaises(dalus_live.ConfigError):
            Dalus("http://dalus.example.com", API_KEY, model="m")
        with self.assertRaises(dalus_live.ConfigError):
            Dalus("http://localhost.example.com", API_KEY, model="m")
        Dalus("http://localhost:3000", API_KEY, model="m")
        Dalus("https://eu.app.dalus.io", API_KEY, model="m")

    def test_a_redirect_to_a_malformed_location_is_refused(self):
        self.fake.redirect_to = "http://[::1"
        with self.assertRaises(dalus_live.ConfigError):
            self.dalus().parameter("power", part="Payload")

    def test_a_response_that_never_ends_hits_the_deadline(self):
        self.fake.drip_seconds = 0.05
        original = dalus_live.RESPONSE_DEADLINE_SECONDS
        dalus_live.RESPONSE_DEADLINE_SECONDS = 0.3
        self.addCleanup(setattr, dalus_live, "RESPONSE_DEADLINE_SECONDS", original)
        started = time.monotonic()
        with self.assertRaises(dalus_live.DalusError) as caught:
            self.dalus().parameter("power", part="Payload")
        self.assertIn("seconds", str(caught.exception))
        self.assertLess(time.monotonic() - started, 2)  # the whole drip takes far longer

    def test_a_trickling_error_body_hits_the_deadline(self):
        self.fake.drip_seconds, self.fake.drip_errors = 0.05, True
        original = dalus_live.RESPONSE_DEADLINE_SECONDS
        dalus_live.RESPONSE_DEADLINE_SECONDS = 0.3
        self.addCleanup(setattr, dalus_live, "RESPONSE_DEADLINE_SECONDS", original)
        started = time.monotonic()
        with self.assertRaises(dalus_live.DalusError) as caught:
            Dalus(self.fake.url, "dal_wrong", model=self.fake.model_id).parameter("power", part="Payload")
        self.assertIn("seconds", str(caught.exception))
        self.assertLess(time.monotonic() - started, 2)

    def test_refresh_finds_the_branch_again(self):
        dalus = self.dalus(branch="release-1")
        dalus.parameter("power", part="Payload")
        old = self.fake.branches[1]["branchId"]
        self.fake.branches[1]["branchId"] = new = "11111111-1111-4111-8111-111111111111"
        self.fake.branch_values[new] = {self.payload_power: 33}
        dalus.refresh()
        self.assertEqual(dalus.branch_id, new)
        self.assertEqual(dalus.parameter("power", part="Payload").value, 33)
        self.assertNotEqual(old, new)

    def test_a_redirect_is_refused(self):
        self.fake.redirect_to = "http://127.0.0.1:9"
        with self.assertRaises(dalus_live.ConfigError):
            self.dalus().parameter("power", part="Payload")

    def test_missing_settings_are_a_config_error(self):
        with self.assertRaises(dalus_live.ConfigError):
            Dalus(None, API_KEY, model="m")
        with self.assertRaises(dalus_live.ConfigError):
            Dalus(self.fake.url, API_KEY, model=None)
        with self.assertRaises(dalus_live.ConfigError):
            Dalus(self.fake.url, "a key\n", model="m")

    def test_from_env(self):
        dalus = Dalus.from_env(environ=self.environ(DALUS_BRANCH="release-1"))
        self.assertEqual(dalus.branch_id, self.fake.branches[1]["branchId"])
        self.assertEqual(Dalus.from_env(model=self.fake.model_id, environ=self.environ(DALUS_MODEL="")).parameter("eclipse_duration").value, 2100)


class CliTests(FakeTestCase):
    def test_models(self):
        code, out = self.run_cli("models")
        self.assertEqual(code, 0)
        self.assertIn(self.fake.model_id, out)
        self.assertIn("Cubesat bus", out)

    def test_branches(self):
        code, out = self.run_cli("branches")
        self.assertEqual(code, 0)
        self.assertIn("release-1", out)

    def test_list_shows_part_name_value_and_unit(self):
        code, out = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("Payload", out)
        self.assertIn("battery_capacity", out)
        self.assertIn("120 watt hour", out)
        self.assertIn(self.fake.revision(), out)

    def test_list_search(self):
        code, out = self.run_cli("list", "--search", "POWER")
        self.assertEqual(code, 0)
        self.assertIn("Avionics", out)
        self.assertNotIn("eclipse_duration", out)

    def test_list_escapes_control_characters_in_names(self):
        self.fake.add_part("Evil\x1b[2Jpart")
        self.fake.add_variable("x\nfake line", 1, None, None, self.fake.parts[-1]["id"])
        code, out = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("x\nfake", out)
        self.assertIn("Evil\\u001b[2Jpart / x\\u000afake line = 1", out)

    def test_list_escapes_lone_surrogates(self):
        self.fake.add_variable("bad\ud800name", 1, None, None, self.power)
        code, out = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("bad\\ud800name", out)
        out.encode("utf-8")

    def test_a_console_that_cannot_show_a_character_gets_an_escape(self):
        self.fake.add_variable("\u0394T", 5, "kelvin", None, self.power)
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252")
        code = dalus_live.main(["list"], environ=self.environ(), out=stream)
        stream.flush()
        self.assertEqual(code, 0)
        self.assertIn(b"\\u0394T = 5 kelvin", raw.getvalue())

    def test_list_keeps_spaces_so_labels_stay_distinct(self):
        twin = self.fake.add_part("Power  subsystem")
        self.fake.add_variable("battery_capacity", 80, "watt hour", None, twin)
        code, out = self.run_cli("list")
        self.assertIn("Power  subsystem / battery_capacity = 80 watt hour", out)
        self.assertIn("Power subsystem / battery_capacity = 120 watt hour", out)

    def test_list_shows_a_shared_variable_under_each_owner(self):
        self.fake.parts[0]["attributeIds"].append(self.eclipse)
        code, out = self.run_cli("list", "--search", "orbit")
        self.assertIn("Orbit / eclipse_duration = 2100 second", out)
        code, out = self.run_cli("list", "--search", "eclipse")
        self.assertIn("Power subsystem / eclipse_duration", out)

    def test_error_messages_are_escaped_too(self):
        self.fake.add_part("Evil\x1b[2Jpart")
        code, out = self.run_cli("get", "power", "--part", "Nope")
        self.assertEqual(code, 2)
        self.assertNotIn("\x1b", out)
        self.assertEqual(out.count("\n"), 1)

    def test_list_with_two_rows_of_the_same_part_and_name(self):
        twin = self.fake.add_part("Payload")
        self.fake.add_variable("power", 4, "watt", None, twin)
        self.fake.add_variable("free", 1)
        self.fake.add_variable("free", 2)
        code, out = self.run_cli("list")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("Payload / power"), 2)

    def test_list_marks_any_value_status(self):
        self.fake.variables[self.capacity]["valueStatus"] = "somethingNew"
        code, out = self.run_cli("list")
        self.assertIn("120 watt hour  (valueStatus somethingNew)", out)

    def test_get(self):
        code, out = self.run_cli("get", "power", "--part", "Avionics")
        self.assertEqual(code, 0)
        self.assertIn("9 watt", out)

    def test_errors_exit_2_and_never_print_the_key(self):
        original = dalus_live.Dalus.parameters
        dalus_live.Dalus.parameters = lambda self: (_ for _ in ()).throw(dalus_live.DalusError("bad " + API_KEY))
        self.addCleanup(setattr, dalus_live.Dalus, "parameters", original)
        code, out = self.run_cli("list")
        self.assertEqual(code, 2)
        self.assertNotIn(API_KEY, out)
        self.assertIn("***", out)


class PowerBudgetTests(FakeTestCase):
    def test_never_prints_the_key(self):
        # An error whose text carries the key reaches only the redacting writer.
        original = power_budget.Dalus.from_env
        power_budget.Dalus.from_env = classmethod(lambda cls, **kw: (_ for _ in ()).throw(dalus_live.DalusError("bad " + API_KEY)))
        self.addCleanup(setattr, power_budget.Dalus, "from_env", original)
        code, out = self.run_budget()
        self.assertEqual(code, 2)
        self.assertNotIn(API_KEY, out)
        self.assertIn("bad ***", out)

    def run_budget(self, **env):
        out = io.StringIO()
        code = power_budget.main(environ=self.environ(**env), out=out)
        return code, out.getvalue()

    def test_passes_with_the_model_values(self):
        code, out = self.run_budget()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS", out)
        self.assertIn("13.1%", out)  # 27 W for 35 min = 15.75 Wh of 120 Wh
        self.assertIn(self.fake.revision(), out)

    def test_fails_when_someone_raises_the_payload_power_in_dalus(self):
        self.fake.set_value(self.payload_power, 60)
        code, out = self.run_budget()
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL", out)
        self.assertIn("33.5%", out)

    def test_impossible_inputs_stop_the_run(self):
        for var_id, value in ((self.eclipse, -2100), (self.payload_power, -50), (self.max_dod, 150), (self.max_dod, 0)):
            with self.subTest(value=value):
                original = self.fake.variables[var_id]["value"]
                self.fake.set_value(var_id, value)
                code, out = self.run_budget()
                self.fake.set_value(var_id, original)
                self.assertEqual(code, 2, out)

    def test_a_small_miss_shows_its_size(self):
        self.fake.set_value(self.payload_power, 52.75)  # 30.017% of a 30% limit
        code, out = self.run_budget()
        self.assertEqual(code, 1)
        self.assertIn("FAIL  0.017 points over the limit", out)

    def test_the_verdict_and_the_margin_agree_at_the_tolerance_edge(self):
        # 30.000000001% of a 30% limit is over by 1e-9 points, just past the float tolerance.
        self.fake.set_value(self.capacity, 100)
        self.fake.set_value(self.payload_power, 21.000000001)
        self.fake.set_value(self.eclipse, 3600)
        code, out = self.run_budget()
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL  1e-09 points over the limit", out)
        self.assertNotIn("PASS", out)

    def test_the_printed_depth_of_discharge_never_contradicts_the_verdict(self):
        self.fake.set_value(self.capacity, 100)
        self.fake.set_value(self.eclipse, 3600)
        cases = (
            (21.06, 30.08, "PASS", "30.06% of 100 Wh (limit 30.08%)"),
            (21.04, 30.02, "FAIL", "30.04% of 100 Wh (limit 30.02%)"),
            (21.06, 30.06, "PASS", "30.06% of 100 Wh (limit 30.06%)"),  # exactly at the limit: shown equal
            (21.00007, 30.00006, "FAIL", "30.00007% of 100 Wh (limit 30.00006%)"),
        )
        for payload, limit, verdict, shown in cases:
            with self.subTest(payload=payload, limit=limit):
                self.fake.set_value(self.payload_power, payload)
                self.fake.set_value(self.max_dod, limit)
                code, out = self.run_budget()
                self.assertIn(verdict, out)
                self.assertIn("Depth of discharge: %s" % shown, out)
        # A tiny limit at zero margin, and a limit with more than 6 significant digits.
        self.assertEqual(power_budget._side_by_side(0.0001234569, 0.000123456, 0.0), ["0.000123456", "0.000123456"])
        self.assertEqual(power_budget._side_by_side(30.00004999, 30.00005, 1e-08), ["30.00004999", "30.00005000"])
        # The printed limit reads back as the limit itself.
        tiny = 2.0 ** -24
        for shown in (power_budget._side_by_side(tiny, tiny, 0.0), power_budget._side_by_side(tiny / 2, tiny, 1e-9)):
            self.assertEqual(float(shown[1]), tiny, shown)
        # Every exact-limit case from 30.00% to 30.99% shows the two numbers equal.
        for hundredths in range(100):
            limit = 30 + hundredths / 100
            shown = power_budget._side_by_side(limit + 4e-15, limit, 0.0)
            self.assertEqual(shown[0], shown[1], limit)

    def test_a_tiny_limit_overrun_ten_times_over_fails(self):
        self.fake.set_value(self.capacity, 100)
        self.fake.set_value(self.max_dod, 1e-10)
        self.fake.set_value(self.payload_power, 1e-9)
        self.fake.set_value(self.avionics_power, 0)
        self.fake.set_value(self.eclipse, 3600)
        code, out = self.run_budget()
        self.assertEqual(code, 1, out)

    def test_a_non_finite_result_is_an_error(self):
        self.fake.set_value(self.payload_power, 1e308)
        self.fake.set_value(self.avionics_power, 1e308)
        code, out = self.run_budget()
        self.assertEqual(code, 2, out)

    def test_exactly_at_the_limit_passes(self):
        # 0.42 W for 30 min on 0.7 Wh is 30% exactly, but 30.000000000000004 in floats.
        self.fake.set_value(self.capacity, 0.7)
        self.fake.set_value(self.payload_power, 0.42)
        self.fake.set_value(self.avionics_power, 0)
        self.fake.set_value(self.eclipse, 1800)
        code, out = self.run_budget()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS  margin 0.0 points", out)

    def test_a_unit_change_in_dalus_stops_the_run(self):
        self.fake.variables[self.eclipse].update(value=35, unitName="minute")
        code, out = self.run_budget()
        self.assertEqual(code, 2, out)
        self.assertIn("eclipse_duration", out)
        self.assertIn("minute", out)


if __name__ == "__main__":
    unittest.main()
