import argparse
import json
from pathlib import Path
import sys

from kipy import KiCad
from kipy.errors import ConnectionError as KiCadConnectionError
from kipy.kicad import ApiError, DocumentType
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import KiCadObjectType
from kipy.proto.schematic import schematic_commands_pb2
from pynng import NNGException

IPC_ERRORS = (ApiError, KiCadConnectionError, NNGException, OSError)


def open_projects(socket_path: str | None, document_type: int) -> list[Path]:
    kicad = KiCad(socket_path=socket_path, client_name='kicad-agent-inventory')
    kicad.ping()
    return [Path(document.project.path) for document in kicad.get_open_documents(document_type)]


def probe(socket_path: str | None) -> dict:
    kicad = KiCad(socket_path=socket_path, client_name='kicad-agent-probe')
    kicad.ping()
    result = {'source': 'editor', 'kicad_version': str(kicad.get_version())}

    try:
        documents = kicad.get_open_documents(DocumentType.DOCTYPE_SCHEMATIC)
    except ApiError as error:
        result['schematic'] = {'error': str(error), 'inventory_tested': False}
    else:
        inventories = []
        for document in documents:
            inventory = {}
            request = editor_commands_pb2.GetItems()
            request.header.document.CopyFrom(document)
            # The editor scopes queries to the root sheet unless the sheet path is cleared.
            request.header.document.ClearField('sheet_path')
            request.types.append(KiCadObjectType.KOT_SCH_SYMBOL)
            try:
                response = kicad._client.send(request, editor_commands_pb2.GetItemsResponse)
                inventory['symbol_count'] = len(response.items)
            except ApiError as error:
                inventory['symbols_error'] = str(error)
            netlist_request = getattr(schematic_commands_pb2, 'GetSchematicNetlist', None)
            netlist_response = getattr(schematic_commands_pb2, 'SchematicNetlistResponse', None)
            if netlist_request is None or netlist_response is None:
                inventory['nets_error'] = 'Schematic netlist IPC messages are missing from kicad-python'
            else:
                netlist = netlist_request()
                netlist.document.CopyFrom(document)
                try:
                    response = kicad._client.send(netlist, netlist_response)
                    inventory['net_count'] = len(response.nets)
                except ApiError as error:
                    inventory['nets_error'] = str(error)
            inventories.append(inventory)
        result['schematic'] = {
            'open_documents': len(documents),
            'inventory_tested': bool(documents),
            'inventories': inventories,
        }

    try:
        documents = kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
        if documents:
            board = kicad.get_board()
            result['pcb'] = {
                'open_documents': len(documents),
                'footprint_count': len(board.get_footprints()),
                'net_count': len(board.get_nets()),
                'enabled_layer_count': len(board.get_enabled_layers()),
            }
        else:
            result['pcb'] = {'open_documents': 0}
    except ApiError as error:
        result['pcb'] = {'error': str(error)}

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description='Probe a running KiCad IPC server without edits.')
    parser.add_argument('--socket', help='Override the KiCad IPC socket URI')
    args = parser.parse_args()
    try:
        print(json.dumps(probe(args.socket), indent=2))
    except IPC_ERRORS as error:
        print(f'KiCad IPC unavailable: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())