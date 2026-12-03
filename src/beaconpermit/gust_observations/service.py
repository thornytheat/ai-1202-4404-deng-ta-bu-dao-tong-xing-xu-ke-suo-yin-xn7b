from .history import (coerce_snapshot, freshness, ingest_snapshot, partition_observations,
                      select, selection_counts)


class GustObservationsObservations:
    def __init__(self, settings):
        self.settings = settings

    def append(self, coastal_registry_transaction, pass_form):
        latest = coastal_registry_transaction.edition('observations')
        snapshot, pass_rejects = ingest_snapshot(latest.value or (), pass_form)
        actual = coastal_registry_transaction.append(
            'observations', pass_form.get('expected_generation'), pass_form.get('effective_at'), snapshot)
        return {'edition': actual.marker, 'stored': len(snapshot['rows']),
                'withdrawals': len(snapshot['withdrawals']), 'rejected': pass_rejects}

    def withdraw(self, coastal_registry_transaction, pass_form):
        document = dict(pass_form)
        if 'withdrawals' not in document and 'rows' not in document:
            selector = {
                key: value for key, value in pass_form.items()
                if key not in ('expected_generation', 'effective_at', 'draft')
            }
            document['withdrawals'] = [selector]
        return self.append(coastal_registry_transaction, document)

    withdraw_observation = withdraw

    def at(self, coastal_registry_transaction, entrance_entries, as_of):
        active = coastal_registry_transaction.edition('observations', at=as_of)
        rows, _withdrawals = coerce_snapshot(active.value)
        partition = partition_observations(rows, entrance_entries)
        reading = {entrance_record.entrance_ref: select(
            partition.get(entrance_record.entrance_ref, ()), as_of,
            entrance_record.typical_gust_kmh, self.settings)
            for entrance_record in entrance_entries}
        return active.marker, reading
