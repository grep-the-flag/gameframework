"""The unambiguous alphabet (ADR-0007 "OTP properties" — Format; SDK contract section 6, the
`password` row): the letters and digits a person reads aloud or retypes without having to ask which
character it was.

One constant, imported by the OTP issuer and by the password generator, so the two cannot drift:
`tests/rewards/test_generation.py` binds that both hold this very object.

Only `0`/`O` and `1`/`l` are excluded — the four the documents name. The capital `I` stays; that is
a recorded backlog item for before the contract freeze, not something to settle here.
"""

import string

_AMBIGUOUS = frozenset("0O1l")

UNAMBIGUOUS_ALPHABET = "".join(
    ch
    for ch in string.ascii_uppercase + string.ascii_lowercase + string.digits
    if ch not in _AMBIGUOUS
)
