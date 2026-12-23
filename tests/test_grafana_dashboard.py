import json
import unittest
from pathlib import Path


DASHBOARD = Path(__file__).resolve().parents[1] / "grafana/homey-household-insights.json"


class GrafanaDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))

    def test_postgresql_data_sources_use_import_input(self):
        inputs = self.dashboard["__inputs"]
        self.assertEqual(len(inputs), 1)
        datasource_input = inputs[0]
        self.assertEqual(datasource_input["type"], "datasource")
        self.assertEqual(datasource_input["pluginId"], "grafana-postgresql-datasource")
        expected_uid = "${" + datasource_input["name"] + "}"

        references = []

        def find_datasources(value):
            if isinstance(value, dict):
                if value.get("type") == "grafana-postgresql-datasource" and "uid" in value:
                    references.append(value["uid"])
                for child in value.values():
                    find_datasources(child)
            elif isinstance(value, list):
                for child in value:
                    find_datasources(child)

        find_datasources(self.dashboard)
        self.assertGreater(len(references), 1)
        self.assertTrue(all(uid == expected_uid for uid in references), references)

    def test_import_does_not_pin_a_homey_or_device(self):
        variables = {item["name"]: item for item in self.dashboard["templating"]["list"]}
        self.assertFalse(variables["homey"]["current"])
        self.assertEqual(variables["homey"]["options"], [])
        self.assertEqual(variables["device"]["current"]["value"], "$__all")
        self.assertEqual(variables["device"]["options"], [])

    def test_homey_label_preserves_id_and_disambiguates_multiple_homeys(self):
        variables = {item["name"]: item for item in self.dashboard["templating"]["list"]}
        query = variables["homey"]["query"]
        self.assertIn("AS __text", query)
        self.assertIn("homey_id AS __value", query)
        self.assertIn("count(*) OVER () = 1", query)
        self.assertIn("ELSE 'Homey · ' || homey_id", query)

    def test_timeline_uses_gap_markers_and_present_values(self):
        panel = next(p for p in self.dashboard["panels"] if p["type"] == "state-timeline")
        sql = panel["targets"][0]["rawSql"]
        self.assertIn("public.homey_observer_gaps", sql)
        self.assertIn("NULL::integer", sql)
        self.assertIn("h.new_present", sql)
        self.assertIn("jsonb_typeof(h.new_value) = 'boolean'", sql)


if __name__ == "__main__":
    unittest.main()
