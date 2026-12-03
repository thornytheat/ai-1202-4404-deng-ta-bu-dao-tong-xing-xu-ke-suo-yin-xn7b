from collections import Counter
from math import isfinite

from .contracts import AccessWindowsDecision, AccessWindowsLine


def ordered(entrance_candidates, penalty):
    return sorted(entrance_candidates, key=lambda item: (*penalty(item), -item.match.relevance, item.entrance_ref))


def allocate(entrance_candidates, limit, amount, reason):
    remaining = amount
    accepted = []
    for entrance_candidate in entrance_candidates:
        allocated = min(remaining, entrance_candidate.entry.places_left)
        if allocated > 0:
            accepted.append(AccessWindowsLine(entrance_candidate, allocated, reason))
            remaining -= allocated
        if remaining == 0 or len(accepted) == limit:
            break
    return tuple(accepted), remaining


def placed(route_records, limit, quantity, why):
    return tuple(AccessWindowsLine(item, quantity, why) for item in route_records[:limit])


def diversify(route_records, limit, per_group, attribute, penalty):
    remaining = list(route_records)
    used = Counter()
    pass_issued = []
    while remaining and len(pass_issued) < limit:
        valid = [item for item in remaining if used[getattr(item.entry, attribute)] < per_group]
        if not valid:
            break
        choice = min(valid, key=lambda c: (*penalty(c, used[getattr(c.entry, attribute)]),
                                           -c.match.relevance, c.entrance_ref))
        used[getattr(choice.entry, attribute)] += 1
        remaining.remove(choice)
        pass_issued.append(choice)
    return pass_issued, dict(used)


def plan(entrance_candidates, view, settings):
    if not entrance_candidates:
        return AccessWindowsDecision(reasons={'no_candidates': 1})
    return decide(entrance_candidates, view, settings)


def wind_block_code(item, settings):
    """Return a typed wind rejection code, or None when the wind rule passes."""
    if 'sheltered' in item.entry.inspection_markers:
        return None
    feature = item.feature
    review = feature.review or {}
    if review.get('scope_hold') or review.get('local_hold'):
        status = review.get('status')
        if status == 'split_on_stop_line':
            return 'wind_boundary_conflict'
        if status == 'near_stop_line':
            return 'wind_boundary_margin'
        return 'wind_retest_required'
    if not isfinite(feature.value):
        return 'invalid_wind_feature'
    if feature.value >= settings['gust_limit']:
        return 'gust_limit_exceeded'
    return None


def screening_record(item, view, settings, code):
    review = item.feature.review or {}
    return {
        'identifier': item.entrance_ref,
        'wind_value_kmh': item.feature.value,
        'corrected_value_kmh': item.feature.corrected_value if item.feature.corrected_value is not None else item.feature.value,
        'conservative_value_kmh': (item.feature.correction or {}).get('conservative_value_kmh'),
        'wind_status': review.get('status'),
        'source_keys': sorted({
            reading['source_key'] for reading in (item.feature.correction or {}).get('readings', ())
        }) or [source for source, _sample in item.feature.observations],
        'sheltered': 'sheltered' in item.entry.inspection_markers,
        'seconds_until_close': item.entry.entry_until - view.at,
        'disposition': code or 'eligible',
        'reason': code,
    }


def decide(entrance_candidates, view, settings):
    admitted = []
    rejection_counts = Counter()
    screening = []
    for item in entrance_candidates:
        wind_code = wind_block_code(item, settings)
        time_code = None
        if item.entry.entry_until - view.at < settings['minimum_visit']:
            time_code = 'minimum_visit_remaining'
        code = wind_code or time_code
        screening.append(screening_record(item, view, settings, code))
        if code is None:
            admitted.append(item)
        else:
            rejection_counts[code] += 1

    itinerary = ordered(admitted, lambda item: (item.feature.value, -(item.entry.entry_until - view.at)))
    leaves = placed(itinerary, view.limit, view.demand.amount, 'coastal_window_available')
    details = {
        'screening': sorted(screening, key=lambda row: row['identifier']),
        'rejection_reasons': dict(sorted(rejection_counts.items())),
    }
    return AccessWindowsDecision(
        leaves, 'entrances_open' if leaves else 'entry_suspended',
        reasons={'wind_or_limited_time': len(entrance_candidates) - len(admitted)},
        details=details,
    )


def explain(plan, entrance_candidates, view):
    sheltered = [line.candidate.entrance_ref for line in plan.lines if 'sheltered' in line.candidate.entry.inspection_markers]
    book = sorted((round(gate.feature.value,2),gate.entrance_ref) for gate in entrance_candidates)
    return {'sheltered_entrances':sheltered,'recorded_gust_kmh':{entrance_ref: gust for gust,entrance_ref in book},
            'required_visit_party':view.demand.amount}
