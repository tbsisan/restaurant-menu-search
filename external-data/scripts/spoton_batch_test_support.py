"""Explicitly synthetic small catalogs built from the saved optionless source row."""
from copy import deepcopy
from urllib.parse import urlsplit

from spoton_test_support import Client, load, BREAD


class Menu:
    def __init__(self, count=3, *, overlap=False):
        bread = load('bread-basket.json')
        original = next(r for s in load('catalog.json') for r in s['menuItems'] or [] if r['menuItemLocationId'] == BREAD)
        self.catalog = []; self.details = {}; self.ids = []
        template = load('catalog.json')[0]
        for number in range(count):
            ident = BREAD if number == 0 else 'synthetic-location-' + str(number)
            item_id = bread['id'] if number == 0 else 'synthetic-item-' + str(number)
            name = bread['name'] if number == 0 else 'Synthetic optionless item ' + str(number)
            row = dict(deepcopy(original), id=item_id, menuItemLocationId=ident, name=name)
            self.details[ident] = dict(deepcopy(bread), id=item_id, menuItemLocationId=ident, name=name)
            self.ids.append(ident)
            section = 0 if number < 2 else 1
            while len(self.catalog) <= section:
                self.catalog.append(dict(deepcopy(template), id='synthetic-category-' + str(len(self.catalog)),
                    name='Synthetic category ' + str(len(self.catalog)), menuItems=[]))
            self.catalog[section]['menuItems'].append(row)
        if overlap and count:
            self.catalog.append(dict(deepcopy(template), id='synthetic-overlap', name='Synthetic overlap', menuItems=[deepcopy(self.catalog[0]['menuItems'][0])]))

    def change(self, ident, **fields):
        self.details[ident].update(fields)
        for section in self.catalog:
            for row in section['menuItems']:
                if row['menuItemLocationId'] == ident: row.update(fields)

    def remove(self, ident):
        for section in self.catalog: section['menuItems'] = [r for r in section['menuItems'] if r['menuItemLocationId'] != ident]


class BatchClient(Client):
    def __init__(self, menu=None):
        super().__init__(); self.menu = menu or Menu(); self.detail_ids = []
        self.options.append('2026-11-17T17:15:00-05:00')
        self.mutate = self.source

    def source(self, route, number, body):
        if route == 'catalog': return deepcopy(self.menu.catalog)
        if route == 'detail':
            ident = urlsplit(self.calls[-1][1]).path.rsplit('/', 1)[-1]
            self.detail_ids.append(ident)
            return deepcopy(self.menu.details[ident])
        return body
