from collections import defaultdict
from dataclasses import asdict
from math import exp2, fsum

from ..storage import Problem, many
from .contracts import (CURRENT, LEGACY, GustObservationsFeature,
                        GustObservationsObservation, WindRecordWithdrawal)
from .review import assess_evidence, baseline_review, correction_reading, stop_line, tolerance


def coerce_snapshot(value):
    """Read both the historical list edition and the withdrawal-aware snapshot."""
    if isinstance(value, dict):
        rows = tuple(GustObservationsObservation(**row) for row in value.get('rows') or ())
        withdrawals = tuple(
            item if isinstance(item, WindRecordWithdrawal) else WindRecordWithdrawal.read(item)
            for item in value.get('withdrawals') or ()
        )
        return rows, withdrawals
    if value is None:
        return (), ()
    return tuple(GustObservationsObservation(**row) for row in value), ()


def ingest_snapshot(existing_value, document):
    existing_rows, existing_withdrawals = coerce_snapshot(existing_value)
    rows = many(document.get('rows') or [], 'rows')
    supplied_withdrawals = many(document.get('withdrawals') or [], 'withdrawals')

    withdrawals = list(existing_withdrawals)
    withdrawal_keys = {item.dedupe_key for item in withdrawals}
    rejects = {}

    withdrawal_specs = [(index, raw) for index, raw in enumerate(supplied_withdrawals, 1)]
    for line, raw in enumerate(rows, 1):
        if isinstance(raw, dict) and raw.get('operation') == 'withdraw':
            withdrawal_specs.append((line, raw))

    for location, raw in withdrawal_specs:
        try:
            withdrawal = WindRecordWithdrawal.read(raw)
        except Problem as error:
            rejects[location] = error.code
            continue
        if withdrawal.dedupe_key not in withdrawal_keys:
            withdrawals.append(withdrawal)
            withdrawal_keys.add(withdrawal.dedupe_key)

    historical = {item.unique_key: item for item in existing_rows}
    catalogue = {}
    positions = defaultdict(list)
    broken = set()

    for line, content in enumerate(rows, 1):
        if isinstance(content, dict) and content.get('operation') == 'withdraw':
            continue
        try:
            item = GustObservationsObservation.read(content)
        except Problem as error:
            rejects[line] = error.code
            continue
        if any(withdrawal.matches(item) for withdrawal in withdrawals):
            rejects[line] = 'withdrawn_observation'
            continue
        key = item.unique_key
        positions[key].append(line)
        original = historical.get(key) or catalogue.get(key)
        if original is None:
            catalogue[key] = item
        elif original != item:
            broken.add(key)

    for key in broken:
        catalogue.pop(key, None)
        for line in positions[key]:
            rejects[line] = 'conflicting_observation'

    retained = list(historical.values())
    retained.extend(item for key, item in catalogue.items() if key not in historical)
    active_rows = [
        item for item in retained
        if not any(withdrawal.matches(item) for withdrawal in withdrawals)
    ]
    active_rows.sort(key=lambda item: item.unique_key)
    withdrawals.sort(key=lambda item: repr(item.dedupe_key))

    snapshot = {
        'rows': [asdict(item) for item in active_rows],
        'withdrawals': [asdict(item) for item in withdrawals],
    }
    return snapshot, [{'row': line, 'reason': reason} for line, reason in sorted(rejects.items())]


def reconcile(existing, supplied):
    """Backward-compatible entry point for list-only observation reconciliation."""
    snapshot, rejects = ingest_snapshot(existing, {'rows': supplied})
    return snapshot['rows'], rejects


def normalized(coastal_registry_row, settings):
    if coastal_registry_row.schema == 2 and coastal_registry_row.unit == CURRENT:
        clearance_value = coastal_registry_row.value
    elif coastal_registry_row.schema == 1 and coastal_registry_row.unit == LEGACY:
        clearance_value = coastal_registry_row.value * settings['legacy_factor']
    else:
        return None
    if not 0 <= clearance_value <= settings['signal_max']:
        return None
    return round(clearance_value, 8)


def _baseline_feature(baseline, reason, settings):
    review = baseline_review(reason, baseline, settings)
    correction = {
        'method': 'catalog_fallback',
        'baseline_kmh': baseline,
        'stop_line_kmh': stop_line(settings),
        'tolerance_kmh': tolerance(settings),
        'readings': [],
    }
    return GustObservationsFeature(baseline, 'baseline', None, reason, (), baseline, correction, review)


def select(coastal_registry_history, at, clearance_baseline, settings):
    published = tuple(filter(lambda coastal_registry_row: coastal_registry_row.received <= at and
                             coastal_registry_row.sampled <= at, coastal_registry_history))
    boundary = at - settings['feature_ttl']
    if all(item.sampled <= boundary for item in published):
        reason = 'expired_observation' if published else 'no_observation_as_of'
        return _baseline_feature(clearance_baseline, reason, settings)
    distribution = [(item, normalized(item, settings)) for item in published if item.sampled > boundary]
    valid = [(item, estimate) for item, estimate in distribution if estimate is not None]
    if valid:
        return live_feature(valid, at, settings)
    return _baseline_feature(clearance_baseline, 'incompatible_schema', settings)


def live_feature(usable, at, settings):
    distinct = {}
    for coastal_registry_row, clearance_value in sorted(
            usable, key=lambda item: (item[0].sampled, item[0].received, item[0].schema,
                                      item[0].origin, item[0].source_id or '')):
        distinct[coastal_registry_row.sampled] = (coastal_registry_row, clearance_value)
    pass_issued = [distinct[sample] for sample in sorted(distinct, reverse=True)[:3]]
    newest = pass_issued[0][0].sampled
    weights = [exp2(-(newest - coastal_registry_row.sampled) / settings['half_life'])
               for coastal_registry_row, _ in pass_issued]
    weight_total = fsum(weights)
    aggregate = fsum(clearance_value * weight for (_, clearance_value), weight in zip(pass_issued, weights)) / weight_total
    value = round(aggregate, 8)

    readings = [correction_reading(item, estimate, settings)
                for item, estimate in sorted(usable, key=lambda pair: (
                    pair[0].sampled, pair[0].received, pair[0].origin, pair[0].source_id or ''))]
    smoothed_weights = [
        {
            'record_id': coastal_registry_row.record_id,
            'origin': coastal_registry_row.origin,
            'source_key': coastal_registry_row.source_key,
            'sampled': coastal_registry_row.sampled,
            'raw_weight': round(weight, 12),
            'normalized_weight': round(weight / weight_total, 8),
        }
        for (coastal_registry_row, _), weight in zip(pass_issued, weights)
    ]
    review = assess_evidence(value, readings, settings)
    correction = {
        'method': 'schema_unit_correction_then_recent_decay_weighted_smoothing',
        'stop_line_kmh': stop_line(settings),
        'tolerance_kmh': tolerance(settings),
        'legacy_factor': settings['legacy_factor'],
        'feature_ttl_seconds': settings['feature_ttl'],
        'half_life_seconds': settings['half_life'],
        'estimate_kmh': value,
        'conservative_value_kmh': max((reading['corrected_value'] for reading in readings), default=value),
        'readings': readings,
        'selected_sample_weights': smoothed_weights,
    }
    return GustObservationsFeature(
        value, 'weighted', at - newest, None,
        tuple((coastal_registry_row.origin, coastal_registry_row.sampled)
              for coastal_registry_row, _ in pass_issued),
        value, correction, review,
    )


def partition_observations(coastal_registry_version, requested):
    """Bridge one edition to the current possible items and drop unrelated histories."""
    entrance_candidates = {entrance.entrance_ref: [] for entrance in requested}
    for snapshot in coastal_registry_version or ():
        item = snapshot if isinstance(snapshot, GustObservationsObservation) else GustObservationsObservation(**snapshot)
        if item.entrance_ref in entrance_candidates:
            entrance_candidates[item.entrance_ref].append(item)
    return entrance_candidates


def selection_counts(clearance_signals):
    active = {key: clearance_feature for key, clearance_feature in clearance_signals.items() if clearance_feature.reason is None}
    unavailable = [key for key in sorted(clearance_signals) if key not in active]
    report = {'awaiting_wind_meter': unavailable}
    report['measured_gust_kmh'] = max((item.value for item in active.values()), default=None)
    report['source_sample_counts'] = {
        key: len(clearance_feature.observations) for key, clearance_feature in active.items()
    }
    caution = [entrance_ref for entrance_ref, clearance_value in sorted(clearance_signals.items()) if clearance_value.value >= 35]
    report['requires_wind_check'] = caution
    report['wind_retest_required'] = sorted(
        entrance_ref for entrance_ref, clearance_feature in sorted(clearance_signals.items())
        if (clearance_feature.review or {}).get('retest_required') or
           (clearance_feature.review or {}).get('scope_hold')
    )
    strongest = max(active.values(), key=lambda clearance_value: clearance_value.value, default=None)
    if strongest:
        report['peak_report_age_seconds'] = strongest.age
        report['wind_meter_origins'] = sorted({origin for origin, _ in strongest.observations})
    else:
        report['wind_meter_origins'] = []
    return report


def freshness(clearance_signals, horizon):
    updated = []
    near_expiry = []
    unsampled = []
    for reference, measurement in sorted(clearance_signals.items()):
        if measurement.age is None:
            unsampled.append(reference)
            continue
        if measurement.age * 2 >= horizon:
            near_expiry.append(reference)
        else:
            updated.append(reference)
    return {'within_half_ttl': updated, 'older_readings': near_expiry, 'baseline_only': unsampled}
