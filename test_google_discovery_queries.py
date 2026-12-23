import google_provider_discovery as discovery


def test_maps_provider_discovery_uses_order_after_each_location_form(monkeypatch):
    entry = {'source': 'google_maps', 'name': 'Burrito Express',
             'street': '19288 Eureka Rd', 'city': 'Southgate'}
    queries = []

    def search(_tab, query, **_options):
        queries.append(query)
        return 'https://www.google.com/search', ''

    monkeypatch.setattr(discovery, 'search_google', search)
    monkeypatch.setattr(discovery, 'pause', lambda *_: None)
    assert discovery.resolve_restaurant(object(), entry) is None
    assert queries == ['Burrito Express order', 'Burrito Express Southgate MI order',
                       'Burrito Express 19288 Eureka Rd Southgate MI order']


def test_full_address_search_retry_uses_an_unquoted_restaurant_name(monkeypatch):
    entry = {'name': 'Germania Hall', 'street': '23156 King Rd', 'city': 'Brownstown Township'}
    queries = []

    def search(_tab, query, **_options):
        queries.append(query)
        return 'https://www.google.com/search', ''

    monkeypatch.setattr(discovery, 'search_google', search)
    monkeypatch.setattr(discovery, 'pause', lambda *_: None)

    assert discovery.resolve_restaurant(object(), entry) is None
    assert queries == [
        'Germania Hall',
        'Germania Hall Brownstown Township MI',
        'Germania Hall 23156 King Rd Brownstown Township MI',
    ]
