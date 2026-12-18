import base64
import json
import os
import time
import requests

# --- Configuration ---
H1_USERNAME = os.environ["H1_USERNAME"]
H1_API_TOKEN = os.environ["H1_API_TOKEN"]
DISCORD_WEBHOOK = os.environ["DISCORD_WEBHOOK"]

# Where the state snapshot lives: a SEPARATE (private) repo, read/written
# via the GitHub Contents API, so the code repo never holds target data.
DATA_REPO = os.environ["DATA_REPO"]                # e.g. "yashberzerk-stack/h1-scope-data"
DATA_REPO_TOKEN = os.environ["DATA_REPO_TOKEN"]    # fine-grained PAT, Contents: Read & write, scoped to DATA_REPO only
DATA_FILE_PATH = os.environ.get("DATA_FILE_PATH", "h1_all_scopes.json")
DATA_BRANCH = os.environ.get("DATA_BRANCH", "main")

ONLY_BOUNTY_PROGRAMS = True

SESSION = requests.Session()
SESSION.auth = (H1_USERNAME, H1_API_TOKEN)
SESSION.headers.update({"Accept": "application/json"})

GH_SESSION = requests.Session()
GH_SESSION.headers.update(
    {
        "Authorization": f"Bearer {DATA_REPO_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
)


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


def load_remote_state():
    """Fetch the current state file from the private data repo.

    Returns (data_dict, sha_or_None). sha is None only if the file truly
    doesn't exist yet (first-ever run) -- make sure you seeded it instead.

    GitHub's Contents API only inlines base64 content for files under ~1MB;
    larger files come back with an empty "content" field. So we fetch the
    sha via the normal JSON response, then fetch the actual bytes via the
    raw media type, which works regardless of file size.
    """
    url = f"https://api.github.com/repos/{DATA_REPO}/contents/{DATA_FILE_PATH}"

    meta = GH_SESSION.get(url, params={"ref": DATA_BRANCH}, timeout=20)
    if meta.status_code == 404:
        return {}, None
    meta.raise_for_status()
    sha = meta.json()["sha"]

    raw = GH_SESSION.get(
        url,
        params={"ref": DATA_BRANCH},
        headers={"Accept": "application/vnd.github.raw+json"},
        timeout=20,
    )
    raw.raise_for_status()
    return json.loads(raw.text), sha


def save_remote_state(data, sha):
    """Create or update the state file in the private data repo."""
    url = f"https://api.github.com/repos/{DATA_REPO}/contents/{DATA_FILE_PATH}"
    body = {
        "message": "Update scope snapshot",
        "content": base64.b64encode(json.dumps(data, indent=2).encode("utf-8")).decode("ascii"),
        "branch": DATA_BRANCH,
    }
    if sha:
        body["sha"] = sha
    r = GH_SESSION.put(url, json=body, timeout=20)
    r.raise_for_status()


def main():
    previous, sha = load_remote_state()
    first_run = sha is None and not previous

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
        save_remote_state(current, sha)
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

    save_remote_state(current, sha)


if __name__ == "__main__":
    main()
