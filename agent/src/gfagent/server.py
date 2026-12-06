import sys

import uvicorn
from pydantic import ValidationError

from gfagent.config import Settings
from gfagent.main import create_app


def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]  # pydantic-settings fills fields from GF_AGENT_* env
    except ValidationError as exc:
        # A refusal to start, never an open agent. Only the variable and the message are
        # printed, never the input: the offending value could be the secret.
        print("gfagent: refusing to start, invalid configuration:", file=sys.stderr)
        for error in exc.errors():
            print(f"  GF_AGENT_{str(error['loc'][0]).upper()}: {error['msg']}", file=sys.stderr)
        raise SystemExit(1) from None
    # `proxy_headers=False`: the audited peer is the socket peer, never a forwarded address.
    uvicorn.run(create_app(settings), host=settings.listen_host, proxy_headers=False)
