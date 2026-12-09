import datetime

from pydantic import BaseModel, Field, field_validator


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


class EventModel(BaseModel):
    what: str | None = None
    details: list[str] | None = None
    #: When it happened. Now for a new event; the stored time for one read back from a plan
    #: file. It used to be a computed field, so every event read "now" whenever it was loaded.
    when: str = Field(default_factory=_now)

    @field_validator("when", mode="before")
    @classmethod
    def _as_text(cls, value):
        """A time written as a TOML datetime comes back as a `datetime`; keep it as ISO text."""
        return value.isoformat() if isinstance(value, datetime.datetime) else value
