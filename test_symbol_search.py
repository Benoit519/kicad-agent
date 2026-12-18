from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from schematic_actions import Libraries
from kicad_planner import symbol_help
from symbol_search import candidate_help, find_symbols, score, search_terms, symbol_names, usable


def pin(number, name):
    return (f'\t\t\t(pin passive line\n\t\t\t\t(at 0 1 0)\n\t\t\t\t(name "{name}"\n\t\t\t\t)\n'
            f'\t\t\t\t(number "{number}"\n\t\t\t\t)\n\t\t\t)\n')


def symbol(name, pins=2, units=1, extends=''):
    body = f'\t(symbol "{name}"\n'
    if extends:
        body += f'\t\t(extends "{extends}")\n'
    for unit in range(1, units + 1):
        body += f'\t\t(symbol "{name}_{unit}_1"\n' + ''.join(pin(n, f'P{n}') for n in range(1, pins + 1)) + '\t\t)\n'
    return body + '\t)\n'


class SymbolSearchTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        (self.folder / 'Timer.kicad_sym').write_text(
            '(kicad_symbol_lib\n' + symbol('NE555P', 8) + symbol('NE555D', 8) + symbol('LM555xM', 8)
            + symbol('NE555_Derived', 8, extends='NE555P') + symbol('TL082', 8, units=3) + ')\n', encoding='utf-8')
        (self.folder / 'Transistor_BJT.kicad_sym').write_text(
            '(kicad_symbol_lib\n' + symbol('2N3904', 3) + symbol('BC547', 3) + ')\n', encoding='utf-8')
        (self.folder / 'Regulator_Linear.kicad_sym').write_text(
            '(kicad_symbol_lib\n' + symbol('L7805', 3) + symbol('LM7805_TO220', 3) + ')\n', encoding='utf-8')

    def part(self, reference='U1', kind='', value='-'):
        return {'reference': reference, 'kind': kind, 'value': value}

    def test_only_top_level_symbols_are_indexed(self):
        names = {lib_id for lib_id, _ in symbol_names(str(self.folder))}

        self.assertIn('Timer:NE555P', names)
        self.assertNotIn('Timer:NE555P_1_1', names)
        self.assertEqual(len(names), 9)

    def test_passive_values_are_not_searched_but_type_numbers_are(self):
        for value in ('10k', '100nF', '4.7uF', '330', '5V', '1M', '2.2\u00b5F', '47\u03a9'):
            with self.subTest(value=value):
                self.assertEqual(search_terms(self.part('R1', 'resistor', value)), [])
        self.assertEqual(search_terms(self.part('U1', '555 timer', 'NE555')), ['ne555', '555'])
        self.assertEqual(search_terms(self.part('Q1', 'NPN transistor', '2N3904')), ['2n3904'])
        self.assertEqual(search_terms(self.part('U2', 'LM358 op-amp', '-')), ['lm358'])
        self.assertEqual(search_terms(self.part('D1', 'LED', '-')), [])

    def test_the_closest_names_rank_first(self):
        self.assertGreater(score('ne555', 'ne555p'), score('ne555', 'lm555xm'))
        self.assertEqual(score('2n3904', '2n3904'), 1000)
        self.assertGreater(score('lm7805', 'lm7805_to220'), score('lm7805', 'l7805'))
        self.assertGreater(score('lm7805', 'l7805'), 0)
        self.assertEqual(score('ne555', 'bc547'), 0)

    def test_derived_and_multi_unit_symbols_are_never_offered(self):
        self.assertIsNone(usable('Timer:NE555_Derived', self.folder))
        self.assertIsNone(usable('Timer:TL082', self.folder))
        self.assertIsNone(usable('Timer:Nope', self.folder))
        self.assertIsNone(usable('Nope:NE555P', self.folder))
        self.assertIsNotNone(usable('Timer:NE555P', self.folder))

        found = [lib_id for lib_id, _ in find_symbols(self.folder, 'ne555')]

        self.assertEqual(found[:2], ['Timer:NE555P', 'Timer:NE555D'])
        self.assertNotIn('Timer:NE555_Derived', found)
        self.assertNotIn('Timer:TL082', found)

    def test_candidates_are_listed_with_their_pins_for_the_part_that_needs_them(self):
        text = candidate_help(self.folder, [
            self.part('U1', '555 timer', 'NE555'), self.part('Q1', 'NPN transistor', '2N3904'),
            self.part('R1', 'resistor', '10k'), self.part('U3', 'regulator', 'LM7805')])

        lines = text.splitlines()
        self.assertTrue(any(line.startswith('Timer:NE555P: 1 (P1), 2 (P2)') and line.endswith('[candidate for U1]')
                            for line in lines), text)
        self.assertIn('Transistor_BJT:2N3904: 1 (P1), 2 (P2), 3 (P3)   [candidate for Q1]', lines)
        self.assertTrue(any('[candidate for U3]' in line and line.startswith('Regulator_Linear:') for line in lines))
        self.assertFalse(any('candidate for R1' in line for line in lines))
        self.assertEqual(len(lines), len(set(lines)))

    def test_nothing_is_offered_when_nothing_matches(self):
        self.assertEqual(candidate_help(self.folder, [self.part('U9', 'mystery chip', 'ZZ9999')]), '')

    def test_symbol_help_adds_the_candidates_after_the_usual_symbols(self):
        (self.folder / 'Device.kicad_sym').write_text('(kicad_symbol_lib\n' + symbol('R', 2) + ')\n', encoding='utf-8')

        text = symbol_help(Libraries(self.folder, self.folder), [], [self.part('U1', '555 timer', 'NE555')])

        lines = text.splitlines()
        self.assertEqual(lines[0], 'Device:R: 1 (P1), 2 (P2)')
        self.assertTrue(lines[1].startswith('Timer:NE555'))

    def test_very_large_symbols_are_shortened(self):
        (self.folder / 'MCU.kicad_sym').write_text('(kicad_symbol_lib\n' + symbol('STM32F103', 100) + ')\n',
                                                   encoding='utf-8')

        text = candidate_help(self.folder, [self.part('U1', 'microcontroller', 'STM32F103')])

        self.assertIn(', ...', text)
        self.assertLess(len(text), 1500)
