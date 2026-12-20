"""Shared detail planning contracts, independent of websites and receipt formats."""
import random
from unittest.mock import Mock

import pytest

from menu_detail_queue import capture_progress, resume_batch, plan_batch, sample_categories, sample_overlap_keys, poisson_count


def test_resumption_keeps_order_excludes_successes_and_defers_absent_items():
    selected = ['done', 'retry', 'gone', 'retry']
    view = resume_batch(selected, ['done', 'retry', 'new'], ['done', 'historical'])
    assert view['selected_keys'] == ['done', 'retry', 'gone']
    assert view['pending_keys'] == ['retry']
    assert view['deferred_keys'] == ['gone']
    assert (view['active_batch_items'], view['active_batch_pending']) == (2, 1)
    assert selected == ['done', 'retry', 'gone', 'retry']


def test_reappeared_key_waits_until_old_batch_retires():
    sample = Mock(return_value=['returned', 'new'])
    active = plan_batch(['returned', 'retry', 'new'], [], sample,
                        selected_keys=['returned', 'retry'], deferred_keys=['returned'])
    assert active['resumed'] and active['pending_keys'] == ['retry']
    sample.assert_not_called()
    next_batch = plan_batch(['returned', 'retry', 'new'], ['retry'], sample,
                            selected_keys=active['selected_keys'], deferred_keys=active['deferred_keys'])
    assert not next_batch['resumed']
    assert next_batch['pending_keys'] == ['returned', 'new']
    assert next_batch['deferred_keys'] == []
    assert next_batch['previous_deferred_keys'] == ['returned']
    sample.assert_called_once()


def test_pending_batch_never_invokes_replacement_sampler():
    sample = Mock(side_effect=AssertionError('Must not resample pending work'))
    view = plan_batch(['one', 'two', 'fresh'], ['one'], sample, selected_keys=['one', 'two'])
    assert view['resumed'] and view['pending_keys'] == ['two']
    sample.assert_not_called()


def test_new_batch_excludes_done_and_duplicate_keys_even_if_sampler_returns_them():
    view = plan_batch(['done', 'one', 'two'], ['done'], lambda: ['done', 'two', 'two', 'one'])
    assert view['selected_keys'] == ['two', 'one']
    assert view['pending_keys'] == ['two', 'one']


def test_sampled_foreign_keys_fail_without_modifying_inputs():
    selected = ['done']
    with pytest.raises(ValueError, match='outside the current inventory'):
        plan_batch(['done'], ['done'], lambda: ['foreign'], selected_keys=selected)
    assert selected == ['done']


def test_empty_draw_does_not_claim_full_completion():
    view = plan_batch(['pending'], [], lambda: [])
    assert not view['resumed'] and view['active_batch_items'] == 0
    assert not capture_progress(['pending'], [])['complete']
    assert not capture_progress([], [])['complete']


def test_progress_ignores_historical_failures_and_success_wins_over_old_failure():
    view = capture_progress(['done', 'failed', 'pending'], ['done', 'old-success'],
                            ['done', 'failed', 'old-failure'])
    assert view['successful_keys'] == ['done']
    assert view['failed_keys'] == ['failed']
    assert view['pending_keys'] == ['pending']
    assert (view['successful'], view['failed'], view['pending']) == (1, 1, 1)
    assert capture_progress(['done'], ['done'], ['done', 'old-failure'])['complete']


def test_dangling_deferred_keys_cannot_make_progress_negative():
    view = resume_batch(['item'], ['item'], [], ['not-selected', 'another'])
    assert view['active_batch_items'] == 1 and view['deferred_items'] == 0


def test_sampling_excludes_successes_and_deduplicates_overlapping_categories():
    groups = {'Main':['done','one','two','one'], 'Featured':['two'], 'Old':['done']}
    selected, categories = sample_categories(groups, ['done'], count=50, rng=random.Random(4))
    assert set(selected) == {'one','two'}
    assert len(selected) == 2 and categories == 2


def test_bounded_jitter_and_capping_hold_for_every_category():
    groups = {str(g):[f'{g}:{i}' for i in range(30)] for g in range(8)}
    selected, count = sample_categories(groups, count=5, jitter=3, rng=random.Random(5))
    assert count == 8
    assert all(2 <= sum(key.startswith(f'{g}:') for key in selected) <= 8 for g in range(8))
    selected, _ = sample_categories({'small':['a','b']}, count=50, jitter=2, rng=random.Random(5))
    assert set(selected) == {'a','b'}


def test_capped_poisson_allows_zero_and_large_means_have_bounded_work():
    class Draws:
        calls = 0
        def expovariate(self, rate):
            self.calls += 1
            return 2
    rng = Draws()
    assert poisson_count(rng, .1, cap=1000) == 0
    assert rng.calls == 1
    assert poisson_count(rng, 1e100, cap=3) == 3
    assert rng.calls == 4
    assert poisson_count(rng, 2, cap=0) == 0
    assert rng.calls == 4


def test_poisson_sampling_is_reproducible_and_has_expected_capped_distribution():
    groups = {'Main':[str(i) for i in range(20)]}
    assert sample_categories(groups, mean=1.5, rng=random.Random(19)) == sample_categories(
        groups, mean=1.5, rng=random.Random(19))
    rng = random.Random(17)
    counts = [len(sample_categories(groups, mean=1.5, rng=rng)[0]) for _ in range(4000)]
    assert 1.4 < sum(counts)/len(counts) < 1.6
    assert 700 < counts.count(0) < 1100


@pytest.mark.parametrize('policy', [
    {}, {'mean':1,'count':1}, {'mean':0}, {'mean':-1}, {'mean':float('nan')},
    {'mean':float('inf')}, {'mean':True}, {'count':0}, {'count':1.5},
    {'count':True}, {'count':1,'jitter':-1}, {'count':1,'jitter':.5},
])
def test_invalid_sampling_policy_fails_before_any_draw(policy):
    rng = Mock()
    with pytest.raises(ValueError):
        sample_categories({'Main':['one']}, rng=rng, **policy)
    assert not rng.mock_calls


@pytest.mark.parametrize('cap', [-1, 1.5, True])
def test_invalid_cap_cannot_start_an_unbounded_draw(cap):
    rng=Mock()
    with pytest.raises(ValueError):poisson_count(rng,1.5,cap)
    assert not rng.mock_calls


def test_fractional_sampling_scales_with_section_size_and_respects_max_per_section():
    groups = {
        'Small': [f's{i}' for i in range(4)],
        'Huge': [f'h{i}' for i in range(60)],
    }
    rng = random.Random(42)
    huge_counts = []
    for _ in range(50):
        chosen, sections = sample_categories(groups, fraction=0.25, max_per_section=8, rng=rng)
        assert sections == 2
        huge_drawn = sum(1 for k in chosen if k.startswith('h'))
        assert huge_drawn <= 8
        huge_counts.append(huge_drawn)
    # Uncapped mean for 60 * 0.25 = 15, so cap=8 should bind frequently while averaging near 8.
    assert max(huge_counts) == 8
    assert sum(huge_counts) / len(huge_counts) > 6.5

    # Invalid fraction / max_per_section fail before touching rng
    mock_rng = Mock()
    for bad in ({'fraction': 0}, {'fraction': 1.2}, {'fraction': True}, {'mean': 1, 'fraction': 0.25}, {'fraction': 0.25, 'max_per_section': 0}, {'fraction': 0.25, 'finish_tail': -1}):
        with pytest.raises(ValueError):
            sample_categories(groups, rng=mock_rng, **bad)
    assert not mock_rng.mock_calls


def test_finish_tail_absorbs_final_five_or_fewer_items_overriding_limits():
    # Pre-sample tail: 5 remaining items across two sections with tiny fraction and max_per_section=1
    groups = {'A': ['a1', 'a2', 'a3', 'done1'], 'B': ['b1', 'b2', 'done2']}
    chosen, sections = sample_categories(
        groups, ['done1', 'done2'], fraction=0.05, max_per_section=1, rng=random.Random(1)
    )
    assert set(chosen) == {'a1', 'a2', 'a3', 'b1', 'b2'} and sections == 2

    # Post-sample tail: 9 remaining with max_per_section=6 leaves 3 <= 5, so all 9 are absorbed
    big = {'Only': [f'i{i}' for i in range(9)]}
    chosen_all, _ = sample_categories(big, fraction=0.95, max_per_section=6, rng=random.Random(2))
    assert len(chosen_all) == 9

    # Explicit finish_tail=0 disables tail override
    chosen_capped, _ = sample_categories(big, fraction=0.95, max_per_section=6, finish_tail=0, rng=random.Random(2))
    assert len(chosen_capped) <= 6


def test_sample_overlap_keys_biases_toward_popular_sections_and_skips_empty_states():
    groups = {
        'Most Ordered': ['p1', 'p2', 'p3'],
        'Entrees': [f'e{i}' for i in range(20)],
    }
    done = set(groups['Most Ordered']) | set(groups['Entrees'])
    assert sample_overlap_keys(groups, done, 10, overlap_rate=0.0) == []
    assert sample_overlap_keys(groups, done, 0, overlap_rate=0.2) == []
    assert sample_overlap_keys(groups, set(), 10, overlap_rate=0.2) == []

    rng = random.Random(99)
    pop_hits = 0
    ent_hits = 0
    for _ in range(300):
        revisits = sample_overlap_keys(groups, done, batch_size=12, overlap_rate=0.2, rng=rng)
        assert set(revisits) <= done
        assert len(revisits) == len(set(revisits))
        pop_hits += sum(1 for k in revisits if k.startswith('p'))
        ent_hits += sum(1 for k in revisits if k.startswith('e'))
    # Popular items (3/23 = 13% of pool) should be revisited at >1.8x their unweighted share.
    assert (pop_hits / 3) > 1.8 * (ent_hits / 20)
