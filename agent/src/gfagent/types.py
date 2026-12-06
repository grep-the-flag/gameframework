from typing import Annotated

from pydantic import StringConstraints

# Identifiers are lowercase UUIDs (contract §1).
UuidStr = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]
