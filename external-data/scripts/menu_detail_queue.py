"""Pure queue planning for validated item keys; no browser, receipts or file I/O."""
from __future__ import annotations

import math
import random


def capture_progress(visible_keys, successful_keys, failed_keys=()):
    """Report only the current selection; old receipts cannot skew completeness."""
    visible = set(visible_keys)
    successful = visible & set(successful_keys)
    failed = (visible & set(failed_keys)) - successful
    pending = visible - successful - failed
    return {
        'selected_items': len(visible), 'successful': len(successful),
        'failed': len(failed), 'pending': len(pending),
        'successful_keys': sorted(successful), 'failed_keys': sorted(failed),
        'pending_keys': sorted(pending),
        'complete': bool(visible) and not failed and not pending,
    }


def resume_batch(selected_keys, visible_keys, successful_keys, deferred_keys=()):
    """Keep committed order, deferring absent keys and retrying every non-success.

    Deferral lasts for this batch even if a key reappears before it finishes.
    Historical receipts are never modified. Failed receipts remain pending.
    """
    selected = list(dict.fromkeys(selected_keys))
    selected_set = set(selected)
    deferred = (set(deferred_keys) | (selected_set - set(visible_keys))) & selected_set
    successful = set(successful_keys)
    pending = [key for key in selected if key not in deferred and key not in successful]
    return {
        'selected_keys': selected, 'deferred_keys': sorted(deferred),
        'pending_keys': pending, 'active_batch_items': len(selected_set - deferred),
        'active_batch_pending': len(pending), 'deferred_items': len(deferred),
    }


def plan_batch(visible_keys, successful_keys, sample, *, selected_keys=(), deferred_keys=()):
    """Resume outstanding work; invoke the sampler only when the batch retires.

    Adapters call this only after complete discovery and persist the returned
    selection before requesting details. They own batch IDs/history/seed fields.
    """
    visible = set(visible_keys)
    successful = set(successful_keys)
    previous = resume_batch(selected_keys, visible, successful, deferred_keys)
    if previous['pending_keys']:
        return {**previous, 'resumed': True, 'previous_deferred_keys': previous['deferred_keys']}
    selected = list(dict.fromkeys(sample()))
    if not set(selected) <= visible:
        raise ValueError('Detail batch selected keys outside the current inventory')
    selected = [key for key in selected if key not in successful]
    return {**resume_batch(selected, visible, successful), 'resumed': False,
            'previous_deferred_keys': previous['deferred_keys']}


def poisson_count(rng, mean, cap=None):
    """Poisson draw; capped draws use bounded work even for very large means."""
    if isinstance(mean, bool) or not math.isfinite(mean) or mean <= 0:
        raise ValueError('mean must be positive and finite')
    if cap is not None:
        if type(cap) is not int or cap < 0:
            raise ValueError('cap must be a non-negative integer')
        elapsed = 0.0
        count = 0
        while count < cap:
            elapsed += rng.expovariate(1.0)
            if elapsed > mean:
                break
            count += 1
        return count
    # Preserve the existing uncapped small-mean helper's random-draw contract.
    if mean > 700:
        raise ValueError('A cap is required for large Poisson means')
    threshold = math.exp(-mean)
    product = 1.0
    count = 0
    while product > threshold:
        count += 1
        product *= rng.random()
    return count - 1


DEFAULT_FINISH_TAIL = 5


def sample_categories(
    categories,
    successful_keys=(),
    *,
    mean=None,
    count=None,
    fraction=None,
    max_per_section=None,
    jitter=0,
    finish_tail=None,
    rng=None,
):
    """Sample eligible keys per category, then deduplicate overlapping memberships.

    Category order is supplied by the adapter. Select exactly one of:
    - ``mean``: capped Poisson mean per section (zero draws allowed)
    - ``count``: positive count +/- ``jitter`` (minimum one)
    - ``fraction``: proportional Poisson mean ``len(section_items) * fraction``
      (in ``(0, 1]``) so small and large sections finish in ~``1 / fraction`` runs

    Optional ``max_per_section`` caps drawn items per section (useful with
    ``fraction`` on very large sections). ``finish_tail`` defaults to ``5``
    for ``fraction`` mode (and ``0`` for legacy ``mean``/``count`` callers
    unless explicitly supplied): when ``<= finish_tail`` unsampled items remain
    across the menu—either before sampling or left over after sampling—those
    final tail items are absorbed into the batch, overriding other per-section
    limits so a near-done menu finishes cleanly instead of spawning a tiny
    straggler pass. Adapters retain responsibility for final fetch/menu ordering.
    """
    modes = sum(v is not None for v in (mean, count, fraction))
    if modes != 1:
        raise ValueError('Choose exactly one of sampling mean, count, or fraction')
    if mean is not None and (isinstance(mean, bool) or not math.isfinite(mean) or mean <= 0):
        raise ValueError('mean must be positive and finite')
    if count is not None and (type(count) is not int or count <= 0):
        raise ValueError('count must be a positive integer')
    if fraction is not None and (isinstance(fraction, bool) or not math.isfinite(fraction) or not (0 < fraction <= 1.0)):
        raise ValueError('fraction must be in (0, 1]')
    if max_per_section is not None and (type(max_per_section) is not int or max_per_section <= 0):
        raise ValueError('max_per_section must be a positive integer')
    if type(jitter) is not int or jitter < 0:
        raise ValueError('jitter must be a non-negative integer')
    if finish_tail is not None and (type(finish_tail) is not int or finish_tail < 0):
        raise ValueError('finish_tail must be a non-negative integer')
    eff_tail = DEFAULT_FINISH_TAIL if (finish_tail is None and fraction is not None) else (finish_tail or 0)
    rng = rng if rng is not None else random.Random()
    successful = set(successful_keys)
    all_remaining = []
    per_section = []
    for keys in categories.values():
        unique_keys = list(dict.fromkeys(keys))
        candidates = [key for key in unique_keys if key not in successful]
        if not candidates:
            continue
        per_section.append((unique_keys, candidates))
        all_remaining.extend(candidates)
    all_remaining = list(dict.fromkeys(all_remaining))
    section_count = len(per_section)
    if not all_remaining:
        return [], 0
    if eff_tail > 0 and len(all_remaining) <= eff_tail:
        return all_remaining, section_count
    selected = []
    for unique_keys, candidates in per_section:
        cap = len(candidates) if max_per_section is None else min(len(candidates), max_per_section)
        if mean is not None:
            amount = poisson_count(rng, mean, cap)
        elif fraction is not None:
            amount = poisson_count(rng, len(unique_keys) * fraction, cap)
        else:
            amount = min(rng.randint(max(1, count - jitter), count + jitter), cap)
        selected.extend(rng.sample(candidates, amount))
    deduped = list(dict.fromkeys(selected))
    if eff_tail > 0:
        selected_set = set(deduped)
        leftover = [key for key in all_remaining if key not in selected_set]
        if 0 < len(leftover) <= eff_tail:
            deduped.extend(leftover)
    return deduped, section_count


DEFAULT_OVERLAP_PRIORITY_SECTIONS = (
    'most ordered',
    'popular',
    'featured',
    'best seller',
    'bestseller',
)


def sample_overlap_keys(
    categories,
    successful_keys,
    batch_size,
    *,
    overlap_rate=0.0,
    priority_sections=DEFAULT_OVERLAP_PRIORITY_SECTIONS,
    priority_weight=2.5,
    rng=None,
):
    """Sample a small set of already-captured keys to revisit alongside a new batch.

    Eliminates sharp disjoint batch boundaries between independent browser sessions
    by revisiting a Poisson-drawn fraction (``batch_size * overlap_rate``) of
    already-captured items, biased slightly toward popular/featured sections.
    Never modifies ``successful_keys`` or completion proofs; returns ``[]`` when
    ``batch_size <= 0``, ``overlap_rate == 0``, or nothing was previously captured.
    """
    if isinstance(overlap_rate, bool) or not math.isfinite(overlap_rate) or not (0.0 <= overlap_rate <= 1.0):
        raise ValueError('overlap_rate must be in [0, 1]')
    if isinstance(batch_size, bool) or type(batch_size) is not int or batch_size < 0:
        raise ValueError('batch_size must be a non-negative integer')
    if overlap_rate == 0.0 or batch_size == 0 or not successful_keys:
        return []
    rng = rng if rng is not None else random.Random()
    successful = set(successful_keys)
    weights = {}
    for section, keys in categories.items():
        sec_low = str(section or '').casefold()
        is_priority = any(token in sec_low for token in priority_sections)
        w = float(priority_weight) if is_priority else 1.0
        for key in keys:
            if key in successful:
                if key not in weights or w > weights[key]:
                    weights[key] = w
    if not weights:
        return []
    target = poisson_count(rng, batch_size * overlap_rate, cap=len(weights))
    if target <= 0:
        return []
    # Weighted sampling without replacement (deterministic given rng)
    pool = list(weights.items())
    chosen = []
    for _ in range(target):
        total = sum(w for _, w in pool)
        pick = rng.uniform(0.0, total)
        acc = 0.0
        chosen_idx = len(pool) - 1
        for idx, (_, w) in enumerate(pool):
            acc += w
            if pick <= acc:
                chosen_idx = idx
                break
        key, _ = pool.pop(chosen_idx)
        chosen.append(key)
    return chosen
