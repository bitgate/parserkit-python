# parserkit

The official Python SDK for [Parserkit](https://parserkit.com). Send a PDF, scan, photo, email or spreadsheet and get JSON back, with every value checked: totals are recomputed, IBANs and VAT numbers are checksummed, and values are cross-read.

- Sync and async clients. One runtime dependency: `httpx`.
- Python 3.9+, fully typed (`py.typed`), with a `TypedDict` for every preset.
- Retries, idempotency, big-file uploads and waiting are handled for you.

Full API docs: https://parserkit.com/docs

## Install

```sh
pip install parserkit
```

## Quickstart

Create an API key in the dashboard and set it as `PARSERKIT_API_KEY`.

```python
from parserkit import Parserkit

client = Parserkit()
job = client.parse(file_url="https://example.com/invoice.pdf", preset="invoice")
print(job["verification_status"], job["data"]["grand_total"])
```

`parse` waits until the job is done. A failed job raises `JobFailedError` (see [Errors](#errors-and-retries)).

## Markdown

`client.markdown` turns any document into clean Markdown, ready for an LLM or a RAG index. Every number is checked against the page.

```python
result = client.markdown("annual-report.pdf")

print(result["markdown"])
for page in result["pages"]:
    print(page["page"], len(page["markdown"]), page["unconfirmed_numbers"])
```

Each page has:

| Field | Meaning |
| --- | --- |
| `page` | The page number, from 1. A workbook has one page per sheet; Word files, HTML and email text have one page in total. |
| `markdown` | The page's Markdown. |
| `header`, `footer` | The page's running header and footer, like a letterhead or a page number, or `None`. They are not part of `markdown`. |
| `unconfirmed_numbers` | The numbers we couldn't find in the page's own text. |

A paragraph or table that runs over a page end is whole in `result["markdown"]`; each page has its own part.

It takes the same sources as `parse`, a URL for example:

```python
result = client.markdown(file_url="https://example.com/annual-report.pdf")
```

Charts and photos come with a short description in words. Pass `describe_figures=False` to get only the text printed on the page. Both loaders below take it too.

A ZIP or an email with attachments gives several documents. `markdown` joins them, each under a `<!-- file: name -->` line, and `documents` has each one:

```python
from pathlib import Path

for document in client.markdown("october.zip")["documents"]:
    Path(f"{document['index']}.md").write_text(document["markdown"], encoding="utf-8")
```

`result["job"]` is the finished job, with its `output.md`, cost and warnings. To start a job and come back later, call `parse` with `mode="markdown"` and `wait=False` or a `webhook_url`.

### LangChain

```sh
pip install "parserkit[langchain]"
```

```python
from parserkit.langchain import ParserkitLoader

for document in ParserkitLoader("annual-report.pdf").lazy_load():
    print(document.metadata["page"], document.page_content)
```

You get one `Document` per page, blank pages left out, or one per file with `mode="single"`. The loader takes the same sources as `parse`, and `alazy_load` runs on the async client.

The metadata has `source`, `file_name`, `page`, `pages`, `verification_status`, `unconfirmed_numbers` (one string, like `1,204; 88`) and, when the page has them, `header` and `footer`.

### LlamaIndex

```sh
pip install "parserkit[llama-index]"
```

```python
from llama_index.core import SimpleDirectoryReader
from parserkit.llama_index import ParserkitReader

reader = ParserkitReader()
documents = reader.load_data("annual-report.pdf")

# Or a whole folder. Without raise_on_error, LlamaIndex skips the files that fail
extractor = {".pdf": reader, ".docx": reader, ".xlsx": reader}
documents = SimpleDirectoryReader("reports", file_extractor=extractor, raise_on_error=True).load_data()
```

You get one `Document` per page, blank pages left out, or one per file with `split_by_page=False`, with the metadata above. The LLM sees the file and page with each text; the rest stays in the metadata.

## Verification

Every job has a `verification_status`:

| Status | Meaning |
| --- | --- |
| `verified` | Every required value has at least one check and no check fails. |
| `partial` | Some required value has no check. |
| `unverified` | No value has a check, or verification did not run. |
| `discrepancy` | A check still fails after repair. Look at `verification["checks"]`. |

`job["verification"]` holds the details: `coverage` (how many required values carry a check), `checks` (math, checksums, barcodes), `repairs` and `math_balanced`. `job["documents"][i]["provenance"]` tells you the page, box and origin of each value.

### Invoices

```python
from typing import cast

from parserkit import InvoiceData, Parserkit

client = Parserkit()
job = client.parse("invoice.pdf", preset="invoice")

invoice = cast(InvoiceData, job["data"])
print(invoice["invoice_number"], invoice["vendor"]["name"], invoice["grand_total"], invoice["currency"])

if job["verification_status"] == "discrepancy":
    for check in job["verification"]["checks"]:
        if check["status"] == "fail":
            print(check["kind"], check["path"], "expected", check["expected"], "read", check["actual"])
```

### Receipts

```python
from parserkit import ReceiptData

job = client.parse("receipt.jpg", preset="receipt")
receipt = cast(ReceiptData, job["data"])

print(receipt["merchant"]["name"], receipt["total"], receipt["payment"]["card_last4"])
print("items add up:", job["verification"]["math_balanced"])
```

### Bank statements

Statements are checked line by line: the opening balance plus credits minus debits must reach the closing balance, and every running balance must follow.

```python
from parserkit import BankStatementData

job = client.parse("statement.pdf", preset="bank_statement")
statement = cast(BankStatementData, job["data"])

print(statement["account"]["iban"], statement["opening_balance"], statement["closing_balance"])
print(len(statement["transactions"]), "transactions,", job["verification_status"])

broken = [c for c in job["verification"]["checks"] if c["kind"] == "running_balance" and c["status"] == "fail"]
```

### Presets

| | |
|---|---|
| Bills and buying | `invoice`, `receipt`, `purchase_order`, `delivery_note`, `purchase_match`, `expense_report`, `utility_bill`, `telecom_bill`, `product_catalog`, `menu` |
| Banking | `bank_statement`, `bank_statement_analysis`, `bank_statement_profit_loss`, `check`, `merchant_statement`, `remittance_advice`, `royalty_statement` |
| Tax and payroll | `tax_form` (W-2, 1099, K-1), `w9`, `brokerage_1099`, `tax_return`, `pay_stub`, `timesheet` |
| Property | `rent_roll`, `operating_statement` (T12), `lease`, `closing_statement`, `deed`, `pay_application` |
| Insurance | `loss_run`, `insurance_policy`, `certificate_of_insurance`, `insurance_estimate` |
| Freight and customs | `bill_of_lading`, `rate_confirmation`, `fuel_receipt`, `commercial_invoice`, `packing_list`, `customs_entry` |
| Quality and safety | `safety_data_sheet`, `certificate_of_analysis`, `mill_test_report` |
| People | `resume`, `identity_document`, `transcript` |
| Anything else | `generic_table`, `other` |

Each one's data type is exported (`InvoiceData`, `PayStubData`, `LeaseData`, ...). Their fields are listed in the [docs](https://parserkit.com/docs/document-types).

### Any document

`preset="auto"` recognizes every document in the file and reads each as its own preset, also when one scan holds several. `renamed.zip` has the original files, named and sorted into folders.

```python
job = client.parse("scans.pdf", preset="auto")

for document in job["documents"]:
    print(document["preset"], document["name"], document["new_name"])
client.files.download_to(job, "sorted.zip", name="renamed.zip")
```

`rename_pattern` sets the names, like `"{date}_{from}_{number}"`. It works with every preset.

### Check invoices against orders

`preset="purchase_match"` takes orders, delivery notes and invoices together, in a ZIP or in one PDF, and lists what was billed too much, billed twice or never delivered.

```python
from parserkit import PurchaseMatchData

job = client.parse("march.zip", preset="purchase_match", tolerance={"price_percent": 1})

for document in job["documents"]:
    for finding in cast(PurchaseMatchData, document["data"])["findings"]:
        print(document["name"], finding["finding"], finding["overcharge"], finding["message"])
```

### Book and pay invoices

An invoice job writes import files for the accounting programs that fit its country and currency. With `payer` it also writes `sepa-payments.xml`, which pays the euro invoices from your account, and with `datev` a DATEV booking batch.

```python
job = client.parse("bills.zip", preset="invoice", payer={"name": "Acme GmbH", "iban": "DE89370400440532013000"})
client.files.download_to(job, "payments.xml", name="sepa-payments.xml")
```

### Your own schema

Pass a JSON Schema inline, or save one with `client.schemas.create` and pass its `schema_id`.

```python
job = client.parse(
    file_url="https://example.com/packing-list.pdf",
    schema={
        "type": "object",
        "properties": {
            "order_number": {"type": ["string", "null"]},
            "ship_date": {"type": ["string", "null"], "format": "date"},
        },
        "required": ["order_number", "ship_date"],
    },
    field_rules=[{"field": "ship_date", "transform": "iso_date", "day_first": True}],
)
```

`client.schemas.from_sample("sample.pdf")` proposes a schema from one sample document.

### Split and redact

`mode="split"` cuts a pile of scanned documents into one PDF per document, named by type, date and sender, plus `index.xlsx` and `documents.zip`. `mode="redact"` burns black boxes over SSNs, tax IDs, account, card and routing numbers, IBANs, birth dates, names, addresses, phone numbers and emails, and rebuilds the PDF so nothing survives under the boxes. Neither takes a preset or schema.

```python
from typing import cast

from parserkit import RedactData, SplitData

split = client.parse("scans.pdf", mode="split")
for part in cast(SplitData, split["data"])["parts"]:
    client.files.download_to(split, f"split/{part['file']}", name=part["file"])

redacted = client.parse("statement.pdf", mode="redact", redact_categories=["ssn", "account_number", "name"])
client.files.download_to(redacted, "statement-redacted.pdf", name="redacted.pdf")
print(cast(RedactData, redacted["data"])["categories"])
```

### PDF/A, accessibility and edit checks

These modes take one PDF of up to 250 pages and no preset:

| `mode` | What you get |
|---|---|
| `pdfa` | `pdfa.pdf` as PDF/A-2b, checked with veraPDF, looking the way the original does |
| `pdfa_check` | what keeps the file from being PDF/A, free |
| `remediate` | `remediated.pdf`, tagged to pass PDF/UA-1, with alt texts |
| `accessibility_check` | the file's PDF/UA-1 failures, free |
| `edit_check` | signs that the PDF was edited, each with its page and place |

```python
from typing import cast

from parserkit import EditCheckData

archived = client.parse("brief.pdf", mode="pdfa")
client.files.download_to(archived, "brief-pdfa.pdf", name="pdfa.pdf")

checked = client.parse("payslip.pdf", mode="edit_check")
for sign in cast(EditCheckData, checked["data"])["signs"]:
    print(sign["strength"], sign["title"], sign["pages"])
```

## Files and uploads

`file` takes a path (`str` or `pathlib.Path`), `bytes`, or a file opened in binary mode. Files up to 25 MB (25,000,000 bytes) go straight into the request. Bigger files are sent to a signed upload link first; `parse` does this for you, streaming from disk when you pass a path. The API takes up to 100 MB (100,000,000 bytes) per file and answers 413 `FILE_TOO_LARGE` for a bigger upload. Your key's daily upload allowance also applies; past it the API answers `RATE_LIMITED` with a `Retry-After` until midnight UTC.

```python
job = client.parse("scan.tiff", preset="generic_table")
```

To upload once and parse later:

```python
uploaded = client.uploads.upload("archive.zip")
job = client.parse(upload_id=uploaded["upload_id"], preset="invoice")
```

An upload link takes one file. If it already holds one (409 `UPLOAD_ALREADY_RECEIVED`, say after a lost answer), the upload counts as done only when the file's sha256 matches what was sent; otherwise that error is raised. A link still busy with another PUT (409 `CONFLICT`) is retried with backoff, and an expired link (410 `UPLOAD_EXPIRED`) is raised at once.

## Waiting and jobs

`parse` waits up to 15 minutes by default (`wait_timeout`, in seconds). To start a job and come back later:

```python
started = client.parse(file_url=file_url, preset="invoice", wait=False)
# ...
job = client.jobs.wait(started["id"])
```

- `wait=False` sends `?wait=0`, so the API answers at once; `wait_s` is ignored then.
- `jobs.get(job_id)` returns the job in any state, a failed one included.
- `jobs.wait(job_id)` raises `JobFailedError` if it fails and `WaitTimeoutError` (with the last snapshot in `error.job`) if time runs out.
- `jobs.list(status="succeeded")` walks every page as you iterate.
- A job answer may be up to 72 MB (`MAX_JOB_RESPONSE_BYTES`); every other answer is capped at 10 MB (`MAX_RESPONSE_BYTES`).

### Big results

When the data is too big to send inline, a succeeded job has `data_omitted` set: `data`, `verification` and each document's `data`, `provenance` and `verification` are `None`, and `data_url` links to them. `jobs.load_data` fetches them and returns the job as if they had come inline; a job with inline data comes back as it is.

```python
job = client.jobs.load_data(job)
print(job["data"])  # None when the job has more than one document; see job["documents"]
```

The link is signed: an expired or rejected one is refreshed through `jobs.get` once, and a refreshed job that carries its data inline comes back as it is. `DATA_UNAVAILABLE` means the data cannot be had: no link, a link still expired after the refresh, or data that does not match the job's documents.

### Downloads

A parse writes `output.json`, `output.xlsx` and `output.csv`, plus `searchable.pdf` when pages were scanned. Statements, invoices and many other presets add files for the programs they go into, like `quickbooks.qbo`, `xero.csv` or `mt940.sta`: `job["outputs"]` lists what a job wrote, and the [docs](https://parserkit.com/docs/exports) list them all. They come as signed links. Treat them like secrets.

```python
data = client.files.download(job, "output.xlsx")  # a bytearray
client.files.download_to(job, "exports/xero.csv", name="xero.csv")
```

`download_to` writes to a temporary file next to the target and renames it when complete. The file is created readable and writable by your user only (mode `0600`), and missing directories for your user only (mode `0700`), since outputs hold statements and invoices. An expired link is refreshed through `jobs.get` once.

A download must be exactly the size its output lists (`bytes`): a longer or shorter body raises `INVALID_RESPONSE`, and `download_to` removes the temporary file. `max_download_bytes` (128 MiB by default) caps every download: an output that lists a bigger size raises `FILE_TOO_LARGE` before any request, and one that lists no size stops there.

## Async

`AsyncParserkit` has the same methods; await them, and use `async for` on lists.

```python
import asyncio

from parserkit import AsyncParserkit


async def main() -> None:
    async with AsyncParserkit() as client:
        job = await client.parse("invoice.pdf", preset="invoice")
        async for schema in client.schemas.list():
            print(schema["name"])


asyncio.run(main())
```

## Webhooks

Pass `webhook_url` to `parse` (or set one on an inbox) and Parserkit posts `job.succeeded`, `job.discrepancy_flagged` and `job.failed` events. Check the signature against the raw body before you trust it.

FastAPI:

```python
import os

from fastapi import FastAPI, HTTPException, Request, Response
from parserkit import WebhookVerificationError, verify_webhook

app = FastAPI()


@app.post("/webhooks/parserkit")
async def parserkit_webhook(request: Request) -> Response:
    try:
        event = verify_webhook(
            await request.body(), request.headers.get("Parserkit-Signature"), os.environ["PARSERKIT_WEBHOOK_SECRET"]
        )
    except WebhookVerificationError:
        raise HTTPException(400, "bad signature") from None
    if event["type"] == "job.succeeded":
        print(event["data"]["id"], event["data"]["verification_status"])
    return Response(status_code=204)
```

Flask:

```python
import os

from flask import Flask, abort, request
from parserkit import WebhookVerificationError, verify_webhook

app = Flask(__name__)


@app.post("/webhooks/parserkit")
def parserkit_webhook():
    try:
        event = verify_webhook(
            request.get_data(), request.headers.get("Parserkit-Signature"), os.environ["PARSERKIT_WEBHOOK_SECRET"]
        )
    except WebhookVerificationError:
        abort(400)
    # handle the event
    return "", 204
```

While you rotate the secret, pass both: `verify_webhook(body, header, [new_secret, old_secret])`. A signature whose timestamp is more than 5 minutes before or after your clock is rejected; change that with `tolerance=seconds`. The same event can arrive more than once, with the same `id`; use it to skip repeats.

## Inboxes

An inbox is an email address. Mail sent or forwarded to it is parsed with your preset or schema. Inboxes need the Pro plan.

```python
inbox = client.inboxes.create(
    preset="invoice",
    allowed_domains=["supplier.com"],
    webhook_url="https://example.com/webhooks/parserkit",
)
print(f"Forward invoices to {inbox['address']}")
```

When you set up forwarding, Gmail and Outlook send a confirmation mail first. Its code or link shows up in `inbox["last_verification"]` (and as an `inbox.verification_received` webhook). Mail from senders you did not allow is listed by `client.inboxes.events(inbox["id"])`.

## Password-protected files

Pass `password`, or save passwords in the vault (Pro) and Parserkit tries them on locked files:

```python
client.vault.passwords.create(label="Bank statements", password="s3cret")
```

## Errors and retries

Every error is a `ParserkitError` with `code`, `message`, `status` (`None` when no HTTP answer came back) and `request_id` (the answer's `Request-Id`, also at the end of the message; quote it to support).

```python
from parserkit import JobFailedError, ParserkitError

try:
    client.parse(file_url=file_url, preset="invoice")
except JobFailedError as error:
    print(error.code, error.job["id"])  # e.g. PASSWORD_REQUIRED, CORRUPT_FILE, TOO_MANY_PAGES
except ParserkitError as error:
    if error.code != "INSUFFICIENT_CREDIT":
        raise
    print(error.details.get("billing_url"))
```

- Reads, deletes, uploads, `parse` and `schemas.from_sample` are retried up to 3 times (`max_retries`) on 408, 429, a 5xx other than 501, or a network error, with exponential backoff and jitter.
- `parse` and `schemas.from_sample` send an `Idempotency-Key` and reuse it across their retries, so a retry never runs or bills a job twice. Pass `idempotency_key=` to keep it stable across your own retries too.
- Creating or updating a schema, inbox or vault password sends no key and is retried only on 429, because the API cannot tell a repeat from a new request. If you retry one yourself after a lost answer, a schema name or inbox address that already exists answers 409 `CONFLICT`.
- `Retry-After` is honoured up to 60 seconds. A longer one means a daily cap; the error is raised at once with `error.retry_after` set.
- Other 4xx answers are not retried. `INVALID_REQUEST` and `INVALID_SCHEMA` list what is wrong in `error.issues`.
- Redirects are never followed. Signed upload and download links are only fetched over https from `files.parserkit.com` or the API host (see `file_hosts`), and never get the API key. The SDK strips the query from every file-host URL in `httpx` log lines, and the key, every URL query and any `user:password@` in a URL from the text of any answer (request ids included) that becomes an error.

## Options

```python
client = Parserkit(
    api_key="pkit_live_...",  # defaults to PARSERKIT_API_KEY
    base_url="https://api.parserkit.com",  # https, or http on localhost
    timeout=60.0,  # seconds per attempt; long polls and file transfers get more
    max_retries=3,  # at most 10
    max_download_bytes=134_217_728,  # cap for every download
    file_hosts=["files.parserkit.com", "api.parserkit.com"],  # hosts signed links may use; default_file_hosts(base_url)
    http_client=httpx.Client(proxy="http://proxy.internal:3128"),  # your own client, for proxies or custom TLS
)
```

Every method takes `timeout` and `max_retries` keyword arguments for that call. Close the client with `client.close()` or use it as a context manager; a client you pass in yourself is left open.

Requests made through your own `http_client` pass its transport, proxies, TLS settings and event hooks, which all see the `Authorization` header and the signed links, so trust them like the key. Its cookie jar keeps any cookie the API or a file host sets. Its `auth`, `base_url`, `headers`, `params`, `cookies`, `timeout` and `follow_redirects` are never applied.

## License

MIT
