"""Excel exports in the same layout as the warehouse sheets.

Every product family is exported with the exact columns (names and order) of
its master Excel — and those names are the import template's, so an export can
be imported straight back. After them come:

* Live exports:        Store, Stock In Status
* Sold / out exports:  Store + Client Name, Invoice No, OLF / DC No,
                       Stock Status, Stock Out Date  (the "— Stock Out" import's
                       columns, so a sold export re-imports as stocked out)
* Faulty exports:      Store, Stock In Status + the same stock-out columns
                       (filled in when the faulty item has gone out)
"""
from datetime import date, datetime
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone

SPARE_COLUMNS = [
    'Sr.No', 'Product', 'Brand', 'Model', 'Part No', 'Alt Part No', 'Serial No', 'Alt Serial. no', 'Specs',
    'QTY', 'Barcode No', 'Location', 'Reference Location', 'Remark(describe exact issue)',
]
CARD_COLUMNS = [
    'Sr.No', 'Product', 'Brand', 'OEM', 'Brand Model No', 'Interface(Sas/Sata/Fc/Scsi)', 'Part No', 'Alt Part No',
    'Brand Serial no 1', 'Capacity', 'Port', 'Barcode', 'Location', 'Reference Location', 'Remarks',
]
CPU_COLUMNS = [
    'Sr.No', 'Product', 'Brand', 'Model', 'Part No', 'No of Cores', 'No of Threads', 'GHZ', 'Frequency', 'Cache',
    'Barcode', 'Location', 'Reference Location', 'Remark', 'GEN',
]
MEMORY_COLUMNS = [
    'Sr.No', 'Product', 'Brand', 'OEM', 'Model', 'Part No 1', 'Part No 2', 'Part No 3', 'Size',
    'Ram Type(Ecc Regd/Fb Dimm )', 'DDR Version(PC)', 'Frequency', 'Rank', 'Serial No', 'QTY', 'Barcode',
    'Location', 'Reference location', 'Remark', 'New Location',
]
HARDDISK_COLUMNS = [
    'Sr No', 'Product', 'Brand', 'OEM', 'Brand Model No', 'OEM Model No', 'Capacity', 'RPM', 'Interface(Sas/Sata/Fc)',
    'Health', 'GB/S', 'Part No', 'Alt Part no', 'Alt Fru No / Alt Part No (1)', 'Alt Fru No / Alt Part No (2)',
    'Alt Fru No / Alt Part No (3)', 'Retail Part No(Box Pack)', 'Spare Part No-Tray', 'GPN Code', 'Brand Serial no 1',
    'Oem Serial no', 'Serial No', 'Firmware', 'Size(2.5/3.5)', 'Barcode', 'Tray -Barcode', 'Location',
    'Reference Location', 'Remark', 'Status',
]
SFP_COLUMNS = [
    'Sr no', 'Product', 'Brand', 'Model no', 'Part no', 'Descripition', 'Fibre type (SMF/MMF)', 'Data Rate',
    'Serial no', 'Barcode', 'Location', 'Reference Location', 'Remark',
]
RAILKIT_COLUMNS = [
    'Sr.No', 'Product', 'Brand', 'Left/Right', 'Part No', 'Serial No', 'SPECS', 'Barcode', 'Supported Model', 'QTY',
    'Location', 'Reference Location', 'Remark(describe exact issue)',
]
NETWORKING_COLUMNS = [
    'Sr.No', 'Product', 'Brand', 'Part no', 'Alt Part No', 'Serial No', 'Alt Serial No', 'Specs', 'QTY', 'Barcode No',
    'Location', 'Reference Location', 'Remark (Describe exact Issue)',
]

LIVE_TAIL = ['Store', 'Stock In Status']
OUT_TAIL = ['Store', 'Client Name', 'Invoice No', 'OLF / DC No', 'Stock Status', 'Stock Out Date']
FAULTY_TAIL = ['Store', 'Stock In Status', 'Client Name', 'Invoice No', 'OLF / DC No', 'Stock Status', 'Stock Out Date']

# Which import header map tells us the field behind each column.
_FAMILY = {
    'Spare': (SPARE_COLUMNS, 'spare_miscellaneous'),
    'Controller': (SPARE_COLUMNS, 'spare_miscellaneous'),
    'Card': (CARD_COLUMNS, 'card'),
    'CPU': (CPU_COLUMNS, 'cpu'),
    'Memory': (MEMORY_COLUMNS, 'memory'),
    'HardDisk': (HARDDISK_COLUMNS, 'harddisk'),
    'SFP': (SFP_COLUMNS, 'sfp'),
    'RailKit': (RAILKIT_COLUMNS, 'railkit'),
    'NetworkingSpare': (NETWORKING_COLUMNS, 'networking_spare'),
}


def _norm(text):
    return ' '.join(str(text or '').split()).upper()


def family_columns(model_class):
    """(columns, {column: field}) for an inventory model."""
    from apps.core.importers import HEADER_MAPS
    columns, map_key = _FAMILY.get(model_class.__name__, _FAMILY['Spare'])
    by_header = {_norm(h): f for h, f in HEADER_MAPS[map_key].items()}
    by_header.update({_norm('Size(2.5/3.5)'): 'size', _norm('GEN'): 'gen', _norm('Product'): 'category'})
    return columns, {c: by_header.get(_norm(c)) for c in columns}


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        return timezone.localtime(value).replace(tzinfo=None) if timezone.is_aware(value) else value
    if isinstance(value, date):
        return value
    return value


def item_value(item, field):
    """The value of one export column for a category record (Spare, HardDisk ...)."""
    product = item.product
    if field == 'category':
        return product.category.name if product.category_id else ''
    if field == 'brand':
        brand = getattr(item, 'brand', None)
        return brand.name if brand is not None else (product.brand or '')
    if field == 'serial_no':
        return product.serial_no or getattr(item, 'serial_no', '') or ''
    if not field:
        return ''
    value = getattr(item, field, None)
    if value in (None, '') and field in ('part_no', 'model'):
        value = getattr(product, field, None)
    return _cell(value)


def tail_values(item, state):
    store = getattr(item, 'latest_location', None) or getattr(item, 'latest_store', None) or ''
    status = getattr(item, 'latest_status', None) or ''
    is_out = getattr(item, 'latest_type', None) == 'OUT'
    out = [
        getattr(item, 'latest_client', '') or '', getattr(item, 'latest_invoice', '') or '',
        getattr(item, 'latest_olf_dc', '') or '', status if is_out else '',
        _cell(getattr(item, 'latest_out_date', None)) if is_out else '',
    ]
    if state == 'live':
        return [store, status]
    if state == 'sold':
        return [store] + out
    return [store, '' if is_out else status] + (out if is_out else ['', '', '', '', ''])


def tail_columns(state):
    return {'live': LIVE_TAIL, 'sold': OUT_TAIL}.get(state, FAULTY_TAIL)


def xlsx_response(sheet_title, header, rows, filename):
    """Stream rows into a one-sheet workbook (bold header, frozen, filterable)."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    sheet = book.create_sheet(''.join(' ' if ch in '\\/?*[]:' else ch for ch in sheet_title)[:31].strip() or 'Export')
    sheet.freeze_panes = 'A2'
    for index, title in enumerate(header, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = min(max(len(title) + 3, 12), 34)
    bold, fill = Font(bold=True), PatternFill(fill_type='solid', fgColor='DCEBFF')
    head = []
    for title in header:
        cell = WriteOnlyCell(sheet, value=title)
        cell.font, cell.fill = bold, fill
        head.append(cell)
    sheet.append(head)
    count = 0
    for row in rows:
        sheet.append(row)
        count += 1
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(header))}{count + 1}'
    stream = BytesIO()
    book.save(stream)
    response = HttpResponse(stream.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def inventory_export_response(queryset, model_class, label, state, kind):
    columns, fields = family_columns(model_class)
    header = columns + tail_columns(state)

    def rows():
        for n, item in enumerate(queryset.iterator(chunk_size=1000), start=1):
            values = [n if c in ('Sr.No', 'Sr No', 'Sr no') else item_value(item, fields[c]) for c in columns]
            yield values + tail_values(item, state)

    stamp = timezone.localdate().isoformat()
    return xlsx_response(f'{label} {state}', header, rows(), f'{kind}-{state}-{stamp}.xlsx')
