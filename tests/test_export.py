"""Answer export: CSV without spreadsheet formulas, Markdown reports."""
from linkiq.service import rows_csv, turn_markdown


def test_csv_neutralises_formulas_but_keeps_numbers():
    text = rows_csv(["a", "b"], [{"a": "=HYPERLINK(\"x\")", "b": -12.5}, {"a": "+1 415 555", "b": {"k": 1}}])
    import csv
    import io
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[1] == ["'=HYPERLINK(\"x\")", "-12.5"]
    assert rows[2] == ["'+1 415 555", '{"k": 1}']


def test_markdown_report():
    md = turn_markdown({"question": "revenue by country", "columns": ["country", "revenue"],
                        "rows": [{"country": "USA", "revenue": 523.06}, {"country": "A|B", "revenue": 1}],
                        "sql": "SELECT 1", "workspace_label": "Chinook", "sources": [{"table": "public.invoice"}],
                        "scope": ["invoice.billing_country in USA"]})
    assert md.startswith("# revenue by country")
    assert "| country | revenue |" in md and "| USA | 523.06 |" in md and "A\\|B" in md
    assert "```sql\nSELECT 1\n```" in md and "Chinook (public.invoice)" in md and "row rules" in md


def test_markdown_non_answer():
    assert "_refusal:_ no" in turn_markdown({"question": "q", "kind": "refusal", "message": "no"})


def test_openapi_array_styles():
    from linkiq.systems import openapi_request
    tool = {"call": {"method": "GET", "path": "/r/{ids}", "body": False,
                     "params": [{"name": "ids", "in": "path"}, {"name": "symbols", "in": "query", "explode": False},
                                {"name": "tag", "in": "query", "explode": True}, {"name": "on", "in": "query"}]}}
    _, url, query, _ = openapi_request("https://x.test/v1", tool, {"ids": [1, 2], "symbols": ["USD", "GBP"], "tag": ["a", "b"], "on": True})
    assert url == "https://x.test/v1/r/1%2C2"
    assert query == {"symbols": "USD,GBP", "tag": ["a", "b"], "on": "true"}


def test_swagger2_converted():
    from linkiq.systems import openapi_tools
    spec = {"swagger": "2.0", "host": "api.test", "basePath": "/v2", "schemes": ["http", "https"],
            "definitions": {"Pet": {"type": "object"}},
            "paths": {"/pets/{id}": {"get": {"operationId": "getPet", "parameters": [
                {"name": "id", "in": "path", "type": "integer", "required": True},
                {"name": "tags", "in": "query", "type": "array", "items": {"type": "string"}}]},
                "put": {"operationId": "putPet", "parameters": [{"name": "pet", "in": "body", "schema": {"$ref": "#/definitions/Pet"}}]}}}}
    base, tools = openapi_tools(spec, "http://api.test/spec.json")
    assert base == "http://api.test/v2"
    get, put = tools
    assert get["input_schema"]["properties"]["id"]["type"] == "integer" and get["read_only"] and not put["read_only"]
    assert put["call"]["body"] and put["input_schema"]["properties"]["body"] == {"type": "object"}
    assert next(p for p in get["call"]["params"] if p["name"] == "tags")["explode"] is False  # Swagger 2 default: csv


def test_keyed_maps_become_rows():
    from linkiq.systems import tabulate
    cols, rows, _ = tabulate({"amount": 1.0, "base": "EUR", "start_date": "2025-01-02",
                              "rates": {"2025-01-02": {"USD": 1.03, "GBP": 0.83}, "2025-01-03": {"USD": 1.04, "GBP": 0.83}}})
    assert len(rows) == 2 and cols[:3] == ["date", "USD", "GBP"]
    assert rows[1] == {"date": "2025-01-03", "USD": 1.04, "GBP": 0.83, "amount": 1.0, "base": "EUR", "start_date": "2025-01-02"}
    assert len(tabulate({"base": "EUR", "rates": {"USD": 1.0, "GBP": 0.8}})[1]) == 1  # plain values stay one row
    assert tabulate({"u1": {"name": "a"}, "u2": {"name": "b"}})[1][0] == {"key": "u1", "name": "a"}
