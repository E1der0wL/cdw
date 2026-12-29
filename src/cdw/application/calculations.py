"""Validate a proposed column before accepting its editor."""
from cdw.domain.calculations import Calculation
from cdw.domain.schema import column_type
from cdw.infrastructure.calculations import validate_calculation


def prepare_calculation(name, dtype, columns, **options):
    spec = Calculation(name, column_type(dtype), **options)
    spec.check_name(columns)
    validate_calculation(spec)
    return spec
