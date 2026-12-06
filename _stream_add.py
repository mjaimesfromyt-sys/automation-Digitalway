"""Streaming replacement body for add_directories().

Keeps byte-literal escaping readable while add_directories() itself lives in
citation_discovery.py.
"""

from __future__ import annotations

import re
from xml.sax.saxutils import escape

CLIENT_FIELDS = ("website", "name", "description", "category", "phone", "address", "email")

# Byte-literal regex fragments (namespace prefix interpolated at runtime).
ROW_PATTERN = rb"<" + rb"(?P<pfx>\w+:)?row\b[^>]*?r=\"(\d+)\"[^>]*?(?:/>|>.*?</(?P=pfx)?row>)"
CELL_PATTERN = rb"<" + rb"(?P<pfx>\w+:)?c\b[^>]*?r=\"([A-Z]+)\d+\"[^>]*?\bs=\"(\d+)\""
DIMENSION_PATTERN = rb"<(?:(?P<pfx>\w+:)?)?dimension ref=\"[^\"]*\""


def stream_add_directories(sheet_xml, info, chosen, label, column_index_from_string,
                            get_column_letter, writer, max_col_letter="P"):
    """Write the modified worksheet into `writer` (an open output ZIP entry).

    Streams the modified sheet as prefix / new rows / suffix so the complete
    modified worksheet is never materialised as one large byte string.
    Returns the row number of the last inserted row.
    """
    if not sheet_xml:
        raise ValueError("Worksheet XML entry is empty or could not be read.")

    prefix_match = re.match(rb"<\?xml[^>]*?>\s*<(\w+:)?worksheet", sheet_xml)
    p = prefix_match.group(1) if prefix_match and prefix_match.group(1) else b""

    # ---- Locate the last row and the per-column styles of a citation row ----
    last_row = 1
    styles: dict[str, str] = {}
    row_pat = rb"<" + p + rb"row\b[^>]*?r=\"(\d+)\"[^>]*?(?:/>|>.*?</" + p + rb"row>)"
    cell_pat = rb"<" + p + rb"c\b[^>]*?r=\"([A-Z]+)\d+\"[^>]*?\bs=\"(\d+)\""
    site_column = info["columns"]["site"]
    for match in re.finditer(row_pat, sheet_xml, re.S):
        row_number = int(match.group(1))
        if row_number > last_row:
            last_row = row_number
        cells = re.findall(cell_pat, match.group(0))
        if any(col.decode() == site_column for col, _ in cells) and row_number > 1:
            styles = {col.decode(): style.decode() for col, style in cells}

    columns = info["columns"]
    client = info["client"]

    def cell_bytes(col: str, row: int, value) -> bytes:
        style = b' s="' + styles[col].encode() + b'"' if col in styles else b""
        ref = col.encode() + str(row).encode()
        if value in (None, ""):
            tag = b"<" + p + b'c r="' + ref + b'"'
            return tag + style + b"/>"
        text = str(value).replace("\x00", "").replace("\r", " ").replace("\n", " ")
        if text.lstrip(" \t\f\v").startswith(("=", "+", "-", "@")):
            text = "'" + text
        return (b"<" + p + b'c r="' + ref + b'"' + style + b' t="inlineStr"><' + p +
                b"is><" + p + b't xml:space="preserve">' + escape(text).encode() + b"</" + p +
                b"t></" + p + b"is></" + p + b"c>")

    # ---- Build the new rows (small: one row per selected directory) ----
    new_rows: list[bytes] = []
    row = last_row + 2  # one blank row between month groups, like the existing sheet
    column_count = max(16, *(column_index_from_string(col) for col in columns.values()))
    for index, item in enumerate(chosen):
        values = {get_column_letter(col): "" for col in range(1, column_count + 1)}
        values.update({"A": label if index == 0 else "", columns["site"]: item["site"]})
        if "type" in columns:
            values[columns["type"]] = "Local Citation"
        for field in CLIENT_FIELDS:
            if field in columns:
                values[columns[field]] = client.get(field, "")
        if "remarks" in columns:
            values[columns["remarks"]] = f"To submit - {item.get('submission_url') or item['site']}"
        cells = b"".join(cell_bytes(col, row, values[col])
                         for col in sorted(values, key=column_index_from_string))
        new_rows.append(b"<" + p + b'row r="' + str(row).encode() + b'">' + cells + b"</" + p + b"row>")
        row += 1

    # ---- Write the modified worksheet in bounded parts ----
    close_tag = b"</" + p + b"sheetData>"
    index = sheet_xml.find(close_tag)
    chunk = 1024 * 1024

    if index < 0:
        # Empty sheet: <sheetData/> self-closing form.
        marker = sheet_xml.find(b"sheetData")
        cut = sheet_xml.find(b">", marker) + 1
        head = sheet_xml[:cut]
        tail = sheet_xml[cut:]
        writer.write(head[:-2] + b">")
        writer.write(b"<" + p + b"sheetData>")
        for part in new_rows:
            writer.write(part)
        writer.write(b"</" + p + b"sheetData>")
        writer.write(tail)
        return row - 1

    prefix = sheet_xml[:index]
    suffix = sheet_xml[index + len(close_tag):]

    # Widen the declared dimension to cover the inserted rows.
    dim_match = re.search(DIMENSION_PATTERN, prefix)
    if dim_match:
        candidates = list(columns.values()) + list(styles.keys()) + [max_col_letter]
        widest = max(candidates, key=column_index_from_string)
        namespace = dim_match.group("pfx") or b""
        new_dimension = (b"<" + namespace + b'dimension ref="A1:' +
                         widest.encode() + str(row - 1).encode() + b'"')
        prefix = prefix[:dim_match.start()] + new_dimension + prefix[dim_match.end():]

    for offset in range(0, len(prefix), chunk):
        writer.write(prefix[offset:offset + chunk])
    for part in new_rows:
        writer.write(part)
    writer.write(close_tag)
    for offset in range(0, len(suffix), chunk):
        writer.write(suffix[offset:offset + chunk])
    return row - 1
