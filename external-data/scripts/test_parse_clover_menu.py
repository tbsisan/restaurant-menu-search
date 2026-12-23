"""Clover parser preserves evidence and remains compatible with saved DOM runs."""
import json
from pathlib import Path
import sys

import pytest

from clover_catalog import prepare_capture
import parse_clover_menu as parser
from scrape_clover_menu import save_capture
from test_clover_catalog import ROOT, SOURCE, tiny_snapshot


def source_capture(tmp_path):
    snapshot=tiny_snapshot()
    capture=prepare_capture(snapshot,SOURCE)
    path=tmp_path/'raw.json';save_capture(path,capture,snapshot)
    return path,capture


def invoke(monkeypatch,source,output):
    monkeypatch.setattr(sys,'argv',['parse_clover_menu.py',str(source),str(output)])
    parser.main()


def test_structured_cli_round_trip_verifies_artifact_and_preserves_options(tmp_path,monkeypatch):
    source,capture=source_capture(tmp_path);output=tmp_path/'parsed.json'
    invoke(monkeypatch,source,output)
    value=json.loads(output.read_text());item=value['menu_sections'][0]['items'][0]
    assert item['price']=='$4.49' and item['base_price']=='$0.00'
    assert item['ingredients_or_description']=='Original description'
    assert item['options'][0]['options'][1]['price_cents']==549
    assert value['source']['raw_artifact']==capture['raw_artifact']
    assert value['source']['fulfillment']=={'mode':'unknown','verified':False}


def test_damaged_payload_does_not_replace_previous_parser_output(tmp_path,monkeypatch):
    source,capture=source_capture(tmp_path);output=tmp_path/'parsed.json';output.write_text('previous')
    Path(capture['raw_artifact']['path']).write_text('{}')
    with pytest.raises(ValueError,match='hash mismatch'):invoke(monkeypatch,source,output)
    assert output.read_text()=='previous'


def test_tampered_capture_cannot_override_browser_loaded_prices(tmp_path,monkeypatch):
    source,capture=source_capture(tmp_path);output=tmp_path/'parsed.json'
    capture['catalog']['modifiers'][0]['price']=9999
    source.write_text(json.dumps(capture))
    with pytest.raises(ValueError,match='differs'):invoke(monkeypatch,source,output)
    assert not output.exists()


def test_parser_cannot_overwrite_its_raw_input(tmp_path,monkeypatch):
    source,_=source_capture(tmp_path);before=source.read_bytes()
    with pytest.raises(SystemExit):invoke(monkeypatch,source,source)
    assert source.read_bytes()==before


@pytest.mark.parametrize('name,count',[
    ('alex-kabob-house-clover-capture.json',119),('el-nacimiento-detroit-capture.json',334)])
def test_legacy_dom_capture_still_parses_without_a_structured_receipt(tmp_path,monkeypatch,name,count):
    source=ROOT/'external-data/menu-scraping/clover_spike'/name
    output=tmp_path/'parsed.json';invoke(monkeypatch,source,output)
    value=json.loads(output.read_text())
    assert sum(len(s['items']) for s in value['menu_sections'])==count
