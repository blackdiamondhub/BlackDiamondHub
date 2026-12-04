"""``calendar.upcoming/1``: upcoming events from calendars the admin chose to share
(docs/app-data-sharing-design.md §4.2)."""

EVENT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "occurrence", "title", "start", "end", "all_day", "location"],
    "properties": {
        "id": {"type": "string", "minLength": 1, "maxLength": 300},
        "occurrence": {"type": "string", "maxLength": 40},
        "title": {"type": "string", "maxLength": 200},
        "start": {"type": "string"},
        "end": {"type": "string"},
        "all_day": {"type": "boolean"},
        "location": {"type": "string", "maxLength": 200},
    },
}

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["generated", "events"],
    "properties": {
        "generated": {"type": "string", "format": "date-time"},
        "events": {"type": "array", "maxItems": 2000, "items": EVENT},
    },
}

FIELDS = {
    "id": "calendar.upcoming/1",
    "title": "Upcoming calendar events",
    "description": ("Titles, times and places for the next 30 days, from calendars you've chosen to "
                    "share (not notes or attendees)."),
    "schema": SCHEMA,
    "max_bytes": 1024 * 1024,
    "sensitivity": "personal",
    "allowed_providers": ("hub_calendar",),
}
