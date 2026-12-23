"""Compare the source parser with actual DOM/geometry on local fixtures only."""
import json

import pytest

from beyondmenu_catalog import CatalogNotReady, RENDERED_CATALOG_JS, parse_catalog, validate_rendered
from test_beyondmenu_catalog import HTML, URL
from test_beyondmenu_camoufox_rest_browser import browser, page


def test_source_catalog_matches_rendered_fixture_and_hidden_geometry(page):
    client,tab=page
    html=HTML.replace('MI 48192</span>', 'MI 48192</span><div>Delivery Info Fee $6.98</div>')
    client.evaluate(tab,'document.documentElement.innerHTML = '+json.dumps(html))
    rendered=client.evaluate(tab,RENDERED_CATALOG_JS)
    # about:blank cannot acquire a foreign origin. Identity binding itself is
    # tested separately; this local replay verifies the JS fields and geometry.
    assert rendered['restaurant']['url']=='about:blank'
    assert rendered['restaurant']['address']=='430 Eureka Rd, Wyandotte, MI 48192'
    rendered['restaurant']['url']=URL
    capture=validate_rendered(parse_catalog(HTML,URL,URL),rendered,URL)
    assert [i['is_displayed'] for i in capture['result']]==[True,False]
    assert capture['result'][0]['description']=='Each & fresh'
    assert capture['inventory']['item_count']==2
    client.evaluate(tab,'document.querySelector(".menu-item-link-wrapper").remove()')
    rendered=client.evaluate(tab,RENDERED_CATALOG_JS);rendered['restaurant']['url']=URL
    with pytest.raises(CatalogNotReady,match='membership'):
        validate_rendered(parse_catalog(HTML,URL,URL),rendered,URL)
