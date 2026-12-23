"""Customer ordering routes seen in discovery. A signed result can hide the route."""
import ctypes
import ctypes.util
import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit


# A tenant subdomain can itself be the order URL. Common infrastructure hosts cannot.
TENANT = r'(?!(?:www|www\d+|api|cdn|static|support|help|docs|admin|dashboard|login|status|blog|assets|developer|demo|mail)\.)[a-z0-9-]+'
SLUG = r'[^/?#]+'
ID = r'[a-zA-Z0-9_-]+'
UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'


@dataclass(frozen=True)
class Storefront:
    name: str
    host: str
    path: str
    query_key: str = ''

    def matches(self, parts):
        return bool(re.fullmatch(self.path, parts.path.rstrip('/'), re.I)
                    and (not self.query_key or parse_qs(parts.query).get(self.query_key)))


# Full matches, including the host. Path expressions omit a final slash.
# Preserve branded channel identity on white labels (e.g. OrderingHere's GloriaFood-shaped URL).
ROUTES = (
    Storefront('RSM Online', TENANT+r'\.online-orders\.com', rf'/{SLUG}'),
    Storefront('Ressto', r'order\.ressto\.co', r'/[a-z0-9][a-z0-9-]*'),
    Storefront('Disoo', r'order\.disoo\.com', rf'/store/{UUID}'),
    Storefront('Clover', TENANT+r'\.cloveronline\.com', r'(?:/menu/all)?'),
    Storefront('Uber Eats', r'order\.store', rf'/store/{SLUG}/{ID}'),
    Storefront('NetWaiter', TENANT+r'\.netwaiter\.com', rf'/{SLUG}/order/placeorder'),
    Storefront('SnappyEats', r'snappyeats\.com', r'/order/menudetail\.aspx', 'restaurantID'),
    Storefront('Allset', r'allsetnow\.com', rf'/restaurant/{SLUG}'),
    Storefront('EatStreet', r'eatstreet\.com', rf'/{SLUG}/restaurants/{SLUG}'),
    Storefront('Black & Mobile', r'app\.blackandmobile\.com', rf'/marketplace/merchants/{ID}'),
    Storefront('Go Halal Food', r'gohalalfood\.com', rf'/restaurant/{SLUG}/{SLUG}/{SLUG}/{UUID}'),
    Storefront('SKIP', r'skipthedishes\.com', r'/(?!restaurants-|food-delivery|cities|restaurants$)[a-z0-9%]+(?:-[a-z0-9%]+)+'),
    Storefront('Cash App', r'cash\.app', rf'/\$[\w.-]+/l/{ID}/pickup'),
    Storefront('FromTheRestaurant', r'fromtherestaurant\.com', rf'/{SLUG}/menu/{SLUG}'),
    Storefront('Dinevate US', r'onlineorderforrestaurants\.com', rf'/restaurants/{ID}/online-order(?:/.*)?'),
    Storefront('SkyTab', r'olo\.shift4\.com', r'/[a-f\d]{32}'),
    Storefront('Blizzfull', TENANT+r'\.blizzfull\.com', r''),
    Storefront('KwickPOS', TENANT+r'\.kwickmenu\.com', r''),
    Storefront('Paytronix', TENANT+r'\.orderexperience\.net', rf'(?:/(?:locations|{ID}/menu))?'),
    Storefront('Craver', TENANT+r'\.craverapp\.com', r''),
    Storefront('FoodTec Solutions', TENANT+r'\.foodtecsolutions\.com', r'(?:/ordering(?:/home)?)?'),
    Storefront('Aloha Online Ordering', TENANT+r'\.alohaorderonline\.com', r'(?:/StartOrder\.aspx)?'),
    Storefront('TakeOut7', TENANT+r'\.takeout7\.com', r''),
    Storefront('Touchpoint', TENANT+r'\.touchpoint\.io', rf'/(?:home|map/locations/{ID}~[a-f0-9]+)'),
    Storefront('Per Diem', TENANT+r'\.order\.tryperdiem\.com', r''),
    Storefront('Thanx', r'order\.thanx\.com', rf'/{SLUG}'),
    Storefront('TapMango', r'order\.tapmango\.com', rf'/merchant/{UUID}/\d+'),
    Storefront('Incentivio', r'order\.incentivio\.com', rf'/c/{SLUG}(?:/locations/{SLUG})?'),
    Storefront('CAKE', r'orders\.cake\.net', r'/\d+'),
    Storefront('GloriaFood', r'(?:restaurantlogin|foodbooking)\.com', r'/ordering/restaurant/menu', 'restaurant_uid'),
    Storefront('GloriaFood', r'foodbooking\.com', rf'/api/fb/{ID}'),
    Storefront('OrderingHere', r'24onlinetogo\.com', r'/ordering/restaurant/menu', 'restaurant_uid'),
    Storefront('RestaurantDirect', r'direct\.restaurant', r'/\d+'),
    Storefront('SpotHopper', r'tmt\.spotapps\.co', r'/ordering-menu', 'spot_id'),
)

MARKETPLACES = {'Allset', 'EatStreet', 'Black & Mobile', 'Go Halal Food', 'SKIP', 'Uber Eats'}
PROVIDER_FAMILIES = {'Caviar': 'DoorDash', 'Postmates': 'Uber Eats', 'Seamless': 'Grubhub',
                     'Grubhub Direct': 'Grubhub', 'Five Star Food Express': 'ActiveMenus',
                     'Five Star Express': 'ActiveMenus', 'TakeoutStar': 'ActiveMenus', 'Takeout Star': 'ActiveMenus'}
ROUTE_PROVIDERS = {rule.name for rule in ROUTES}
CUSTOM_PROVIDERS = {'Wix', 'Owner', 'Dinevate US', 'Zay-OS', 'GloriaFood', 'Appfront', 'Square', 'Olo', 'Menufy', 'Toast'}


# The matched pickup chooser explicitly identifies the provider via its label.
# A bare provider host elsewhere (e.g. a payment or support link) carries less evidence.
CHOOSER_HOSTS = {
    'online-orders.com': 'RSM Online',
    'disoo.com': 'Disoo',
    'ordering.app': 'Ordering.app',
    'alohaorderonline.com': 'Aloha Online Ordering', 'cake.net': 'CAKE',
    'cash.app': 'Cash App', 'cloveronline.com': 'Clover', 'foodtecsolutions.com': 'FoodTec Solutions',
    'heartland.us': 'Heartland Restaurant', 'incentivio.com': 'Incentivio', 'netwaiter.com': 'NetWaiter',
    'orderinghere.com': 'OrderingHere', '24onlinetogo.com': 'OrderingHere', 'restaurantlogin.com': 'GloriaFood',
    'snappyeats.com': 'SnappyEats', 'takeout7.com': 'TakeOut7', 'tapmango.com': 'TapMango',
    'thanx.com': 'Thanx', 'touchpoint.io': 'Touchpoint', 'tryperdiem.com': 'Per Diem',
}


@lru_cache(maxsize=1)
def _public_suffix_lookup():
    """Use the fleet OS's offline Public Suffix List, including private hosting suffixes."""
    lib = ctypes.CDLL(ctypes.util.find_library('psl') or 'libpsl.so.5')
    lib.psl_builtin.restype = ctypes.c_void_p
    lib.psl_registrable_domain.argtypes = (ctypes.c_void_p, ctypes.c_char_p)
    lib.psl_registrable_domain.restype = ctypes.c_char_p
    return lib.psl_registrable_domain, lib.psl_builtin()


@lru_cache(maxsize=4096)
def provider_key(label):
    """Group domain labels for counting. Keep checkout URLs and Google's source labels intact."""
    if not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+\.?(?::(?:80|443))?', label, re.I | re.ASCII):
        return label
    host = label.lower().split(':')[0].rstrip('.')
    root = host
    if host.count('.') > 1:
        lookup, suffixes = _public_suffix_lookup()
        root = (lookup(suffixes, host.encode('ascii')) or host.encode('ascii')).decode('ascii')
    return CHOOSER_HOSTS.get(host) or CHOOSER_HOSTS.get(root) or root


@lru_cache(maxsize=2048)
def host_rules(host):
    return tuple(rule for rule in ROUTES if re.fullmatch(rule.host, host))


def storefront(url, *, host_hint=False):
    """A hint permits branch verification but cannot confirm a hidden checkout path."""
    if not url:
        return ''
    try:
        p = urlsplit(url)
        if p.scheme not in ('http', 'https') or p.username or p.password or p.port not in (None, 80, 443):
            return ''
        host = (p.hostname or '').removeprefix('www.')
    except ValueError:
        return ''
    for rule in host_rules(host):
        if host_hint or rule.matches(p):
            if rule.name == 'SpotHopper' and not host_hint and parse_qs(p.query).get('destination') != ['order']:
                return ''
            return rule.name
    return ''
