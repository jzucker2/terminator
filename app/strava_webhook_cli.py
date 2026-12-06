"""Manage the Strava push subscription (one per Strava app).

    python -m app.strava_webhook_cli list
    python -m app.strava_webhook_cli subscribe https://your-host/api/v1/strava/webhook
    python -m app.strava_webhook_cli delete <subscription_id>

The API must be running with STRAVA_WEBHOOK_ENABLED=true and reachable at the
callback URL, because Strava verifies it during `subscribe`.
"""

import argparse

from stravalib import Client

from app.core.config import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_sub = sub.add_parser("subscribe")
    p_sub.add_argument("callback_url")
    p_del = sub.add_parser("delete")
    p_del.add_argument("subscription_id", type=int)
    args = parser.parse_args()

    settings = get_settings()
    client = Client()
    client_id = settings.strava_client_id
    secret = settings.strava_client_secret.get_secret_value()
    if args.cmd == "list":
        for s in client.list_subscriptions(client_id=client_id, client_secret=secret):
            print(s.id, s.callback_url)
    elif args.cmd == "subscribe":
        if settings.strava_webhook_verify_token is None:
            raise SystemExit("Set STRAVA_WEBHOOK_VERIFY_TOKEN first")
        s = client.create_subscription(
            callback_url=args.callback_url,
            verify_token=settings.strava_webhook_verify_token.get_secret_value(),
            client_id=client_id,
            client_secret=secret,
        )
        print("created subscription", s.id)
    elif args.cmd == "delete":
        client.delete_subscription(
            subscription_id=args.subscription_id, client_id=client_id, client_secret=secret
        )
        print("deleted", args.subscription_id)


if __name__ == "__main__":
    main()
