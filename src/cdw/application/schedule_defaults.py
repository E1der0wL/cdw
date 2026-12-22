"""Default local adapters for callers that do not supply a scheduling backend."""

from cdw.infrastructure.schedule_clock import ScheduleClock
from cdw.infrastructure.schedule_repository import ScheduleRepository


default_clock = ScheduleClock


def default_repository(database, clock):
    return ScheduleRepository(database, clock=clock)
