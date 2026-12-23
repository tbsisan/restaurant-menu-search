"""Regression coverage from the Westland and Inkster search results."""

from types import SimpleNamespace

import pytest

import google_provider_discovery as discovery


ENTRY = {
    'id': 'westland-baskin',
    'name': 'Baskin-Robbins',
    'street': '206 S Wayne Rd',
    'city': 'Westland',
    'source': 'foursquare',
}
URL = 'https://www.google.com/search?q=Baskin-Robbins+206+S+Wayne+Rd'
SNAPSHOT = '''
- main:
  - generic:
    - heading [level=2] [e1]:
      - strong [e2]: AI Overview
    - generic:
      - generic:
        - generic:
          - text: The
          - button "Baskin-Robbins" [e3]
          - text: location at
        - strong [e4]: 206 S Wayne Rd, Westland, MI
        - text: is
        - mark [e5]:
          - generic [e6]: "[Highlight start]"
          - strong [e7]: closed
          - generic [e8]: "[Highlight end]"
        - text: .
      - heading "Open Baskin-Robbins in Westland" [level=3] [e9]
      - list:
        - listitem:
          - strong [e10]: "Address:"
          - text: 34417 Ford Rd, Westland, MI 48185
  - generic:
    - heading "Baskin-Robbins" [level=2] [e11]
    - generic:
      - link "Address" [e12]
      - text: 34417 Ford Rd, Westland, MI 48185
    - button "Order pickup" [e13]
'''


def test_unmatched_panel_can_use_ai_overview_closure(monkeypatch, tmp_path):
    tab = SimpleNamespace(tab_id='tab', snapshot=lambda: (URL, SNAPSHOT))
    monkeypatch.setattr(discovery, 'resolve_restaurant', lambda *_: None)
    monkeypatch.setattr(discovery, 'SNAPSHOT_DIR', tmp_path)

    result = discovery.investigate(tab, ENTRY)

    assert result.result == 'permanently_closed'
    assert '206 S Wayne Rd, Westland, MI is closed.' in result.note
    assert '34417 Ford Rd' not in result.note
    assert not result.platforms
    assert discovery.read_snapshot(ENTRY['name'], ENTRY['city'], 'google-overview-closure') == (URL, SNAPSHOT)


@pytest.mark.parametrize('changes', [
    {'street': '34417 Ford Rd'},
    {'street': '206 N Wayne Rd'},
    {'street': 'Wayne Rd'},
    {'city': 'Wayne'},
    {'name': 'Different Restaurant'},
])
def test_ai_overview_closure_requires_matching_branch(changes):
    assert discovery.google_overview_closure({**ENTRY, **changes}, SNAPSHOT) is None


@pytest.mark.parametrize('snapshot', [
    SNAPSHOT.replace('AI Overview', 'Web results'),
    SNAPSHOT.replace('closed\n', 'closed until 11 AM\n'),
    SNAPSHOT.replace('closed\n', 'not closed\n'),
    SNAPSHOT.replace('closed\n', 'possibly closed\n'),
    SNAPSHOT.replace('text: .', 'text: ?'),
    SNAPSHOT.replace('text: is', 'text: is listed. Another location is'),
])
def test_ai_overview_closure_requires_direct_statement(snapshot):
    assert discovery.google_overview_closure(ENTRY, snapshot) is None


def test_ai_overview_closure_preserves_temporary_status():
    snapshot = SNAPSHOT.replace('closed\n', 'temporarily closed\n')
    result = discovery.google_overview_closure({**ENTRY, 'street': '206 South Wayne Road'}, snapshot)
    assert result is not None
    assert result.result == 'temporarily_closed'


INKSTER_ENTRY = {
    'id': 'captain-nemo-inkster',
    'name': "Captain Nemo's Submarine",
    'street': '364 Inkster Rd',
    'city': 'Inkster',
}
INKSTER_SNAPSHOT = '''
- main:
  - generic:
    - heading [level=2] [e1]:
      - strong [e2]: AI Overview
    - generic:
      - generic:
        - strong [e3]: Captain Nemo's Submarine
        - text: is
        - mark [e4]:
          - generic [e5]: "[Highlight start]"
          - text: no longer operating
          - generic [e6]: "[Highlight end]"
        - text: at
        - strong [e7]: 364 Inkster Rd, Inkster, MI 48141
        - text: . The former restaurant property has since seen other businesses come and go.
      - heading "Active Nearby Captain Nemo's Locations" [level=3] [e8]
'''


def test_ai_overview_can_say_no_longer_operating_before_branch_address():
    result = discovery.google_overview_closure(INKSTER_ENTRY, INKSTER_SNAPSHOT)

    assert result is not None
    assert result.result == 'permanently_closed'
    assert 'no longer operating at 364 Inkster Rd' in result.note
    assert discovery.google_overview_closure(
        {**INKSTER_ENTRY, 'city': 'Romulus', 'street': '12033 S Huron River Dr'},
        INKSTER_SNAPSHOT,
    ) is None


def test_ai_overview_can_say_no_longer_operating_after_branch_address():
    snapshot = SNAPSHOT.replace('strong [e7]: closed', 'text: no longer operating')
    result = discovery.google_overview_closure(ENTRY, snapshot)

    assert result is not None
    assert result.result == 'permanently_closed'


@pytest.mark.parametrize('wording', ['may no longer be operating', 'no longer operating today'])
def test_ai_overview_requires_unqualified_no_longer_operating_claim(wording):
    snapshot = INKSTER_SNAPSHOT.replace('no longer operating', wording)
    assert discovery.google_overview_closure(INKSTER_ENTRY, snapshot) is None
