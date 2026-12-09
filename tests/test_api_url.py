"""Which PDF.co API the tools call: `PDFCO_MCP_API_URL`, else api.pdf.co."""


async def test_stdio_calls_api_pdf_co_by_default(api, call, monkeypatch):
    monkeypatch.delenv("PDFCO_MCP_API_URL", raising=False)
    await call("pdf_info_reader", url="https://f/a.pdf", api_key="k-test")
    assert str(api.last.url).startswith("https://api.pdf.co/v1/pdf/info")


async def test_stdio_calls_the_configured_api(api, call, monkeypatch):
    monkeypatch.setenv("PDFCO_MCP_API_URL", "http://localhost:8080/")
    await call("pdf_info_reader", url="https://f/a.pdf", api_key="k-test")
    assert str(api.last.url).startswith("http://localhost:8080/v1/pdf/info")
