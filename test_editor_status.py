from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from kipy.errors import ConnectionError as KiCadConnectionError

from schematic_inventory import editor_status


class EditorStatusTest(TestCase):
    document = Path('C:/work/board/sub/sheet.kicad_sch').resolve()

    @patch('ipc_probe.open_projects')
    def test_reports_open_project_from_a_subfolder(self, open_projects):
        open_projects.return_value = [Path('C:/work/board').resolve()]

        self.assertEqual(editor_status(self.document)['status'], 'open')

    @patch('ipc_probe.open_projects')
    def test_reports_other_projects_as_not_open_with_a_caveat(self, open_projects):
        open_projects.return_value = [Path('C:/work/other').resolve()]

        result = editor_status(self.document)

        self.assertEqual(result['status'], 'not_open_in_reachable_editor')
        self.assertIn('without IPC', result['detail'])

    @patch('ipc_probe.open_projects', side_effect=KiCadConnectionError('refused'))
    def test_unreachable_ipc_is_unknown_not_closed(self, _):
        self.assertEqual(editor_status(self.document)['status'], 'unknown')
