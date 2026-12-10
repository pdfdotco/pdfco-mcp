"""Calls to the PDF.co API wait longer than the gateway's own limits."""

from pdfco.mcp.services.client import PDFCoClient


async def test_client_waits_longer_than_the_gateway():
    async with PDFCoClient(api_key="k-test") as client:
        timeout = client.timeout
    # The gateway answers a synchronous call with 408 at 35 s and the load
    # balancer closes idle connections at 80 s; the client must outlast both.
    assert timeout.read > 80
    assert timeout.write > 80
    assert timeout.connect == 10
