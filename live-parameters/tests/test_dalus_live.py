import io
import math
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import dalus_live  # noqa: E402
import power_budget  # noqa: E402
from dalus_live import Dalus  # noqa: E402
from fake_dalus import API_KEY, FakeDalus  # noqa: E402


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

    def test_a_variable_without_a_value_reads_as_none(self):
        self.fake.add_variable("tbd", None, None, None, self.power)
        self.assertIsNone(self.dalus().parameter("tbd").value)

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

    def test_pages_are_followed(self):
        self.fake.max_page_size = 2
        for i in range(7):
            self.fake.add_variable("extra_%d" % i, i, None, None, self.power)
        self.assertEqual(self.dalus().parameter("extra_6").value, 6)
        self.assertEqual(len(self.dalus().parameters()), 12)

    def test_reads_with_the_largest_page_size(self):
        self.dalus().parameter("power", part="Payload")
        self.assertTrue(all("limit=500" in path for path in self.fake.model_reads()))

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

    def test_a_server_repeating_next_offset_is_an_error_not_a_loop(self):
        self.fake.max_page_size = 2
        self.fake.stuck_next_offset = True
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("power", part="Payload")

    def test_a_model_read_without_a_revision_is_an_error(self):
        self.fake.omit_revision = True
        with self.assertRaises(dalus_live.DalusError):
            self.dalus().parameter("power", part="Payload")

    def test_a_failed_refresh_keeps_nothing_half_read(self):
        dalus = self.dalus()
        dalus.parameter("power", part="Payload")
        revision = dalus.revision
        self.fake.omit_revision = True
        with self.assertRaises(dalus_live.DalusError):
            dalus.refresh()
        self.assertEqual(dalus.revision, revision)
        self.assertEqual(dalus.parameter("power", part="Payload").value, 18)


class BranchAndTransportTests(FakeTestCase):
    def test_branch_by_slug_and_by_id(self):
        release = self.fake.branches[1]["branchId"]
        self.assertEqual(self.dalus(branch="release-1").branch_id, release)
        self.assertEqual(self.dalus(branch=release.upper()).branch_id, release)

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

    def test_plain_http_is_refused_except_for_loopback(self):
        with self.assertRaises(dalus_live.ConfigError):
            Dalus("http://dalus.example.com", API_KEY, model="m")
        with self.assertRaises(dalus_live.ConfigError):
            Dalus("http://localhost.example.com", API_KEY, model="m")
        Dalus("http://localhost:3000", API_KEY, model="m")
        Dalus("https://eu.app.dalus.io", API_KEY, model="m")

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
    def run_cli(self, *argv, **env):
        out = io.StringIO()
        code = dalus_live.main(list(argv), environ=self.environ(**env), out=out)
        return code, out.getvalue()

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
        self.assertNotIn("\x1b", out)
        self.assertNotIn("x\nfake", out)

    def test_get(self):
        code, out = self.run_cli("get", "power", "--part", "Avionics")
        self.assertEqual(code, 0)
        self.assertIn("9 watt", out)

    def test_errors_exit_2_and_never_print_the_key(self):
        self.fake.echo_key_in_errors = True
        code, out = self.run_cli("list", DALUS_MODEL="no-such-model")
        self.assertEqual(code, 2)
        self.assertNotIn(API_KEY, out)
        self.assertIn("***", out)


class PowerBudgetTests(FakeTestCase):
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

    def test_a_unit_change_in_dalus_stops_the_run(self):
        self.fake.variables[self.eclipse].update(value=35, unitName="minute")
        code, out = self.run_budget()
        self.assertEqual(code, 2, out)
        self.assertIn("eclipse_duration", out)
        self.assertIn("minute", out)


if __name__ == "__main__":
    unittest.main()
