import json
import os
import time
import requests

# --- Configuration ---
H1_USERNAME = os.environ["H1_USERNAME"]
H1_API_TOKEN = os.environ["H1_API_TOKEN"]
DISCORD_WEBHOOK = os.environ["DISCORD_WEBHOOK"]
STATE_FILE = "h1_all_scopes.json"
ONLY_BOUNTY_PROGRAMS = True

SESSION = requests.Session()
SESSION.auth = (H1_USERNAME, H1_API_TOKEN)
SESSION.headers.update({"Accept": "application/json"})


def api_get(url, params=None):
    """GET helper with automatic 429 rate-limit backoff."""
    while True:
        r = SESSION.get(url, params=params, timeout=20)
        if r.status_code == 429:
            retry_after = int(r.headers.get("Retry-After", 15))
            time.sleep(retry_after)
            continue
        r.raise_for_status()
        return r.json()


def get_all_programs():
    """Fetch all public + invited private program handles."""
    url = "https://api.hackerone.com/v1/hackers/programs"
    params = {"page[size]": 100}
    handles = []

    while url:
        data = api_get(url, params=params)
        params = None  # 'next' link already includes query params
        for item in data.get("data", []):
            attrs = item.get("attributes", {})
            if ONLY_BOUNTY_PROGRAMS and not attrs.get("offers_bounties", False):
                continue
            handles.append(attrs["handle"])
        url = data.get("links", {}).get("next")
    return handles


def get_program_scope(handle):
    """Fetch structured scopes for a single program."""
    url = f"https://api.hackerone.com/v1/hackers/programs/{handle}/structured_scopes"
    params = {"page[size]": 100}
    scopes = {}

    while url:
        time.sleep(1.3)  # Stay safely under the 50 req/min structured_scopes limit
        data = api_get(url, params=params)
        params = None
        for item in data.get("data", []):
            attrs = item.get("attributes", {})
            scopes[attrs["asset_identifier"]] = {
                "type": attrs.get("asset_type"),
                "bounty": attrs.get("eligible_for_bounty"),
                "submission": attrs.get("eligible_for_submission"),
            }
        url = data.get("links", {}).get("next")
    return scopes


def send_discord(message):
    """Send alert to Discord, splitting if over 2000 chars."""
    for i in range(0, len(message), 1900):
        requests.post(DISCORD_WEBHOOK, json={"content": message[i : i + 1900]}, timeout=10)
        time.sleep(0.5)


def main():
    previous = {}
    first_run = not os.path.exists(STATE_FILE)
    if not first_run:
        with open(STATE_FILE, "r") as f:
            previous = json.load(f)

    current = {}
    handles = get_all_programs()
    print(f"Scanning {len(handles)} programs...")

    for handle in handles:
        try:
            current[handle] = get_program_scope(handle)
        except Exception as e:
            print(f"[!] Skipping {handle}: {e}")
            if handle in previous:
                current[handle] = previous[handle]  # Preserve old state on transient error

    if first_run:
        with open(STATE_FILE, "w") as f:
            json.dump(current, f, indent=2)
        print(f"Baseline saved for {len(current)} programs.")
        return

    # Compare changes
    for handle, assets in current.items():
        if handle not in previous:
            send_discord(f"🆕 **New Program Available:** `{handle}` ({len(assets)} assets)")
            continue

        old_assets = previous[handle]
        added = set(assets.keys()) - set(old_assets.keys())
        removed = set(old_assets.keys()) - set(assets.keys())

        if added or removed:
            msg = f"🚨 **Scope Update: `{handle}`**\n"
            if added:
                msg += "**Added:**\n" + "\n".join(
                    f"+ `{a}` (Bounty: {assets[a]['bounty']})" for a in sorted(added)
                ) + "\n"
            if removed:
                msg += "**Removed:**\n" + "\n".join(f"- `{r}`" for r in sorted(removed))
            send_discord(msg)

    with open(STATE_FILE, "w") as f:
        json.dump(current, f, indent=2)


if __name__ == "__main__":
    main()
