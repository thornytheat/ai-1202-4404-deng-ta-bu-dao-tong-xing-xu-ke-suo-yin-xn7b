"""Wind correction and minimal shared-source retest scoping.

The safety rule is deliberately lineage-based rather than geography-based:
a contradiction at one gate only propagates through measurement sources that
are actually used by another current feature.  Independently corroborated,
sheltered, or safely separated entrances are not swallowed by a broad closure.
"""

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256


STOP_LINE_SETTING = 'gust_limit'
TOLERANCE_SETTING = 'measurement_tolerance'


def stop_line(settings):
    return float(settings.get(STOP_LINE_SETTING, 48))


def tolerance(settings):
    return float(settings.get(TOLERANCE_SETTING, 0) or 0)


def correction_reading(item, corrected_value, settings):
    if item.schema == 2 and item.unit == 'km/h':
        factor = 1.0
    elif item.schema == 1 and item.unit == 'm/s':
        factor = float(settings.get('legacy_factor', 3.6))
    else:
        factor = None
    return {
        'record_id': item.record_id,
        'identifier': item.entrance_ref,
        'sampled': item.sampled,
        'received': item.received,
        'schema': item.schema,
        'unit': item.unit,
        'raw_value': item.value,
        'corrected_value': corrected_value,
        'unit_factor': factor,
        'origin': item.origin,
        'source_id': item.source_id,
        'source_key': item.source_key,
    }


def assess_evidence(estimate, readings, settings):
    line = stop_line(settings)
    band = tolerance(settings)
    groups_by_sample = defaultdict(list)
    for reading in readings:
        groups_by_sample[reading['sampled']].append(reading)

    groups = []
    implicated_sources = set()
    split = False
    near_line = False
    for sampled, sample_readings in sorted(groups_by_sample.items()):
        values = [reading['corrected_value'] for reading in sample_readings]
        low = min(values)
        high = max(values)
        sample_split = any(value < line for value in values) and any(value >= line for value in values)
        sample_near = any(abs(value - line) <= band for value in values)
        if sample_split:
            split = True
            implicated_sources.update(reading['source_key'] for reading in sample_readings)
        if sample_near:
            near_line = True
            implicated_sources.update(
                reading['source_key'] for reading in sample_readings
                if abs(reading['corrected_value'] - line) <= band
            )
        groups.append({
            'sampled': sampled,
            'low_kmh': round(low, 8),
            'high_kmh': round(high, 8),
            'split_on_stop_line': sample_split,
            'within_tolerance_band': sample_near,
            'readings': [dict(reading) for reading in sorted(
                sample_readings, key=lambda item: (item['received'], item['record_id']))],
        })

    all_values = [reading['corrected_value'] for reading in readings]
    minimum = min(all_values) if all_values else estimate
    maximum = max(all_values) if all_values else estimate
    estimate_near = abs(estimate - line) <= band or estimate >= line - band
    if split:
        status = 'split_on_stop_line'
    elif near_line or estimate_near:
        status = 'near_stop_line'
    elif estimate >= line or maximum >= line:
        status = 'above_stop_line'
    else:
        status = 'below_stop_line'

    retest_required = status in ('split_on_stop_line', 'near_stop_line')
    reasons = []
    if split:
        reasons.append('same_timestamp_readings_straddle_stop_line')
    if status == 'near_stop_line':
        reasons.append('reading_or_smoothed_estimate_within_tolerance_band')
    if status == 'above_stop_line':
        reasons.append('corrected_gust_at_or_above_stop_line')
    return {
        'status': status,
        'retest_required': retest_required,
        'local_hold': retest_required,
        'reasons': reasons,
        'stop_line_kmh': line,
        'tolerance_kmh': band,
        'estimate_kmh': round(estimate, 8),
        'minimum_reading_kmh': round(minimum, 8),
        'maximum_reading_kmh': round(maximum, 8),
        'margin_to_stop_line_kmh': round(line - estimate, 8),
        'boundary_groups': groups,
        'implicated_source_keys': sorted(implicated_sources),
    }


def baseline_review(reason, baseline, settings):
    line = stop_line(settings)
    return {
        'status': 'catalog_baseline',
        'retest_required': False,
        'local_hold': False,
        'reasons': [reason or 'catalog_baseline'],
        'stop_line_kmh': line,
        'tolerance_kmh': tolerance(settings),
        'estimate_kmh': baseline,
        'margin_to_stop_line_kmh': round(line - baseline, 8),
        'boundary_groups': [],
        'implicated_source_keys': [],
    }


def _feature_sources(feature):
    correction = feature.correction or {}
    return tuple(sorted({reading['source_key'] for reading in correction.get('readings', ())}))


def _independent_safe_sources(feature, implicated, settings):
    line = stop_line(settings)
    band = tolerance(settings)
    safe_sources = set()
    by_source = defaultdict(list)
    for reading in (feature.correction or {}).get('readings', ()):
        by_source[reading['source_key']].append(reading['corrected_value'])
    for source, values in by_source.items():
        if source in implicated:
            continue
        if values and all(value < line - band for value in values):
            safe_sources.add(source)
    return sorted(safe_sources)


def build_retest_scope(signals, entries, settings):
    """Return enriched features and the minimal source-connected retest scope."""
    line = stop_line(settings)
    band = tolerance(settings)
    entry_by_ref = {entry.entrance_ref: entry for entry in entries}

    trigger_sources = defaultdict(set)
    trigger_samples = defaultdict(set)
    for ref, feature in signals.items():
        review = feature.review or {}
        if not review.get('retest_required'):
            continue
        for source in review.get('implicated_source_keys', ()) or _feature_sources(feature):
            trigger_sources[source].add(ref)
        for group in review.get('boundary_groups', ()):
            if group.get('split_on_stop_line') or group.get('within_tolerance_band'):
                for reading in group.get('readings', ()):
                    trigger_samples[reading['source_key']].add(group['sampled'])

    groups = []
    held = set()
    advisory = []
    scope_actions = defaultdict(dict)

    for source in sorted(trigger_sources):
        members = []
        source_triggers = trigger_sources[source]
        for ref in sorted(signals):
            feature = signals[ref]
            sources = _feature_sources(feature)
            if source not in sources:
                continue
            entry = entry_by_ref.get(ref)
            sheltered = entry is not None and 'sheltered' in entry.inspection_markers
            review = feature.review or {}
            own_trigger = ref in source_triggers and review.get('retest_required')
            independent = _independent_safe_sources(feature, {source}, settings)
            risky_margin = float(feature.value) >= line - band
            if sheltered:
                action = 'keep_open_sheltered'
                hold = False
            elif own_trigger and review.get('status') == 'split_on_stop_line':
                action = 'hold_boundary_conflict'
                hold = True
            elif own_trigger:
                action = 'hold_boundary_margin'
                hold = True
            elif risky_margin or not independent:
                action = 'hold_shared_source_unverified'
                hold = True
            else:
                action = 'keep_open_with_independent_corroboration'
                hold = False
            if hold:
                held.add(ref)
            else:
                advisory.append({'identifier': ref, 'source_key': source, 'action': action})
            member = {
                'identifier': ref,
                'relation': 'direct_conflict' if own_trigger else 'shared_source',
                'action': action,
                'hold_for_retest': hold,
                'sheltered': sheltered,
                'corrected_gust_kmh': feature.value,
                'conservative_gust_kmh': (feature.correction or {}).get('conservative_value_kmh'),
                'margin_to_stop_line_kmh': review.get('margin_to_stop_line_kmh', round(line - feature.value, 8)),
                'source_keys': list(sources),
                'independent_safe_sources': independent,
                'sample_times': sorted({r['sampled'] for r in (feature.correction or {}).get('readings', ())
                                        if r['source_key'] == source}),
            }
            members.append(member)
            scope_actions[ref][source] = action

        groups.append({
            'scope_id': 'wind-source-' + sha256(source.encode('utf-8')).hexdigest()[:12],
            'source_key': source,
            'trigger_reason': 'same_timestamp_stop_line_conflict_or_margin',
            'sample_times': sorted(trigger_samples.get(source, ())),
            'trigger_entrances': sorted(source_triggers),
            'entrance_refs': [member['identifier'] for member in members],
            'pending_refs': [member['identifier'] for member in members if member['hold_for_retest']],
            'kept_refs': [member['identifier'] for member in members if not member['hold_for_retest']],
            'members': members,
            'boundary_rule': 'Only active entrances sharing this measurement source are linked; '
                            'district or category adjacency alone is not sufficient.',
        })

    evidence = []
    enriched = {}
    for ref in sorted(signals):
        feature = signals[ref]
        actions = scope_actions.get(ref, {})
        review = dict(feature.review or {})
        review['scope_hold'] = ref in held
        review['scope_actions'] = dict(sorted(actions.items()))
        enriched[ref] = replace(feature, review=review)
        correction = feature.correction or {}
        evidence.append({
            'identifier': ref,
            'corrected_gust_kmh': feature.value,
            'conservative_gust_kmh': correction.get('conservative_value_kmh'),
            'feature_source': feature.source,
            'signal_reason': feature.reason,
            'wind_status': review.get('status'),
            'local_retest_required': bool(review.get('retest_required')),
            'scope_hold': ref in held,
            'source_keys': list(_feature_sources(feature)),
            'observation_evidence': [list(item) for item in feature.observations],
            'correction_basis': correction.get('method'),
            'correction_readings': correction.get('readings', []),
            'selected_sample_weights': correction.get('selected_sample_weights', []),
        })

    review_report = {
        'policy': {
            'stop_line_kmh': line,
            'tolerance_kmh': band,
            'threshold_rule': 'corrected gust must be strictly below the stop line; equality is blocked',
            'scope_rule': 'source lineage closure with direct boundary triggers and risk-tiered shared neighbors',
        },
        'evidence': evidence,
        'scope_groups': groups,
        'pending_retest': sorted(held),
        'advisories': advisory,
        'exclusion_principles': [
            'no shared active wind source: no propagation from geographic adjacency alone',
            'readings outside feature_ttl or not yet sampled/received are not lineage evidence',
            'sheltered catalog entrances retain their structural wind exemption',
            'independent fresh sources safely below the tolerance band can corroborate a shared-source neighbor',
        ],
    }
    return enriched, review_report
