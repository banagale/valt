"""Check the JSON request examples against the server's request models."""

import json
import re
from pathlib import Path

from valt.server.routers.account import AccountUpdateRequest
from valt.server.schemas import ApiKeyCreate, LoginRequest, RegisterRequest, SyncPushRequest

REFERENCE = Path(__file__).resolve().parents[1] / "docs" / "api-reference.md"


def test_documented_request_bodies() -> None:
    models = {
        "POST /api/v1/auth/register": RegisterRequest,
        "POST /api/v1/auth/login": LoginRequest,
        "POST /api/v1/auth/api-keys": ApiKeyCreate,
        "POST /api/v1/sync/push": SyncPushRequest,
        "PATCH /api/v1/account": AccountUpdateRequest,
    }
    sections = re.split(r"^### (.+)\n", REFERENCE.read_text(encoding="utf-8"), flags=re.MULTILINE)
    seen = set()
    for heading, section in zip(sections[1::2], sections[2::2], strict=True):
        if "**Request body**" not in section:
            continue
        blocks = re.findall(r"^\*\*Request body\*\*\s*^```json\n(.*?)^```", section, re.MULTILINE | re.DOTALL)
        assert blocks, heading
        for block in blocks:
            models[heading].model_validate(json.loads(block))
        seen.add(heading)
    assert seen == models.keys()


def test_documented_curl_login_body() -> None:
    reference = REFERENCE.read_text(encoding="utf-8")
    body = re.search(r"TOKEN=\$\(curl[^\n]+/api/v1/auth/login[^\n]*\n[^\n]*\n\s+-d '([^']+)'", reference)
    assert body is not None
    LoginRequest.model_validate(json.loads(body[1]))
