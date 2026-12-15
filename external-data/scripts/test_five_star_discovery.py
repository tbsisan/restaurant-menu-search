import pytest

from google_maps_provider_session import d


TITLE = 'Burrito Express Delivery Menu - Southgate | Order Online'
BRANDS = [('fivestar.express', 'Five Star Food Express', 'ActiveMenus'),
          ('takeoutstar.com', 'TakeoutStar', 'TakeoutStar')]


@pytest.mark.parametrize('host,brand,provider', BRANDS)
@pytest.mark.parametrize('signed', [False, True])
def test_store_listing(host, brand, provider, signed):
    branch = f'https://www.{host}/order/restaurant/burrito-express-menu/83621'
    href = '/goto?url=signed' if signed else branch
    snap = (f'- link "{TITLE} {brand} https://www.{host} › order › restaurant" [e1]:\n'
            f'  - /url: {href}\n- button "About this result" [e2]')
    rows = d.organic_provider_observations(snap, 'Burrito Express', city='Southgate')
    assert [r['platform'] for r in rows] == [provider]
    assert rows[0]['target_url'] == ('' if signed else branch)
    assert d.organic_platforms(snap, 'Unrelated Grill', city='Southgate') == []


def test_chooser_preserves_two_brands_and_counts_each_once():
    links = [d.Link('ActiveMenus', 'e1', 'https://fivestar.express/glue/express/83621'),
             d.Link('Five Star Food Express', 'e2', '/goto?url=signed'),
             d.Link('Business website', 'e3', 'https://www.takeoutstar.com/order/restaurant/burrito-express-menu/83621'),
             d.Link('Takeout Star', 'e4', '/goto?url=other')]
    entry = {'id': '1', 'name': 'Burrito Express', 'city': 'Southgate'}
    record = d.record_from_provider_links(entry, links, 'Order pickup')
    assert record.platforms == ['ActiveMenus', 'TakeoutStar']
    assert not record.pos_identified


@pytest.mark.parametrize('host,brand,provider', BRANDS)
@pytest.mark.parametrize('signed', [False, True])
def test_brand_mention_is_not_an_ordering_result(host, brand, provider, signed):
    assert d.match_domain(f'https://{host}.example.com/', d.MARKETPLACE_DOMAINS) is None
    href = '/goto?url=signed' if signed else f'https://www.{host}/'
    snap = (f'- link "Southgate Burrito Express interview {brand} https://www.{host}" [e2]:\n'
            f'  - /url: {href}')
    assert d.organic_platforms(snap, 'Burrito Express', city='Southgate') == []
