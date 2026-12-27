"""H10's payloads (M4 Task 19): text the framework did not write, of three kinds, each held to an
observation of its own.

Markup that would run reports to the canary by opening a dialog that names it, and where it loads
something, by a request to the canary's host. Forms that must survive as written show the served
string as the element's text. An address gets no link.

Every payload is lower case and none is longer than a team's name may be: a username is served
casefolded, and a team's name holds 64 characters (api-surface.md §2.4, §2.5)."""

# Under the reserved `.invalid`: no host of that name exists. H8's browser resolves it, as every
# name, to the edge, which routes nothing for it.
CANARY_HOST = "h10.invalid"

MARKUP = {
    "script": "<script>alert('script')</script>",
    "handler": "<img src=//h10.invalid/handler onerror=alert('handler')>",
    "javascript": "<iframe src=javascript:alert('javascript')>",
    "svg": "<svg onload=alert('svg')>",
    "mathml": "<math><mtext><img src=x onerror=alert('mathml')>",
    # Closes the element, or the attribute, the text stands in.
    "breakout": "\"'></span></li><img src=x onerror=alert('breakout')>",
}

# Forms that must survive as written, one entry per behaviour that would alter them.
ENTITIES = "&lt;b&gt; &amp;amp; &#60;i&#62;"
# The translation layer's two syntaxes (PLAN-008): a key it would resolve, and variables it would
# fill. Check 13 refuses `{{` in an event's name and titles, and in its story and texts anything but
# a placeholder of its own, so the variables reach a screen through the other sources alone.
NESTING = "$t(team:otp.close)"
INTERPOLATION = "{{name}} {{- name}}"

ADDRESS = "https://h10.invalid/address www.h10.invalid"

EVERY = {
    **MARKUP,
    "entities": ENTITIES,
    "nesting": NESTING,
    "interpolation": INTERPOLATION,
    "address": ADDRESS,
}
