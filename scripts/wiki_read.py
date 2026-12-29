"""Read one Confluence page using a Lenovo-local Wiki token."""

import argparse
import http.client
import json
import os
import re
import sys
from contextlib import closing


class WikiError(Exception):
    pass


def read_page(page_id):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", page_id):
        raise WikiError("Invalid page ID")
    token = os.environ.get("T_WIKI_TOKEN", "")
    if not re.fullmatch(r"[!-~]+", token):
        raise WikiError("Missing or invalid T_WIKI_TOKEN")

    with closing(http.client.HTTPSConnection("wiki.tcsbank.ru", timeout=20)) as conn:
        conn.request(
            "GET",
            f"/rest/api/content/{page_id}?expand=body.storage",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with conn.getresponse() as response:
            if response.status != 200:
                raise WikiError(f"Wiki HTTP {response.status}")
            data = json.loads(response.read())

    title = data["title"]
    storage = data["body"]["storage"]["value"]
    if (data["id"] != page_id or data["type"] != "page"
            or not isinstance(title, str) or not isinstance(storage, str)):
        raise WikiError("Unexpected Wiki page")
    return {"id": page_id, "title": title, "storage": storage}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("page_id", help="Positive decimal Confluence page ID")
    args = parser.parse_args()
    try:
        page = read_page(args.page_id)
    except (WikiError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError) as error:
        # Never echo HTTP bodies, headers or exception details from the transport.
        message = str(error) if isinstance(error, WikiError) else "Wiki request or response failed"
        print(message, file=sys.stderr)
        return 1
    print(json.dumps(page))
    return 0


if __name__ == "__main__":
    sys.exit(main())
