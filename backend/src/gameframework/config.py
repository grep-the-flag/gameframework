import base64
import binascii
import ipaddress
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, NamedTuple, cast
from urllib.parse import urlsplit

from pydantic import (
    Field,
    IPvAnyNetwork,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_TCP_PORT_RANGE_RE = re.compile(r"^(\d+)-(\d+)$")
_VAULT_KEY_RE = re.compile(r"^(\d+):(.+)$")
# data-model.md §7: AES-256-GCM. M2-Task-Plan.md Task 17: the envelope's
# key_version occupies exactly 1 byte, so a configured version above 255
# would overflow it at the first encrypt() rather than at startup.
_VAULT_KEY_BYTES = 32
_VAULT_KEY_MAX_VERSION = 255
# orchestrator-agent-contract.md §2.1's secret form, which Daniel ruled the proxy secret shares
# (M3 Task 6): printable ASCII, at least 32 characters.
_SHARED_SECRET_RE = re.compile(r"[\x20-\x7e]{32,}")
# GF_EVENT_DOMAIN (Task 8) and GF_PLAYER_TCP_HOST (M3 Task 11): labels of [a-z0-9-], none empty,
# so no leading or trailing dot.
_LOWERCASE_DNS_NAME_RE = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*")
# M3 Task 20, item (n): every per-instance network is a /28 of the pool.
_INSTANCE_NETWORK_PREFIX = 28


class VaultKey(NamedTuple):
    """The parsed `GF_VAULT_KEY` (M2-Task-Plan.md Task 17). Version and key
    material travel as one string, `<version>:<base64-key>`, never as two
    independent settings: two values that must agree but can be edited
    separately are a divergence on a timer — an operator rotating the key
    and forgetting the version, or the reverse — and in M2 nothing would
    catch it, since only one key is ever configured at a time and AES-GCM's
    tag only catches a *wrong* key, not a *mislabeled* one.
    """

    version: int
    key: bytes


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GF_", hide_input_in_errors=True)

    database_url: str
    frontend_origin: str
    # M3-Task-Plan.md Task 6, ADR-0008 / api-surface.md §2.3: the shared secret Traefik sends as
    # `X-Gameframework-Proxy-Secret` on every poll of `/internal/traefik-config` — the same
    # `GF_PROXY_SECRET` the stack puts on Traefik's command line. Required, no default (Daniel's
    # ruling): the stack always runs the proxy, and the route the secret guards lists every
    # minigame hostname of the installation. The agent secret's form (contract §2.1), refused at
    # startup otherwise; `SecretStr` and `hide_input_in_errors` keep the value out of every repr
    # and error.
    proxy_secret: SecretStr
    data_dir: Path
    cookie_domain: str
    # ADR-0007 "Failed authentication is answered per source address" rule
    # 1: CIDR blocks the proxy in front of this installation is reached
    # through. Defaults empty — an installation that configures none
    # counts every request against its own socket peer, the fail-closed
    # reading for a framework reached directly, never a plausible-looking
    # wrong one. No `.env.example`/compose guard: unlike `frontend_origin`,
    # `data_dir` and `cookie_domain`, there is no value an operator must
    # set before the installation runs correctly.
    trusted_proxies: list[str] = []
    # data-model.md §3.3 `blocked_address.expires_at`: how long a source
    # stays blocked once it crosses five consecutive failures.
    block_window_minutes: int = 15
    # data-model.md §3.26 / M2-Task-Plan.md Task 9: the operator drop-in
    # directory, "in the data volume". Unlike `data_dir`, `frontend_origin`
    # and `cookie_domain` this takes a default rather than refusing one: it
    # derives from a setting that is already required, and Task 3's compose
    # volume interpolates its mount target from that same setting, so
    # anything under it sits inside the persistent volume by construction.
    # A separate required variable would reintroduce exactly the mismatch
    # that closes — an operator typing a path outside the volume, whose
    # dropped artifacts vanish on the next recreate. Stays overridable for
    # an installation mounting an artifact share elsewhere.
    dropin_dir: Path
    # M2-Task-Plan.md Task 10 / sdk-contract-v1.md §3.4 check 14: labels this
    # installation has put a framework surface on, beyond the contract's own
    # floor. `gameframework_sdk.validation.RESERVED_HOST_LABELS` (currently
    # {"callback"}) is refused by validate_event with or without a
    # caller-supplied list — it is the SDK's own floor, not this
    # installation's configuration — so a required variable here would make
    # an operator restate a floor they cannot lower. Unlike `data_dir`,
    # `frontend_origin` and `cookie_domain`, there is no wrong-but-plausible
    # value to guess: an installation that names none has, correctly, put no
    # framework surface under the event domain beyond the callback ingress
    # (true by construction — M2 ships no frontend), so it earns no
    # `.env.example`/compose guard either, exactly like `trusted_proxies`.
    # `NoDecode` opts this field out of pydantic-settings' default JSON
    # parsing for complex types: `GF_RESERVED_HOST_LABELS=` would otherwise
    # fail `json.loads("")` instead of reading as "no labels" (an empty
    # environment variable is a value, not an absence) — the validator below
    # parses the comma-separated form `.env.example` documents instead.
    reserved_host_labels: Annotated[list[str], NoDecode] = []
    # M2-Task-Plan.md Task 13: the operator-facing address a minigame's TCP
    # tier is reachable on — what `{{minigame.port}}`'s sibling placeholder
    # `{{minigame.host}}` renders (data-model.md §3.16), and part of the
    # preflight config hash. Refuses a default, in the same class as
    # `frontend_origin`/`data_dir`/`cookie_domain`: a wrong-but-plausible
    # value here looks like a working deployment from inside the
    # installation and is not — the preflight has no way to tell a real
    # reachable host from a typo, so a guessed default would pass every
    # check and hand players an address nothing answers on.
    player_tcp_host: str
    # M2-Task-Plan.md Task 13, data-model.md §3.15: the domain a minigame's
    # HTTP tier publishes under, `<host_label>.<event_domain>` — the same
    # wildcard DNS entry and certificate ADR-0007 already requires for
    # `cookie_domain`, so no new infrastructure is needed, but the two are
    # separate settings because they scope two different things (a cookie
    # vs. an instance hostname) even where an operator types the same
    # string into both. Refuses a default for the same silent-failure
    # reason as `cookie_domain`: every minigame would publish under a
    # hostname nothing serves, and nothing inside the installation can
    # detect that.
    event_domain: str
    # M2-Task-Plan.md Task 13, sdk-contract-v1.md §4.1: the range the
    # framework allocates published TCP entrypoints from. Required, but
    # *not* for the silent-failure reason above — a range that is too
    # small does not fail quietly: the run preflight refuses it loudly,
    # naming the size it would need (api-surface.md §2.6). The reason is
    # operational instead: an operator who never chose a range has opened
    # no firewall rule for it, and a range colliding with something else
    # already bound on the host surfaces at bind time in the proxy (M3),
    # not here — a default would let the installation look configured
    # before either question has actually been answered. `NoDecode` for
    # the same reason as `reserved_host_labels` above: this is a tuple,
    # not a JSON-decodable scalar, and `.env.example` documents the
    # `start-end` form the validator below parses (e.g. "20000-29999");
    # a malformed value — missing dash, non-numeric, a bound outside
    # 1-65535, or start > end — is refused at startup rather than
    # silently coerced, and so is the blank form (`GF_TCP_PORT_RANGE=`),
    # which is a value and not an absence.
    tcp_port_range: Annotated[tuple[int, int], NoDecode]
    # M3 Task 20, item (n): the pool the agent carves every per-instance network
    # from, a /28 each (orchestrator-agent-contract.md §3.3), read here only to refuse a player
    # network that overlaps it (below). The composition passes the agent the same variable. Ruled
    # default; strict like `player_network_cidr`, and IPv4 no narrower than a /28 (Daniel's ruling,
    # PR 2): any other pool holds no network of the ruled size. Declared before
    # `player_network_cidr`, whose validator reads it.
    instance_network_pool: ipaddress.IPv4Network = ipaddress.IPv4Network("10.213.128.0/17")
    # M3 Task 20, item (i): how many TCP connections one source holds at once on one
    # published game port, rendered into every TCP router. 16 is enough for one person's terminals
    # and copies and a fraction of what an SSH game keeps for connections that have not logged in;
    # a site that arrives from one address raises it. None below one: it would admit nobody. None
    # above 2**63 - 1, the largest amount Traefik decodes for `inFlightConn` (an int64): one more
    # and it refuses the whole document and serves no route at all.
    tcp_connections_per_source: Annotated[int, Field(ge=1, le=2**63 - 1)] = 16
    # M3-Task-Plan.md Task 6, ADR-0008 rule 7, data-model.md §3.16: the one network players
    # connect from, and the only source every route the edge proxy publishes accepts — the
    # framework's own routers, every minigame HTTP router and every TCP router. Its first consumer
    # is the proxy configuration renderer (`services.proxy_config`). Refuses a default, in the
    # class of `frontend_origin`/`data_dir`: a guessed network looks right from inside the
    # installation and is wrong in production — every published route would accept a network
    # players are not on, or refuse the one they are. One CIDR, never a list ("one CIDR",
    # §3.16), and strict: an address with host bits set, a blank value and a name are refused at
    # startup rather than read as something else. Not part of the preflight config hash (§3.16):
    # the configuration is re-rendered from it on every poll. M3 Task 20, item (n): refused at
    # startup when it overlaps `instance_network_pool`, `0.0.0.0/0` included — a player network
    # holding an instance network's addresses would let rule 7's allowlist admit a game itself.
    player_network_cidr: IPvAnyNetwork
    # M4 security gate, (n): the edge serves the app's document under a content security policy
    # that lets no inline script or style run, which the development overlay's Vite server sends.
    # True leaves that document the framing header alone. Set by compose.dev.yaml and by nothing
    # else: compose.yaml hands it to no service, so no installation can switch the policy off.
    development_only_relaxed_csp: bool = False
    # M2-Task-Plan.md Task 17, data-model.md §7 / ADR-0010: the vault's
    # installation key, from the deployment's secret mechanism. Deliberately
    # NOT in the no-default family with `data_dir`/`frontend_origin`/
    # `cookie_domain`/`player_tcp_host`/`event_domain`: §7's failure
    # behavior ("a missing key fails closed: provisioning reports the vault
    # as unavailable") describes something that happens when the vault is
    # *used*, not when the app boots, and a required field would refuse to
    # start an installation that has not configured the vault yet — a
    # stronger claim than §7 makes. `services.vault.VaultUnavailableError`
    # is the boundary that actually enforces "missing"; the run preflight
    # (§2.6) is where that becomes an operator-facing readiness check
    # (M3's wiring, not this task's). A blank value (`GF_VAULT_KEY=`, the
    # line an operator uncomments and leaves empty) is treated the same as
    # absent, matching `reserved_host_labels` above, not as a malformed
    # value to reject. `repr=False`: unlike every other field here, this
    # one holds key material and must never render — see
    # `services/vault.py` for why logs carry `key_version` only.
    vault_key: Annotated[VaultKey | None, Field(repr=False)] = None
    # M3-Task-Plan.md Task 3, orchestrator-agent-contract.md §2.1 and §11: where the orchestrator
    # agent is and the secret it is authenticated with. `GF_AGENT_SECRET` is the name the agent
    # reads for the same secret, so one value in the deployment's secret mechanism serves both
    # ends. Required, no default, like `proxy_secret`: the stack always runs the agent, so an
    # installation without one is misconfigured and is refused at startup. A blank value is a
    # missing one. The agent is the authority on what a valid secret is (printable ASCII, 32
    # characters at least) and refuses to start on any other; this side refuses only what HTTP
    # header trimming would make unusable.
    agent_url: str
    agent_secret: SecretStr

    @field_validator("frontend_origin")
    @classmethod
    def _frontend_origin_is_an_origin(cls, value: str) -> str:
        # M3 Task 6 (Daniel's ruling): scheme and host, no userinfo, path, query or fragment. CORS
        # compares a request's Origin header with the whole value, and an Origin never carries
        # userinfo or a path, so `https://app.example.com/` would allow no request at all; the
        # proxy configuration
        # publishes the framework under this host and has nothing to publish without one.
        # `?` and `#` are refused outright, so an empty query or fragment is refused too.
        parts = urlsplit(value)
        if (
            not parts.scheme
            or not parts.hostname
            or "@" in parts.netloc
            or parts.path
            or "?" in value
            or "#" in value
        ):
            raise ValueError(
                "must be an origin: a scheme and a host, no userinfo, path, query or fragment"
            )
        return value

    @field_validator("event_domain")
    @classmethod
    def _event_domain_is_a_lowercase_dns_name(cls, value: str) -> str:
        # Daniel's ruling (M3 Task 8): instance hostnames are stored as `<label>.<event_domain>`,
        # and forward-auth compares them with the lowercased host Traefik routed, so a domain in
        # any other form would deny every team without a word.
        if not _LOWERCASE_DNS_NAME_RE.fullmatch(value):
            raise ValueError(
                "must be a lowercase DNS name: labels of a-z, 0-9 and '-', "
                "no leading or trailing dot"
            )
        return value

    @field_validator("player_tcp_host")
    @classmethod
    def _player_tcp_host_is_a_dns_name_or_an_ip_literal(cls, value: str) -> str:
        # Daniel's ruling (M3 Task 11): the host is a certificate's subject alternative name (SDK
        # contract section 6, the certificate profile) — a lowercase DNS name, or an IP literal,
        # which the certificate then carries as an iPAddress rather than a dNSName. A zone id
        # ("fe80::1%eth0") parses as an address but is not one a certificate can name.
        if "%" not in value:
            try:
                ipaddress.ip_address(value)
            except ValueError:
                pass
            else:
                return value
        # A name whose last label is all digits is no hostname (RFC 3696 section 2): `300.1.1.1`
        # is a malformed address, and a certificate would carry it as a dNSName nothing matches.
        if not _LOWERCASE_DNS_NAME_RE.fullmatch(value) or value.rsplit(".", 1)[-1].isdigit():
            raise ValueError("must be a lowercase DNS name or an IP address literal")
        return value

    @field_validator("instance_network_pool")
    @classmethod
    def _instance_network_pool_holds_a_28(
        cls, value: ipaddress.IPv4Network
    ) -> ipaddress.IPv4Network:
        if value.prefixlen > _INSTANCE_NETWORK_PREFIX:
            raise ValueError(f"must be no narrower than a /{_INSTANCE_NETWORK_PREFIX}")
        return value

    @field_validator("player_network_cidr")
    @classmethod
    def _player_network_lies_outside_the_instance_pool(
        cls, value: ipaddress.IPv4Network | ipaddress.IPv6Network, info: ValidationInfo
    ) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
        # Absent when the pool itself was refused, which then names its own error.
        pool = info.data.get("instance_network_pool")
        if pool is not None and value.overlaps(pool):
            raise ValueError(f"must not overlap GF_INSTANCE_NETWORK_POOL ({pool})")
        return value

    @field_validator("proxy_secret")
    @classmethod
    def _proxy_secret_has_the_shared_secret_form(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        # HTTP trims the whitespace around a header value, so a padded secret could never be
        # presented as configured. This also refuses a blank value: 40 spaces are printable.
        if secret != secret.strip() or not _SHARED_SECRET_RE.fullmatch(secret):
            # The rule, never the value.
            raise ValueError(
                "must be at least 32 printable ASCII characters, "
                "with no leading or trailing whitespace"
            )
        return value

    @field_validator("agent_url", "agent_secret", mode="before")
    @classmethod
    def _blank_agent_setting_is_missing(cls, value: Any) -> Any:
        # `GF_AGENT_URL=` arrives as "", a value, which no required string field would refuse.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("agent_secret")
    @classmethod
    def _agent_secret_survives_header_trimming(cls, value: SecretStr) -> SecretStr:
        # HTTP trims the whitespace around a header value, so a secret that starts or ends with
        # one could never be sent to the agent as configured. The agent refuses it at its own
        # startup; refusing it here says so on this side too. The rule, never the value.
        if value.get_secret_value() != value.get_secret_value().strip():
            raise ValueError("must not start or end with whitespace")
        return value

    @field_validator("vault_key", mode="before")
    @classmethod
    def _parse_vault_key(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if value == "":
            return None
        match = _VAULT_KEY_RE.match(value)
        if match is None:
            raise ValueError("GF_VAULT_KEY must be '<version>:<base64-key>', e.g. '1:...'")
        version = int(match.group(1))
        if not (1 <= version <= _VAULT_KEY_MAX_VERSION):
            raise ValueError(f"GF_VAULT_KEY version must be 1-{_VAULT_KEY_MAX_VERSION}")
        try:
            key_bytes = base64.b64decode(match.group(2), validate=True)
        except binascii.Error as exc:
            raise ValueError("GF_VAULT_KEY key segment is not valid base64") from exc
        if len(key_bytes) != _VAULT_KEY_BYTES:
            raise ValueError(
                f"GF_VAULT_KEY must decode to a {_VAULT_KEY_BYTES}-byte AES-256 key, "
                f"got {len(key_bytes)} bytes"
            )
        return VaultKey(version=version, key=key_bytes)

    @field_validator("reserved_host_labels", mode="before")
    @classmethod
    def _parse_reserved_host_labels(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [label.strip() for label in value.split(",") if label.strip()]
        return value

    @field_validator("tcp_port_range", mode="before")
    @classmethod
    def _parse_tcp_port_range(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        match = _TCP_PORT_RANGE_RE.match(value)
        if match is None:
            raise ValueError("GF_TCP_PORT_RANGE must be 'start-end', e.g. '20000-29999'")
        start, end = int(match.group(1)), int(match.group(2))
        if not (1 <= start <= 65535 and 1 <= end <= 65535 and start <= end):
            raise ValueError("GF_TCP_PORT_RANGE bounds must be 1-65535 with start <= end")
        return (start, end)

    @model_validator(mode="before")
    @classmethod
    def _default_dropin_dir(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        values = cast(dict[str, Any], data)
        if not values.get("dropin_dir") and values.get("data_dir") is not None:
            values["dropin_dir"] = Path(values["data_dir"]) / "dropin"
        return values


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # pydantic-settings fills fields from GF_* env
