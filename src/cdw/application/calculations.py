"""Validate a proposed column before accepting its editor."""
from cdw.domain.calculations import AUTO_TYPE, Calculation
from cdw.domain.schema import column_type
from cdw.infrastructure.calculations import validate_calculation


def prepare_calculation(name, dtype, columns, **options):
    spec = Calculation(name, AUTO_TYPE if dtype == AUTO_TYPE else column_type(dtype), **options)
    spec.check_name(columns)
    if hasattr(columns, "items"):
        spec.check_types(columns)
    validate_calculation(spec)
    return spec
