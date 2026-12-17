import json
import os

from deck import sandbox
from deck.tools import execute


def test_background_hash_file():
    sandbox.set_owner(None)
    sandbox.set_session(None)
    path = os.path.abspath("workspace/bg_hash.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("hello")
    args, result = execute("hash_file", json.dumps({"path": "bg_hash.txt",
                                                    "background": True}))
    assert args.get("background") is True
    payload = json.loads(result)
    assert payload.get("job_id"), payload
    out = execute("job_output", json.dumps({"job_id": payload["job_id"],
                                            "wait": True, "timeout_ms": 3000}))[1]
    assert "sha256" in out.lower() or "sha256" in out
    try:
        os.unlink(path)
    except OSError:
        pass


def test_background_schema_added():
    spec = next(s for s in __import__("deck.tools", fromlist=["TOOLS"]).TOOLS
                if s["function"]["name"] == "read_pdf")
    assert "background" in spec["function"]["parameters"]["properties"]
