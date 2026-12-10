"""Manage the Strava push subscription (one per Strava app).

    python -m app.strava_webhook_cli list
    python -m app.strava_webhook_cli subscribe https://your-host
    python -m app.strava_webhook_cli delete <subscription_id>

`subscribe` takes the app's public address and subscribes Strava to its webhook,
<address>/api/v1/strava/webhook/<STRAVA_WEBHOOK_VERIFY_TOKEN>. The API must be running with
STRAVA_WEBHOOK_ENABLED=true and reachable there, because Strava checks it while subscribing.
Nothing printed shows the token.
"""

import argparse
import re
from urllib.parse import urlsplit

from stravalib import Client, exc

from app.core.config import WEBHOOK_TOKEN, Settings, get_settings


def callback_url(settings: Settings, address: str) -> tuple[str, str]:
    """The webhook's address under the app's public `address` (https://host[/path]), and the
    token in it."""
    token = settings.strava_webhook_verify_token
    if token is None or not WEBHOOK_TOKEN.fullmatch(token.get_secret_value()):
        raise SystemExit(
            "Set STRAVA_WEBHOOK_VERIFY_TOKEN first: at least 16 letters, digits, - or _ "
            "(python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN prints one)"
        )
    parts = urlsplit(address)
    if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment:
        raise SystemExit(
            f"Expected the app's https:// address, like https://example.com: {address}"
        )
    if "/strava/webhook" in parts.path:
        raise SystemExit("Give the app's address only: the webhook's path is added to it")
    value = token.get_secret_value()
    return f"{address.rstrip('/')}{settings.api_v1_prefix}/strava/webhook/{value}", value


def shown(url: str) -> str:
    """`url` with a webhook token hidden."""
    return re.sub(r"(/strava/webhook/)[^/?]+", r"\1***", url)


def parser() -> argparse.ArgumentParser:
    """The command line (the docs' Commands page is written from it)."""
    parser = argparse.ArgumentParser(
        prog="python -m app.strava_webhook_cli", description=(__doc__ or "").splitlines()[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List the Strava app's subscription (its address hidden)")
    p_sub = sub.add_parser(
        "subscribe", help="Subscribe the Strava app to the webhook and print the id"
    )
    p_sub.add_argument("address", help="the app's public https:// address")
    p_del = sub.add_parser("delete", help="Delete a subscription")
    p_del.add_argument("subscription_id", type=int, help="its id, from list")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)

    settings = get_settings()
    client = Client()
    client_id = settings.strava_client_id
    secret = settings.strava_client_secret.get_secret_value()
    if args.cmd == "list":
        for s in client.list_subscriptions(client_id=client_id, client_secret=secret):
            print(s.id, shown(str(s.callback_url)))
    elif args.cmd == "subscribe":
        url, token = callback_url(settings, args.address)
        try:
            s = client.create_subscription(
                callback_url=url,
                verify_token=token,
                client_id=client_id,
                client_secret=secret,
            )
        except exc.Fault as e:  # Strava's answer can quote the address, token and all
            refused = str(e).replace(token, "***")
            raise SystemExit(f"Strava refused the subscription: {refused}") from None
        print("created subscription", s.id, "for", shown(url))
    elif args.cmd == "delete":
        client.delete_subscription(
            subscription_id=args.subscription_id, client_id=client_id, client_secret=secret
        )
        print("deleted", args.subscription_id)


if __name__ == "__main__":
    main()
