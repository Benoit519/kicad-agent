from unittest import TestCase

from kicad_agent import Analysis, Finding, build_prompt, erc_violations, ungrounded_references

INVENTORY = {
    'components': [{'reference': 'R1', 'value': '10k', 'footprint': 'R_0603'}],
    'nets': [{'name': 'VCC', 'connections': [{'reference': 'R1', 'pin': '1'}]}],
}
ERC_REPORT = {'sheets': [{'path': '/', 'violations': [{
    'severity': 'error', 'type': 'power_pin_not_driven',
    'description': 'Input Power pin not driven by any Output Power pins',
    'items': [{'description': 'Symbol #PWR01 Pin 1 [Power input, Line]'}],
}]}]}


def analysis_citing(*references):
    return Analysis(summary='x', findings=[
        Finding(severity='warning', references=list(references), observation='y'),
    ])


class KicadAgentTest(TestCase):
    def test_prompt_carries_inventory_and_unsaved_warning(self):
        prompt = build_prompt(INVENTORY, 'Check it')

        self.assertIn('R1|10k|R_0603', prompt)
        self.assertIn('"VCC": ["R1.1"]', prompt)
        self.assertIn('unsaved editor changes', prompt)
        self.assertNotIn('ERC violations reported', prompt)

    def test_prompt_includes_erc_violations_when_requested(self):
        prompt = build_prompt(INVENTORY, 'Check it', erc_violations(ERC_REPORT))

        self.assertIn('power_pin_not_driven', prompt)
        self.assertIn('#PWR01', prompt)

    def test_flags_references_missing_from_the_inventory(self):
        self.assertEqual(ungrounded_references(analysis_citing('R1', 'VCC', 'U9'), INVENTORY), ['U9'])

    def test_accepts_symbols_cited_by_erc(self):
        violations = erc_violations(ERC_REPORT)

        self.assertEqual(ungrounded_references(analysis_citing('#PWR01', 'U9'), INVENTORY, violations), ['U9'])
