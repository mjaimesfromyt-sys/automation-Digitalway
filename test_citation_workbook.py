from io import BytesIO

from openpyxl import Workbook, load_workbook
import pytest

import citation_discovery as discovery
from citation_discovery import add_directories, read_workbook


@pytest.mark.parametrize("header_row,with_category", [(1, True), (2, False)])
def test_read_and_append_with_project_column_layout(header_row, with_category):
    book = Workbook()
    sheet = book.active
    sheet.title = "Local Citations"
    sheet.cell(header_row, 2, "Submission Site")
    sheet.cell(header_row, 5, "Type of Backlinks")
    sheet.cell(header_row, 6, "Website")
    sheet.cell(header_row, 7, "Title/Name")
    sheet.cell(header_row, 8, "Description")
    if with_category:
        sheet.cell(header_row, 9, "Category")
    phone_col = 10 if with_category else 9
    sheet.cell(header_row, phone_col, "Phone")
    sheet.cell(header_row, phone_col + 1, "Address")
    sheet.cell(header_row, phone_col + 2, "Email")
    sheet.cell(header_row, phone_col + 6, "Remarks")
    sheet.cell(header_row + 1, 2, "https://example.com")
    sheet.cell(header_row + 1, 7, "Example Business")
    sheet.cell(header_row + 1, phone_col, "123456789")
    data = BytesIO()
    book.save(data)

    info = read_workbook(data.getvalue())

    assert info["existing"] == ["https://example.com"]
    assert info["client"]["name"] == "Example Business"
    assert info["client"]["phone"] == "123456789"
    assert info["client"]["category"] == ""

    updated = load_workbook(BytesIO(add_directories(data.getvalue(), info, [{"site": "https://new.example", "submission_url": "https://new.example/add"}])))
    last = updated["Local Citations"].max_row
    assert updated["Local Citations"].cell(last, phone_col).value == "123456789"
    assert updated["Local Citations"].cell(last, phone_col + 6).value == "To submit - https://new.example/add"


def test_read_workbook_rejects_unrelated_citation_sheet():
    book = Workbook()
    sheet = book.active
    sheet.title = "Local Citations"
    sheet["B2"] = "Business Name"
    data = BytesIO()
    book.save(data)

    with pytest.raises(ValueError, match="No citation table"):
        read_workbook(data.getvalue())


def test_detects_renamed_sheet_and_site_column_below_title():
    book = Workbook()
    book.active.title = "Overview"
    sheet = book.create_sheet("Directory Log")
    sheet["D12"] = "Directory URL"
    sheet["H12"] = "Business Name"
    sheet["D13"] = "https://first.example"
    sheet["D14"] = "https://second.example"
    sheet["H13"] = "Example Business"
    data = BytesIO()
    book.save(data)

    info = read_workbook(data.getvalue())
    assert (info["sheet"], info["columns"]["site"], info["client"]["name"]) == ("Directory Log", "D", "Example Business")
    updated = load_workbook(BytesIO(add_directories(data.getvalue(), info, [{"site": "https://new.example"}])))
    assert updated["Directory Log"].cell(updated["Directory Log"].max_row, 4).value == "https://new.example"
    assert updated["Overview"].max_row == 1


def test_manual_mapping_rejects_keyword_column():
    book = Workbook()
    sheet = book.active
    sheet.title = "Local Citations"
    sheet["B10"] = "Keyword"
    sheet["C10"] = "URL"
    for row in range(11, 21):
        sheet.cell(row, 2, "shipping containers")
        sheet.cell(row, 3, "https://client.example")
    data = BytesIO()
    book.save(data)

    with pytest.raises(ValueError, match="distinct directory sites"):
        read_workbook(data.getvalue(), "Local Citations", 10, {"site": "C"})
    with pytest.raises(ValueError, match="distinct directory sites"):
        read_workbook(data.getvalue(), "Local Citations", 10, {"site": "B"})


def test_finds_citation_table_below_keyword_section():
    book = Workbook()
    sheet = book.active
    sheet.title = "Local Citations"
    sheet["B10"] = "Keyword"
    sheet["C10"] = "URL"
    for row in range(11, 31):
        sheet.cell(row, 3, "https://client.example")
    sheet["B201"] = "Submission Site"
    sheet["G201"] = "Website"
    sheet["H201"] = "Title/Name"
    sheet["B202"] = "https://first.example"
    sheet["B203"] = "https://second.example"
    sheet["H202"] = "Example Business"
    data = BytesIO()
    book.save(data)

    info = read_workbook(data.getvalue())

    assert info["existing"] == ["https://first.example", "https://second.example"]
    assert info["columns"]["name"] == "H"
    with pytest.raises(ValueError, match="distinct directory sites"):
        read_workbook(data.getvalue(), "Local Citations", 10, {"site": "C"})


def test_manual_map_for_unfamiliar_header_names():
    book = Workbook()
    sheet = book.active
    sheet.title = "Campaign"
    sheet["E5"] = "Portal"
    sheet["H5"] = "Company"
    sheet["E6"] = "https://first.example"
    sheet["E7"] = "https://second.example"
    sheet["H6"] = "Example Business"
    data = BytesIO()
    book.save(data)

    with pytest.raises(ValueError, match="No citation table"):
        read_workbook(data.getvalue())
    info = read_workbook(data.getvalue(), "Campaign", 5, {"site": "E", "name": "H"})
    updated = load_workbook(BytesIO(add_directories(data.getvalue(), info, [{"site": "https://new.example"}])))

    assert info["existing"] == ["https://first.example", "https://second.example"]
    assert updated["Campaign"].cell(updated["Campaign"].max_row, 5).value == "https://new.example"
    assert updated["Campaign"].cell(updated["Campaign"].max_row, 8).value == "Example Business"


def test_discovery_skips_sites_already_in_uploaded_workbook(monkeypatch):
    monkeypatch.setattr(discovery.lbd, "tavily_search", lambda *args, **kwargs: [
        {"url": "https://example.com"}, {"url": "https://new.example"}])
    monkeypatch.setattr(discovery, "_check_directory", lambda url, country, cc: {
        "site": url, "domain": "new.example", "free": "Yes", "has_submit": True, "country_fit": country})
    info = {"existing_keys": ["example.com"], "client": {"website": "https://client.example"}}

    results, errors = discovery.discover_directories(info, "Restaurant", "Ottawa", "Ontario", "Canada", [], "test-key", target=1)

    assert [result["domain"] for result in results] == ["new.example"]
    assert errors == []
