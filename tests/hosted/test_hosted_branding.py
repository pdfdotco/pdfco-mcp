"""The consent page and server info carry the PDF.co name, icon and website."""

from pdfco.mcp.hosted.app import HOSTED_ICONS

from .flow import mcp_client, sign_in


async def test_consent_page_shows_pdfco_name_icon_and_link(serve, oauth):
    flow = {}
    async with serve() as http:
        await sign_in(http, oauth.add_user("alice", "101", "key-alice"), flow)
    page = flow["consent_page"].text
    assert 'href="https://pdf.co"' in page
    assert ">PDF.co</a>" in page
    assert f'src="{HOSTED_ICONS[0].src}"' in page
    assert "img-src https: data:" in page


async def test_server_info_names_pdfco(serve, oauth):
    async with serve() as http:
        jwt = await sign_in(http, oauth.add_user("alice", "101", "key-alice"))
        async with mcp_client(http, jwt) as client:
            info = client.server_info
    assert info.name == "PDF.co"
    assert info.website_url == "https://pdf.co"
    assert [icon.mime_type for icon in info.icons] == ["image/svg+xml", "image/png"]


def test_icons_are_the_packaged_svg_and_png():
    import base64

    svg, png = (base64.b64decode(icon.src.split(",", 1)[1]) for icon in HOSTED_ICONS)
    assert svg.startswith(b"<svg") and b"<script" not in svg
    assert png.startswith(b"\x89PNG")
