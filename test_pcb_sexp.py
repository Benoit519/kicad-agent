from unittest import TestCase

from pcb_sexp import Node, N, Str, dump, num, parse_node, quote, splice, top_blocks, unquote


class ParseTest(TestCase):
    def test_reads_heads_atoms_quoted_strings_and_children(self):
        node = parse_node('(pad "1" smd roundrect (at -0.8 0 90) (net "A \\"b\\""))')

        self.assertEqual(node.head, 'pad')
        self.assertEqual(node.atoms(), ['1', 'smd', 'roundrect'])
        self.assertIsInstance(node.items[0], Str)
        self.assertNotIsInstance(node.items[1], Str)
        self.assertEqual(node.first('at').atoms(), ['-0.8', '0', '90'])
        self.assertEqual(unquote(node.first('net').atom()), 'A "b"')

    def test_spans_cover_exactly_the_node_text(self):
        text = '(a (b 1) (c "x)" 2))'
        node = parse_node(text)

        child = node.first('c')

        self.assertEqual(text[child.start:child.end], '(c "x)" 2)')
        self.assertEqual((node.start, node.end), (0, len(text)))

    def test_parens_inside_strings_do_not_confuse_the_scanner(self):
        blocks = top_blocks('(kicad_pcb (version 1) (gr_text "a(b" (at 1 2)) (segment (net "x)y")))')

        self.assertEqual([head for head, _, _ in blocks], ['version', 'gr_text', 'segment'])

    def test_top_blocks_give_the_spans_of_the_root_children(self):
        text = '(kicad_pcb\n\t(version 1)\n\t(via (at 1 2))\n)\n'

        (_, v_start, v_end), (head, start, end) = top_blocks(text)

        self.assertEqual(text[start:end], '(via (at 1 2))')
        self.assertEqual(head, 'via')

    def test_unbalanced_text_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_node('(a (b)')
        with self.assertRaises(ValueError):
            top_blocks('(kicad_pcb (via')


class DumpTest(TestCase):
    def test_atoms_only_lists_stay_on_one_line(self):
        self.assertEqual(dump(N('at', '1', '2', '90')), '(at 1 2 90)')

    def test_children_go_on_their_own_indented_lines(self):
        text = dump(N('transform', N('translate', '1', '2'), N('rotate', '90')), 1)

        self.assertEqual(text, '(transform\n\t\t(translate 1 2)\n\t\t(rotate 90)\n\t)')

    def test_dumped_text_parses_back_to_the_same_tree(self):
        tree = N('pad', quote('1'), 'smd', N('at', '0', '0'), N('net', quote('A"B')), N('layers', quote('F.Cu'), quote('F.Mask')))

        back = parse_node(dump(tree))

        self.assertEqual(dump(back), dump(tree))
        self.assertEqual(unquote(back.first('net').atom()), 'A"B')

    def test_points_stay_on_one_line(self):
        self.assertEqual(dump(N('pts', N('xy', '0', '0'), N('xy', '1', '1'))), '(pts (xy 0 0) (xy 1 1))')


class HelpersTest(TestCase):
    def test_numbers_have_no_noise(self):
        self.assertEqual([num(v) for v in (1.0, 0.1 + 0.2, -0.0, 12.3456789, '3')], ['1', '0.3', '0', '12.345679', '3'])

    def test_splice_applies_edits_without_shifting_the_others(self):
        self.assertEqual(splice('0123456789', [(2, 4, 'AB'), (6, 7, ''), (9, 9, 'z')]), '01AB4578z9')

    def test_node_helper_skips_none_children(self):
        self.assertEqual(len(N('x', '1', None, '2').items), 2)
        self.assertIsInstance(Node(), Node)
