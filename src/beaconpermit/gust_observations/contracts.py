from dataclasses import dataclass
from hashlib import sha256

from ..storage import Problem, as_object, key, number, whole

LABEL = 'gust_kmh'
CURRENT = 'km/h'
LEGACY = 'm/s'


@dataclass(frozen=True)
class GustObservationsObservation:
    entrance_ref: str
    sampled: int
    received: int
    schema: int
    unit: str
    value: float
    origin: str
    source_id: str | None = None

    @classmethod
    def read(cls, raw):
        coastal_registry_row = as_object(raw, 'observation')
        if coastal_registry_row.get('field') != LABEL:
            raise Problem('unknown_feature', LABEL)
        sampled = whole(coastal_registry_row.get('sampled'), 'sampled')
        received = whole(coastal_registry_row.get('received'), 'received')
        if received < sampled:
            raise Problem('observation_clock_order', 'received before sampling')
        unit = key(coastal_registry_row.get('unit'), 'unit')
        schema = whole(coastal_registry_row.get('schema'), 'schema', 1, 100)
        clearance_value = number(coastal_registry_row.get('value'), 'value')
        source_id = coastal_registry_row.get('source_id', coastal_registry_row.get('station_id'))
        if source_id is not None:
            source_id = key(source_id, 'source_id', 120)
        return cls(key(coastal_registry_row.get('identifier'), 'identifier'), sampled, received,
                   schema, unit, clearance_value, key(coastal_registry_row.get('origin'), 'origin'), source_id)

    @property
    def source_key(self):
        """Physical wind-source lineage; origin remains the backward-compatible label."""
        return self.source_id or self.origin

    @property
    def record_id(self):
        identity = '|'.join((self.entrance_ref, str(self.sampled), str(self.received),
                             str(self.schema), self.origin, self.source_key))
        return 'wind-' + sha256(identity.encode('utf-8')).hexdigest()[:16]

    @property
    def unique_key(self):
        return self.entrance_ref, self.sampled, self.received, self.schema, self.origin, self.source_id or ''


@dataclass(frozen=True)
class WindRecordWithdrawal:
    record_id: str | None = None
    entrance_ref: str | None = None
    sampled: int | None = None
    received: int | None = None
    schema: int | None = None
    origin: str | None = None
    source_id: str | None = None
    reason: str = 'record_withdrawn'
    withdrawn_at: int | None = None

    @classmethod
    def read(cls, raw):
        if isinstance(raw, str):
            return cls(record_id=raw)
        row = as_object(raw, 'wind withdrawal')
        if row.get('operation') not in (None, 'withdraw'):
            raise Problem('bad_withdrawal_operation', 'wind withdrawal requires operation=withdraw')

        def optional_integer(name):
            value = row.get(name)
            return whole(value, name) if value is not None else None

        record_id = row.get('record_id', row.get('withdrawal_id'))
        if record_id is not None:
            record_id = key(record_id, 'record_id', 160)
        entrance_ref = row.get('identifier', row.get('entrance_ref'))
        entrance_ref = key(entrance_ref, 'identifier') if entrance_ref is not None else None
        origin = row.get('origin')
        origin = key(origin, 'origin') if origin is not None else None
        source_id = row.get('source_id', row.get('station_id'))
        source_id = key(source_id, 'source_id') if source_id is not None else None
        reason = key(row.get('reason', 'record_withdrawn'), 'reason', 200)
        withdrawn_at = optional_integer('withdrawn_at')
        has_selector = any((
            record_id, entrance_ref, row.get('sampled') is not None, row.get('received') is not None,
            row.get('schema') is not None, origin, source_id,
        ))
        if not has_selector:
            raise Problem('invalid_withdrawal', 'withdrawal needs a record or source selector')
        return cls(record_id, entrance_ref, optional_integer('sampled'), optional_integer('received'),
                   optional_integer('schema'), origin, source_id, reason, withdrawn_at)

    @property
    def source_key(self):
        return self.source_id or self.origin

    @property
    def dedupe_key(self):
        return (self.record_id, self.entrance_ref, self.sampled, self.received,
                self.schema, self.origin, self.source_id, self.reason)

    def matches(self, observation):
        if self.record_id is not None and self.record_id != observation.record_id:
            return False
        if self.entrance_ref is not None and self.entrance_ref != observation.entrance_ref:
            return False
        if self.sampled is not None and self.sampled != observation.sampled:
            return False
        if self.received is not None and self.received != observation.received:
            return False
        if self.schema is not None and self.schema != observation.schema:
            return False
        if self.origin is not None and self.origin != observation.origin:
            return False
        if self.source_id is not None and self.source_id != observation.source_key:
            return False
        return True


@dataclass(frozen=True)
class GustObservationsFeature:
    value: float
    source: str
    age: int | None
    reason: str | None
    observations: tuple[tuple[str, int], ...] = ()
    corrected_value: float | None = None
    correction: dict | None = None
    review: dict | None = None

    def describe(self):
        result = {'field': LABEL, 'value': self.value, 'unit': CURRENT, 'source': self.source,
                  'age': self.age, 'reason': self.reason, 'observations': self.observations}
        if self.corrected_value is not None:
            result['corrected_value'] = self.corrected_value
        if self.correction is not None:
            result['correction'] = self.correction
        if self.review is not None:
            result['wind_review'] = self.review
        return result
