from unittest import TestCase
from unittest.mock import patch

from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import DocumentSpecifier, DocumentType, KiCadObjectType

from ipc_probe import probe


class IpcProbeTest(TestCase):
    @patch('ipc_probe.KiCad')
    def test_reads_schematic_symbols_without_claiming_unavailable_nets(self, ki_cad):
        client = ki_cad.return_value
        document = DocumentSpecifier(type=DocumentType.DOCTYPE_SCHEMATIC)
        document.sheet_path.path_human_readable = '/'
        client.get_open_documents.side_effect = [[document], []]
        response = editor_commands_pb2.GetItemsResponse()
        response.items.add()
        client._client.send.return_value = response

        result = probe('ipc://test')

        request, response_type = client._client.send.call_args.args
        self.assertFalse(request.header.document.HasField('sheet_path'))
        self.assertEqual(request.header.document.project, document.project)
        self.assertEqual(list(request.types), [KiCadObjectType.KOT_SCH_SYMBOL])
        self.assertIs(response_type, editor_commands_pb2.GetItemsResponse)
        inventory = result['schematic']['inventories'][0]
        self.assertEqual(inventory['symbol_count'], 1)
        self.assertIn('nets_error', inventory)
        self.assertNotIn('net_count', inventory)