"""Bounded XLSX reading for cleared, explicitly resumed SQR submissions only."""

from decimal import Decimal, InvalidOperation
from io import BytesIO
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from django.db import DatabaseError
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

from hub.models import SqrSubmission

from .sqr_import import SqrWorkbookImport, _normalize_import_text

MAX_ENTRIES = 256
MAX_EXPANDED = 50 * 1024 * 1024
MAX_ROWS = 10_000
MAX_COLUMNS = 128
MAX_CELLS = 500_000


class InvalidWorkbook(ValueError):
    """Never return parser output or workbook contents to the browser."""


class _BoundedImport(SqrWorkbookImport):
    @staticmethod
    def _parse_int(raw_value, label):
        # Both integer fields are percentages. Clamp before expanding scientific notation to an integer.
        if raw_value in (None, ''):
            return None
        try:
            value = Decimal(str(raw_value))
        except InvalidOperation:
            return None
        return int(min(100, max(0, value))) if value.is_finite() else None


def _reject(*args):
    raise InvalidWorkbook


def _inspect_part(stream, remaining):
    # Count sparse worksheet extents, not just encoded cells or the optional dimension hint.
    height = width = cell_count = depth = 0
    parser = expat.ParserCreate(namespace_separator='}')
    parser.StartDoctypeDeclHandler = _reject
    parser.ExternalEntityRefHandler = _reject

    def start(name, attrs):
        nonlocal height, width, cell_count, depth
        depth += 1
        if depth > 128:
            raise InvalidWorkbook
        tag = name.rsplit('}', 1)[-1]
        if tag == 'row':
            number = int(attrs.get('r', height + 1))
            if not height < number <= MAX_ROWS + 1:
                raise InvalidWorkbook
            height = number
        elif tag == 'c':
            cell_count += 1
            row, column = coordinate_to_tuple(attrs['r'])
            if row != height or not 1 <= column <= MAX_COLUMNS or cell_count > MAX_CELLS:
                raise InvalidWorkbook
            width = max(width, column)
        elif tag == 'dimension' and 'ref' in attrs:
            _, _, column, row = range_boundaries(attrs['ref'])
            if not column or not row or column > MAX_COLUMNS or row > MAX_ROWS + 1:
                raise InvalidWorkbook
        elif tag == 'Override' and 'macroenabled' in attrs.get('ContentType', '').lower():
            raise InvalidWorkbook

    def end(name):
        nonlocal depth
        depth -= 1

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    while chunk := stream.read(64 * 1024):
        remaining -= len(chunk)
        if remaining < 0:
            raise InvalidWorkbook
        parser.Parse(chunk, False)
    parser.Parse(b'', True)
    return remaining, height, max(cell_count, height * width)


def _preflight(data):
    with ZipFile(BytesIO(data)) as archive:
        parts = archive.infolist()
        if len(parts) > MAX_ENTRIES or sum(part.file_size for part in parts) > MAX_EXPANDED:
            raise InvalidWorkbook
        remaining, rows, cells = MAX_EXPANDED, 0, 0
        seen = set()
        for part in parts:
            name = part.filename.casefold()
            if (name in seen or part.flag_bits & 1 or part.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                    or name.startswith('/') or '\\' in name or '..' in name.split('/')):
                raise InvalidWorkbook
            seen.add(name)
            if part.is_dir():
                continue
            if not name.endswith(('.xml', '.rels')) or name.startswith('xl/externallinks/'):
                raise InvalidWorkbook
            with archive.open(part) as stream:
                remaining, height, count = _inspect_part(stream, remaining)
            rows += height
            cells += count
            if rows > MAX_ROWS + 1 or cells > MAX_CELLS:
                raise InvalidWorkbook
        if not {'[content_types].xml', 'xl/workbook.xml'} <= seen:
            raise InvalidWorkbook
        return rows


def _check_layout(sheet, importer, rows):
    sheet.reset_dimensions()
    sheet.calculate_dimension(force=True)
    if not sheet.max_column or not sheet.max_row or sheet.max_column > MAX_COLUMNS:
        raise InvalidWorkbook
    # Shared strings can occupy more space when referenced by many cells than in the ZIP members.
    remaining = MAX_EXPANDED
    for row in sheet.iter_rows(values_only=True):
        remaining -= sum(len(value.encode('utf-8')) for value in row if isinstance(value, str))
        if remaining < 0:
            raise InvalidWorkbook
    first = next(sheet.iter_rows(max_row=1, values_only=True))
    if importer._detect_data_start_row(sheet) == 2:
        headers = [_normalize_import_text(value) for value in first]
        legacy = importer.LEGACY_POSITIONAL_HEADERS
        layouts = (importer.EXPECTED_HEADERS, legacy, [h for h in legacy if h not in ('Remarks', 'Hold Reason')])
        if not any(headers == [_normalize_import_text(h) for h in layout] for layout in layouts):
            raise InvalidWorkbook
    else:
        # Without headers require a recognizable positional SQR, not an arbitrary spreadsheet.
        if rows > MAX_ROWS or not 2 <= sheet.max_column <= len(importer.LEGACY_POSITIONAL_HEADERS) or not first[1]:
            raise InvalidWorkbook
        importer._parse_reference_code(str(first[1]))


def parse_workbook(data, actor):
    from openpyxl import load_workbook

    importer = _BoundedImport()
    try:
        rows = _preflight(data)
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook.active
            _check_layout(sheet, importer, rows)
            payloads = importer._parse_worksheet(sheet, actor=actor, user_id=actor.pk, job_id=None)
            identifiers = set()
            hour_fields = [SqrSubmission._meta.get_field(name) for name in ('sse_manhrs', 'pm_manhrs')]
            for payload in payloads:
                values = payload['data']
                for field in hour_fields:
                    field.clean(values[field.name], payload['instance'])
                reference = values['reference_code'].casefold()
                if reference and reference in identifiers:
                    raise InvalidWorkbook
                identifiers.add(reference)
            return payloads
        finally:
            workbook.close()
    except DatabaseError:
        raise
    except Exception as exc:
        raise InvalidWorkbook from exc
