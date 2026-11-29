"""Durable retry boundaries and configurable pacing without browser/network I/O."""
import copy
import random
from unittest.mock import Mock

import pytest

import menu_capture_control as control


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(control.time,'sleep',lambda _:None)


def failed(*, recovery=False, retryable=True):
    return {'outcome':'failure','kind':'provider_error','retryable':retryable,'recovery_required':recovery}


def test_retry_is_checkpointed_before_restore_and_backoff(monkeypatch):
    events=[];saved=[];values=iter([failed(recovery=True),{'outcome':'success'}])
    monkeypatch.setattr(control.time,'sleep',lambda seconds:events.append(('sleep',seconds)))
    def attempt():
        events.append('attempt');return next(values)
    def checkpoint(value,attempts):
        events.append('save');saved.append(attempts)
    def recover(diagnostic):
        assert saved[-1][-1]['recovery']=='pending'
        assert saved[-1][-1]['retry_delay_s']==1
        events.append('restore');return True
    result=control.run_capture(attempt,lambda value:value,checkpoint,recover=recover,
                               pacing=control.Pacing({'retry':1}))
    assert result.stop_reason=='success'
    assert events.index('save')<events.index('restore')<events.index(('sleep',1))
    assert events.count('attempt')==2
    assert result.attempts[0]['recovery']=='restored'
    assert saved[0][0]['recovery']=='pending'  # Earlier snapshots are independent.
    assert result.attempts[1]['attempt']==2 and result.attempts[1]['max_attempts']==2


def test_transient_server_failure_retries_without_browser_recovery():
    attempt=Mock(side_effect=[failed(),{'outcome':'success'}]);recover=Mock()
    result=control.run_capture(attempt,lambda value:value,Mock(),recover=recover)
    assert result.stop_reason=='success' and attempt.call_count==2
    recover.assert_not_called()


@pytest.mark.parametrize('retryable,limit,expected',[(False,3,'not_retryable'),(True,2,'attempt_limit')])
def test_terminal_errors_and_attempt_budget_are_bounded(retryable,limit,expected):
    attempt=Mock(return_value=failed(retryable=retryable));save=Mock();recover=Mock()
    result=control.run_capture(attempt,lambda value:value,save,max_attempts=limit,recover=recover)
    assert result.stop_reason==expected
    assert attempt.call_count==(limit if retryable else 1)
    assert not result.attempts[-1]['retry_planned']
    recover.assert_not_called()


def test_checkpoint_failure_prevents_recovery_sleep_and_another_request(monkeypatch):
    sleep=Mock();monkeypatch.setattr(control.time,'sleep',sleep)
    attempt=Mock(return_value=failed(recovery=True));recover=Mock()
    with pytest.raises(OSError,match='disk full'):
        control.run_capture(attempt,lambda value:value,Mock(side_effect=OSError('disk full')),recover=recover)
    assert attempt.call_count==1
    recover.assert_not_called();sleep.assert_not_called()


@pytest.mark.parametrize('result',[False,None,'unverified'])
def test_failed_or_unverified_recovery_stops_after_the_saved_attempt(result):
    saved=[];attempt=Mock(return_value=failed(recovery=True))
    result=control.run_capture(attempt,lambda value:value,lambda value,attempts:saved.append(attempts),
                               recover=lambda diagnostic:result)
    assert result.stop_reason=='recovery_failed' and attempt.call_count==1
    assert saved[-1][-1]['recovery']=='failed'


def test_recovery_error_is_recorded_and_propagates():
    saved=[]
    with pytest.raises(RuntimeError,match='wrong mode'):
        control.run_capture(lambda:failed(recovery=True),lambda value:value,
                            lambda value,attempts:saved.append(attempts),
                            recover=Mock(side_effect=RuntimeError('wrong mode')))
    assert saved[-1][-1]['recovery']=='failed'
    assert saved[-1][-1]['recovery_error_type']=='RuntimeError'


def test_interrupt_during_recovery_keeps_the_attempt_and_pending_recovery():
    saved=[];attempt=Mock(return_value=failed(recovery=True))
    with pytest.raises(KeyboardInterrupt):
        control.run_capture(attempt,lambda value:value,lambda value,attempts:saved.append(attempts),
                            recover=Mock(side_effect=KeyboardInterrupt))
    assert attempt.call_count==1
    assert saved[-1][-1]['recovery']=='pending'


def test_interrupt_during_backoff_never_starts_another_request(monkeypatch):
    saved=[];attempt=Mock(return_value=failed())
    monkeypatch.setattr(control.time,'sleep',Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        control.run_capture(attempt,lambda value:value,lambda value,attempts:saved.append(attempts),
                            pacing=control.Pacing({'retry':1}))
    assert attempt.call_count==1 and saved[-1][-1]['retry_delay_s']==1


def test_broken_custom_delay_sampler_cannot_lose_the_completed_attempt():
    saved=[]
    pacing=control.Pacing({'retry':Mock(side_effect=ValueError('bad delay'))})
    with pytest.raises(ValueError,match='bad delay'):
        control.run_capture(lambda:failed(),lambda value:value,lambda value,attempts:saved.append(attempts),pacing=pacing)
    assert len(saved)==1 and saved[0][0]['attempt']==1


def test_provider_diagnostics_are_not_mutated_and_timing_is_recorded(monkeypatch):
    value={'outcome':'success','provider_field':{'mode':'pickup'}};before=copy.deepcopy(value)
    times=iter([10.,10.125]);monkeypatch.setattr(control.time,'monotonic',lambda:next(times))
    result=control.run_capture(lambda:value,lambda value:value,Mock())
    assert value==before
    assert result.attempts[0]['elapsed_ms']==125
    assert result.attempts[0]['provider_field']=={'mode':'pickup'}


def test_named_pacing_ranges_fixed_delays_and_samplers_are_configurable(monkeypatch):
    sleeps=[];monkeypatch.setattr(control.time,'sleep',sleeps.append)
    pacing=control.Pacing({'request':(.4,1.1),'retry':2,'custom':lambda:.125,'fast':0},rng=random.Random(2))
    assert .4<=pacing.pause('request')<=1.1
    assert pacing.pause('retry')==2 and pacing.pause('custom')==.125 and pacing.pause('fast')==0
    assert len(sleeps)==3 and pacing.total_slept==sum(sleeps)


@pytest.mark.parametrize('spec',[-1,float('nan'),float('inf'),True,(2,1),(0,),(-1,2),lambda:-1])
def test_invalid_delays_never_sleep(spec,monkeypatch):
    sleep=Mock();monkeypatch.setattr(control.time,'sleep',sleep)
    with pytest.raises(ValueError):control.Pacing({'bad':spec}).pause('bad')
    sleep.assert_not_called()


@pytest.mark.parametrize('limit',[0,-1,True,1.5])
def test_invalid_attempt_limits_fail_before_the_first_request(limit):
    attempt=Mock()
    with pytest.raises(ValueError):control.run_capture(attempt,Mock(),Mock(),max_attempts=limit)
    attempt.assert_not_called()
