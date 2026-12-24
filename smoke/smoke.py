"""Imports the installed wheel and drives it end to end against a mocked API."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import json
import sys
from pathlib import Path

import httpx

import parserkit

JOB = {
    "id": "job_0123456789abcdef",
    "status": "succeeded",
    "data": {"invoice_number": "INV-1"},
    "verification_status": "verified",
    "verification": {"status": "verified", "coverage": {"values": 1, "checked": 1}, "checks": []},
    "outputs": [],
}


def answer(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer pkit_live_smoke"
    assert request.headers["idempotency-key"]
    return httpx.Response(200, json=JOB)


async def answer_async(request: httpx.Request) -> httpx.Response:
    await request.aread()
    return answer(request)


def main() -> None:
    package = Path(parserkit.__file__).parent
    assert Path(sys.prefix) in package.parents, f"imported {package}, not the installed wheel"
    assert (package / "py.typed").is_file()

    client = parserkit.Parserkit("pkit_live_smoke", http_client=httpx.Client(transport=httpx.MockTransport(answer)))
    job = client.parse(b"%PDF-1.7", file_name="invoice.pdf", preset="invoice")
    assert job["verification_status"] == "verified"

    async def parse_async() -> parserkit.Job:
        transport = httpx.MockTransport(answer_async)
        async with parserkit.AsyncParserkit(
            "pkit_live_smoke", http_client=httpx.AsyncClient(transport=transport)
        ) as aio:
            return await aio.parse(file_url="https://example.com/invoice.pdf", preset="invoice")

    assert asyncio.run(parse_async())["id"] == JOB["id"]

    secret, timestamp = "whsec_smoke", 1_790_000_000
    body = json.dumps({"id": "evt_1", "type": "webhook.test", "created_at": "2026-10-29T00:00:00Z", "data": {}})
    signature = hmac.new(secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    event = parserkit.verify_webhook(body, f"t={timestamp},v1={signature}", secret, now=timestamp)
    assert event["type"] == "webhook.test"

    for module, extra in (("langchain", "langchain"), ("llama_index", "llama-index")):
        try:
            importlib.import_module(f"parserkit.{module}")
        except ImportError as error:
            assert f'pip install "parserkit[{extra}]"' in str(error)
        else:
            raise AssertionError(f"expected parserkit.{module} to need its extra")

    try:
        parserkit.Parserkit()
    except parserkit.ParserkitError as error:
        assert error.code == "MISSING_API_KEY"
    else:
        raise AssertionError("expected MISSING_API_KEY")

    print("smoke ok", parserkit.VERSION, sys.version.split()[0])


if __name__ == "__main__":
    main()
