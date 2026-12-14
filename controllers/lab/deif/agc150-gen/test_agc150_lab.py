"""Regressão offline do perfil AGC150GEN. Executar com o Python do backend."""
from pathlib import Path
import sys
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "backend"))
from app import controller_library as library  # noqa: E402


class Agc150ReadOnly(unittest.TestCase):
    def setUp(self):
        self.pack = library.pack_for_model("AGC 150")
        self.assertIsNotNone(self.pack)

    def test_lab_only(self):
        pack = self.pack
        self.assertEqual(pack["packId"], "deif/agc150-gen")
        self.assertEqual(library.pack_for_model("AGC150GEN")["packId"], pack["packId"])
        self.assertTrue(library.pack_is_lab_onboarding_ready(pack))
        self.assertFalse(library.pack_is_production_ready(pack))
        self.assertFalse(library.catalog_for_model("AGC 150")["provisionable"])
        self.assertEqual(pack["validatedTelemetry"], [])
        self.assertEqual(pack["commands"], {})
        for key in library.COMMAND_CAPABILITIES:
            self.assertIs(pack["capabilities"][key], False)

    def test_commands_remain_blocked(self):
        for action in library.COMMAND_CAPABILITIES:
            with self.subTest(action=action):
                result = library.command_homologation_decision(self.pack, action, windows={})
                self.assertFalse(result["allowed"])

    def test_rapid_matches_gen_table(self):
        expected = {
            "voltage_l1_l2": (501, 1), "voltage_l2_l3": (502, 1),
            "voltage_l3_l1": (503, 1), "frequency": (507, 0.01),
            "current_l1": (513, 1), "current_l2": (514, 1), "current_l3": (515, 1),
            "power_kw": (519, 1), "battery_voltage": (567, 0.1), "rpm": (576, 1),
        }
        rapid = self.pack["rapid"]
        regs = self.pack["mapping"]["registers"]
        xml = ET.parse(ROOT / rapid["template"])
        self.assertEqual(xml.findtext("Options/ZeroAddr"), "true")
        self.assertEqual(len(xml.find("Cmds")), 0)
        self.assertFalse(xml.findall(".//Cmd"))
        groups = xml.findall("ElemGroups/ElemGroup")
        self.assertEqual(len(groups), len(expected))
        self.assertEqual(len(rapid["channels"]), len(expected))
        self.assertEqual(set(regs), set(expected))
        self.assertEqual({c["key"] for c in rapid["channels"]}, set(expected))
        for group, channel in zip(groups, rapid["channels"]):
            key = channel["key"]
            address, scale = expected[key]
            self.assertEqual(group.get("dataBlock"), "InputRegisters")
            self.assertEqual(group.get("active"), "true")
            self.assertEqual(int(group.get("address")), address)
            elem, = group.findall("Elem")
            self.assertEqual(elem.get("type"), "short")
            self.assertEqual(elem.get("readOnly"), "true")
            self.assertEqual(elem.get("tagCode"), key)
            self.assertEqual(channel["tagCode"], key)
            self.assertEqual(channel["scale"], scale)
            self.assertEqual((regs[key]["address"], regs[key]["scale"], regs[key]["fc"]),
                             (address, scale, 4))


if __name__ == "__main__":
    unittest.main()
