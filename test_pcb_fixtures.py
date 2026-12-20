"""Shared fixtures for the board tests: a tiny footprint library, a netlist and blank boards."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pcb_actions import PcbAction, PcbEditor, Rules
from pcb_checks import Netlist, NetlistComponent

BLANK = '(kicad_pcb\n\t(version 20261031)\n\t(generator "pcbnew")\n\t(generator_version "11.0")\n)\n'

TEXT = '(effects (font (size 1 1) (thickness 0.15)))'


def module(name: str, pads: str, courtyard: str = '(start -1.8 -0.8) (end 1.8 0.8)') -> str:
    return (f'(footprint "{name}"\n\t(version 20260206)\n\t(generator "test")\n\t(layer "F.Cu")\n\t(descr "test part")\n'
            f'\t(property "Reference" "REF**" (at 0 -1.5 0) (layer "F.SilkS") {TEXT})\n'
            f'\t(property "Value" "{name}" (at 0 1.5 0) (layer "F.Fab") {TEXT})\n'
            f'\t(attr smd)\n\t(fp_rect {courtyard} (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))\n'
            f'\t(fp_text user "${{REFERENCE}}" (at 0 0 0) (layer "F.Fab") {TEXT})\n{pads}\n'
            f'\t(embedded_fonts no)\n)\n')


def pad(number: str, x: float, y: float, w: float = 1.0, h: float = 1.2) -> str:
    return (f'\t(pad "{number}" smd roundrect (at {x} {y}) (size {w} {h}) '
            f'(layers "F.Cu" "F.Mask" "F.Paste") (roundrect_rratio 0.25))')


TWO_PADS = module('R2', pad('1', -1, 0) + '\n' + pad('2', 1, 0))
THREE_PADS = module('Q3', '\n'.join([pad('1', -1, -0.95), pad('2', -1, 0.95), pad('3', 1, 0)]),
                    '(start -1.8 -1.6) (end 1.8 1.6)')


def comp(reference: str, footprint: str = 'Test:R2', value: str = '10k') -> NetlistComponent:
    return NetlistComponent(reference, value, footprint, 'Resistor', f'/{reference.lower()}-id', 'demo', 'demo.kicad_sch')


def node(reference: str, pin: str) -> dict:
    return {'reference': reference, 'pin': pin, 'function': '', 'type': 'passive'}


def netlist() -> Netlist:
    return Netlist(
        components={'R1': comp('R1'), 'R2': comp('R2'), 'C1': comp('C1', 'Test:R2', '100n'), 'U1': comp('U1', '', 'IC')},
        nets={'GND': [node('R1', '1'), node('C1', '1')], '+3V3': [node('R1', '2'), node('C1', '2')],
              '/SIG': [node('R2', '1')], 'unconnected-(R2-Pad2)': [node('R2', '2')]})


def action(kind: str, **fields) -> PcbAction:
    return PcbAction(kind=kind, **fields)


class EditorCase(TestCase):
    """An editor on a blank board with a two-pad and a three-pad footprint library."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        library = self.folder / 'libs' / 'Test.pretty'
        library.mkdir(parents=True)
        (library / 'R2.kicad_mod').write_text(TWO_PADS, encoding='utf-8')
        (library / 'Q3.kicad_mod').write_text(THREE_PADS, encoding='utf-8')
        self.libs = self.folder / 'libs'

    def editor(self, text: str = BLANK, nets: Netlist | None = None, rules: Rules | None = None) -> PcbEditor:
        return PcbEditor(text, self.libs, self.folder, rules or Rules(), nets if nets is not None else netlist(), 'demo.kicad_sch')

    def run_actions(self, editor: PcbEditor, *actions: PcbAction) -> PcbEditor:
        for item in actions:
            editor.apply(item)
        return editor

    def placed(self, *actions: PcbAction, text: str = BLANK, nets: Netlist | None = None) -> PcbEditor:
        return self.run_actions(self.editor(text, nets), *actions)
