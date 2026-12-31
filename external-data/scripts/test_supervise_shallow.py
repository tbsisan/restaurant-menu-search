"""Local-only supervision tests. No browser or live publisher."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

import supervise_shallow as pilot
from test_shallow_harvest import target
from test_menu_challenges import context


def test_cap_uses_jobs_and_resources():
    assert [pilot.target_cap(t, 8000, 40000) for t in [0, 59, 60, 120]] == [4,4,5,4]
    assert pilot.target_cap(60, 2000, 40000)==3
    assert pilot.target_cap(60, 1500, 40000)==0
    assert pilot.target_cap(0, 8000, 3900)==0


def test_observer_only_reads_owned_provider_tab():
    session = Mock()
    job = dict(profile_id='x',provider='ubereats',access=dict(headed=True))
    session.get.return_value.json.return_value={'tabs':[
        dict(url='https://example.ubereats.com.invalid/',tabId='unrelated'),
        dict(url='https://def.uber.com/',tabId='test')]}
    session.post.return_value.json.return_value={'result':dict(host='def.uber.com',prompt=True,text='private')}
    result=pilot.observer.sample(session, job)
    assert result['prompt'] and 'text' not in result
    session.post.assert_called_once()
    assert session.post.call_args.args[0]==pilot.access.HEADED+'/tabs/test/evaluate'
    assert session.post.call_args.kwargs['allow_redirects'] is False


def test_restart_excludes_finished_and_running_visits(tmp_path,monkeypatch):
    records=[dict(target(),canonical_id='dr-'+str(i)) for i in range(3)]
    manifest=tmp_path/'pickup.jsonl'
    manifest.write_text(''.join(json.dumps(t)+'\n' for t in records))
    state=pilot.core.default_state()
    path=tmp_path/'shallow/state.json'
    for i,t in enumerate(records[:2]):
        jid=str(i)
        folder=path.parent/'doordash'/t['canonical_id']/'attempts'/jid
        folder.mkdir(parents=True)
        ctx=context(path.parent)
        ctx.update(provider='doordash',target='doordash:'+t['canonical_id'])
        job=dict(job_id=jid,provider='doordash',target_key=ctx['target'],target_name=t['name'],
                 started_at=pilot.core.iso(),mode='pickup',profile_id='a',pid=9999,
                 done_file=str(folder/'result.json'),status='running')
        pilot.policy.started(state,job,ctx)
        pilot.access.journal(ctx,'egress_verified',verified=True)
        pilot.access.signal(ctx,'page_seen')
        state['jobs'][jid]=job
        if not i:
            pilot.atomic_json(folder/'result.json',dict(target=t,exit_code=0,status='complete',
                               finished_at=pilot.core.iso(),metrics={},unproductive=False))
    pilot.core.write_state(path,state)
    monkeypatch.setattr(pilot.core,'pid_alive',lambda pid:True)
    monkeypatch.setattr(pilot.observer,'inspect',lambda *args:None)
    monkeypatch.setattr(pilot.observer,'observe_resources',lambda root,stop:stop.wait(5))
    monkeypatch.setattr(pilot,'notify',Mock())
    monkeypatch.setattr(pilot,'target_cap',lambda *args:5)
    monkeypatch.setattr(pilot,'time',SimpleNamespace(time=lambda:100,monotonic=lambda:100,sleep=Mock(side_effect=InterruptedError)))
    dispatch=Mock()
    monkeypatch.setattr(pilot,'dispatch_one',dispatch)
    # First restart sees a worker still alive. One job per provider prevents a launch.
    with pytest.raises(InterruptedError):
        pilot.supervise(tmp_path)
    dispatch.assert_not_called()
    state=pilot.core.read_state(path)
    assert len(state['history'])==len(state['jobs'])==1
    pilot.atomic_json(Path(state['jobs']['1']['done_file']),dict(target=records[1],exit_code=0,
                      status='complete',finished_at=pilot.core.iso(),metrics={},unproductive=False))
    with pytest.raises(InterruptedError):
        pilot.supervise(tmp_path)
    dispatch.assert_called_once_with(tmp_path, [records[2]], 5, lookahead=False)
    dispatch.reset_mock()
    # Even a crash in the gap between spawning and recording the PID cannot cause a replay.
    (path.parent/'doordash/dr-2/attempts/orphan').mkdir(parents=True)
    monkeypatch.setattr(pilot.report,'main',Mock())
    assert pilot.supervise(tmp_path)==2
    dispatch.assert_not_called()
    assert 'Attempt folders' in (tmp_path/'result.json').read_text()


def test_changed_manifest_and_restart_limit(tmp_path,monkeypatch):
    path=tmp_path/'pickup.jsonl'
    path.write_text(json.dumps(target()))
    monkeypatch.setattr(pilot,'launch_once',Mock(return_value=1))
    monkeypatch.setattr(pilot,'notify',Mock())
    assert [pilot.supervise(tmp_path) for _ in range(4)]==[1,1,1,2]
    assert pilot.launch_once.call_count==3
    path.write_text(json.dumps(dict(target(),name='changed')))
    with pytest.raises(ValueError,match='roster changed'):
        pilot.supervise(tmp_path)


def test_alert_failure_is_preserved(tmp_path,monkeypatch):
    monkeypatch.setattr(pilot.subprocess,'run',Mock(side_effect=FileNotFoundError()))
    pilot.notify(tmp_path,'test')
    assert not json.loads((tmp_path/'alerts.jsonl').read_text())['accepted']
