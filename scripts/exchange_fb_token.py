from __future__ import annotations

import getpass
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    import requests  # type: ignore
except ImportError:  # pragma: no cover - fallback via urllib
    requests = None  # type: ignore


def _http_get_json(url: str, params: dict[str, str], secrets: list[str]) -> dict:
    """Execute a GET request returning parsed JSON while masking secrets on errors."""
    query = urllib.parse.urlencode(params)
    full_url = f"{url}?{query}"

    def _mask(msg: str) -> str:
        out = msg
        for sec in secrets:
            if sec:
                out = out.replace(sec, "***")
                enc = urllib.parse.quote(sec, safe="")
                if enc:
                    out = out.replace(enc, "***")
        return out

    try:
        if requests is not None:
            resp = requests.get(url, params=params, timeout=20)
            data = resp.json()
            if resp.status_code >= 400:
                raise RuntimeError(_mask(f"HTTP {resp.status_code}: {data}"))
            return data

        with urllib.request.urlopen(full_url, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if getattr(resp, "status", 200) >= 400:
                raise RuntimeError(_mask(f"HTTP {resp.status}: {data}"))
            return data
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(_mask(f"HTTP {err.code}: {raw}")) from None
    except Exception as exc:
        raise RuntimeError(_mask(str(exc))) from None


def main() -> int:
    print("=== Facebook Long-Lived Page Access Token Exchange ===")
    app_id = input("Facebook App ID: ").strip()
    app_secret = getpass.getpass("Facebook App Secret: ").strip()
    short_token = getpass.getpass("Short-Lived User Access Token: ").strip()
    graph_version = input("Graph API Version [v22.0]: ").strip() or "v22.0"

    if not app_id or not app_secret or not short_token:
        print("Error: App ID, App Secret, and Short-Lived User Token are required.", file=sys.stderr)
        return 1

    secrets = [app_secret, short_token]

    try:
        exchange_url = f"https://graph.facebook.com/{graph_version}/oauth/access_token"
        token_data = _http_get_json(
            exchange_url,
            {
                "grant_type": "fb_exchange_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": short_token,
            },
            secrets=secrets,
        )
        long_user_token = token_data.get("access_token")
        if not long_user_token:
            print("Error: Response did not contain an access_token.", file=sys.stderr)
            return 1

        secrets.append(long_user_token)

        accounts_url = f"https://graph.facebook.com/{graph_version}/me/accounts"
        pages_data = _http_get_json(
            accounts_url,
            {"access_token": long_user_token},
            secrets=secrets,
        )
    except RuntimeError as exc:
        print(f"Token exchange failed: {exc}", file=sys.stderr)
        return 1

    pages = pages_data.get("data", [])
    if not pages:
        print("No Facebook Pages found for this user token.")
        return 0

    print("\nManaged Facebook Pages (Page tokens derived from a Long-Lived User Token never expire):")
    for idx, page in enumerate(pages, start=1):
        print(f"\n[{idx}] {page.get('name', '(Unnamed Page)')}")
        print(f"    FB_PAGE_ID={page.get('id', '')}")
        print(f"    FB_PAGE_ACCESS_TOKEN={page.get('access_token', '')}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
