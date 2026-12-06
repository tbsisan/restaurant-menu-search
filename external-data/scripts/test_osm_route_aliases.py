from collections import defaultdict
import xml.etree.ElementTree as ET

from compare_overture_osm import CONFIRMED, screen_branch
from osm_route_aliases import attach_route_evidence, collect_way, route_number


def test_numbered_route_requires_a_local_segment_with_that_name_and_route():
    coords = {'a':(42.2, -83.2), 'b':(42.2, -83.19), 'c':(42.3, -83.2), 'd':(42.3, -83.19)}
    ways = defaultdict(list)
    for way, a, b, name, ref in [('12','a','b','Michigan Avenue','US 12'), ('31','c','d','Elm Street','US 12')]:
        element = ET.fromstring(f'<way id="{way}"><nd ref="{a}"/><nd ref="{b}"/></way>')
        collect_way(ways, element, {'highway':'primary','name':name,'ref':ref}, coords)
    poi = dict(name='Plum Bistro', names=['Plum Bistro'], food=True, lat=42.2001, lon=-83.195,
               street='700 Michigan Ave', city='Dearborn', websites=[])
    source = dict(name='Plum Bistro', street='700 US-12', city='Dearborn')
    # The closest point is the middle of the segment. Both endpoints are >100 m away.
    attach_route_evidence([poi], ways)
    reason, _, evidence = screen_branch(source, [(5, poi)])
    assert reason == 'near_numbered_route_match'
    assert evidence['route_evidence'] == {'osm_way':'12','route':'US-12','street':'Michigan Avenue','distance_m':11.1}
    numbered_osm = {**poi, 'street':'700 U.S. Highway 12'}
    attach_route_evidence([numbered_osm], ways)
    assert screen_branch({**source,'street':'700 Michigan Avenue'}, [(5, numbered_osm)])[0] == reason
    for street in ('700 Elm Street', '700 M-12', '701 Michigan Ave', '700 Michigan Road'):
        assert screen_branch({**source,'street':street}, [(5, numbered_osm)])[0] not in CONFIRMED
    assert screen_branch({**source,'street':'700 M-12'}, [(5, poi)])[0] not in CONFIRMED
    assert screen_branch(source, [(5, {**poi,'route_aliases':[]})])[0] not in CONFIRMED
    assert screen_branch(source, [(26, poi)])[0] not in CONFIRMED
    assert route_number('US 24 Connector') == '' and route_number('MI 85') == 'M-85'
