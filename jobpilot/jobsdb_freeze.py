"""Page observations loaded exclusively from local JobsDB JSON fixtures."""

import json
from pathlib import Path


class FrozenPages:
    """A list snapshot and the HTML and final URL of each recorded detail."""

    def __init__(self, snapshot):
        self.list_url = snapshot["list_url"]
        self.list_html = snapshot.get("list_html", "")
        self.cards = snapshot.get("cards", [])
        self._details = snapshot.get("details", {})

    @classmethod
    def load(cls, path):
        """Load a list snapshot, including any sibling detail fixtures it names."""
        path = Path(path)
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        details = snapshot.get("details", {})
        for filename in snapshot.get("detail_files", ()):
            ref = path.parent / filename
            if ref.resolve().parent != path.resolve().parent:
                raise ValueError("Frozen detail fixtures must be siblings of the list snapshot")
            detail = json.loads(ref.read_text(encoding="utf-8"))
            details[detail["url"]] = detail
        return cls({**snapshot, "details": details})

    def detail(self, url):
        return self._details[url]["html"]

    def detail_url(self, url):
        return self._details[url].get("final_url", url)
