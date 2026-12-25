from __future__ import annotations

import os
from typing import IO, Any, Dict, List, Literal, Optional, TypedDict, Union

from ._presets import Preset

JobPreset = Union[Preset, Literal["auto"]]
"""What a job reads its documents as: one preset, or "auto", which recognizes each document and reads it as its own."""
JobStatus = Literal["queued", "running", "succeeded", "failed"]
JobSource = Literal["api", "inbox", "sample", "workbench", "mcp", "tool", "upload_link"]
PdfMode = Literal["remediate", "accessibility_check", "pdfa", "pdfa_check", "edit_check"]
"""remediate and accessibility_check are about PDF/UA-1, pdfa and pdfa_check about PDF/A, and edit_check looks for
signs that a PDF was edited. The two checks are free."""
JobMode = Union[Literal["parse", "schema_from_sample", "split", "redact", "markdown"], PdfMode]
ParseMode = Union[Literal["parse", "split", "redact", "markdown"], PdfMode]
FileKind = Literal[
    "pdf", "image", "tiff", "heic", "docx", "xlsx", "csv", "html", "text", "xml", "bank_file", "eml", "msg", "zip"
]
DocumentOrigin = Literal["file", "attachment", "body", "zip_entry"]
VerificationStatus = Literal["verified", "partial", "unverified", "discrepancy"]
OutputName = Union[
    Literal[
        "output.json",
        "output.xlsx",
        "output.csv",
        "output.md",
        "searchable.pdf",
        "renamed.zip",
        "rename-list.csv",
        "quickbooks.csv",
        "quickbooks.qbo",
        "quickbooks-desktop.iif",
        "xero.csv",
        "statement.ofx",
        "quicken.qfx",
        "quicken.qif",
        "mt940.sta",
        "camt053.xml",
        "statement.cod",
        "norma43.n43",
        "cfonb120.txt",
        "datev-bank.csv",
        "kashflow.csv",
        "zoho-bills.csv",
        "sage50.csv",
        "myob-purchases.txt",
        "EXTF_Buchungsstapel.csv",
        "FRE.xlsx",
        "IVS.xlsx",
        "sepa-payments.xml",
        "trades.txf",
        "cash-flow.csv",
        "cash-flow.json",
        "profit-and-loss.csv",
        "profit-and-loss.json",
        "expense-report.pdf",
        "expense-report.json",
        "match.json",
        "deliveries.csv",
        "deeds.csv",
        "traverse.txt",
        "cape-declaration.csv",
        "ieepa-duties.csv",
        "usage.csv",
        "netsuite.csv",
        "adp-run.csv",
        "iris-1099-nec.csv",
        "form-8949.csv",
        "drake-8949.csv",
        "ezlynx-vehicles.csv",
        "ezlynx-locations.csv",
        "hawksoft-vehicles.csv",
        "watchmycover.csv",
        "loadai-loads.csv",
        "ifta-fuel.csv",
        "geotab-fuel.csv",
        "customs-lines.csv",
        "extensiv-receipt.txt",
        "textura-sov.csv",
        "shopify.csv",
        "woocommerce.csv",
        "square.csv",
        "chemical-inventory.csv",
        "cers-inventory.csv",
        "resume.docx",
        "resume-anonymous.docx",
        "resumes.zip",
        "xrechnung.xml",
        "zugferd.pdf",
        "factur-x.pdf",
        "peppol.xml",
        "e-invoices.zip",
        "redacted.pdf",
        "redactions.csv",
        "index.xlsx",
        "documents.zip",
        "remediated.pdf",
        "accessibility-report.json",
        "pdfa.pdf",
        "pdfa-report.json",
        "edit-report.pdf",
        "edit-report.json",
    ],
    str,
]
"""A parse writes output.json, output.xlsx and output.csv; the other files depend on the preset, the country and the
options. A split also names one PDF per document (01-invoice-2024-05-01-acme-corp.pdf) and preview-01.jpg and on, and
e_invoice one file per invoice when there are several."""
RedactCategory = Literal[
    "ssn",
    "tax_id",
    "account_number",
    "card_number",
    "routing_number",
    "iban",
    "birth_date",
    "name",
    "address",
    "phone",
    "email",
]
SplitDocumentType = Literal[
    "invoice",
    "receipt",
    "bank_statement",
    "credit_card_statement",
    "letter",
    "form",
    "contract",
    "tax_form",
    "payslip",
    "purchase_order",
    "bill_of_lading",
    "id_document",
    "check",
    "other",
]
WebhookStatus = Literal["pending", "delivered", "failed"]
FieldOrigin = Literal["text", "table", "vision", "repair", "barcode", "rule", "derived"]
FieldCheck = Literal["math", "checksum", "text", "ocr", "agreement"]
CheckKind = Literal[
    "sum",
    "line_total",
    "balance",
    "running_balance",
    "iban",
    "aba_routing",
    "luhn",
    "iso6346",
    "rf_reference",
    "swiss_qr_reference",
    "eu_vat",
    "us_ein",
    "cas_number",
    "vin",
    "gtin",
    "cusip",
    "mrz",
    "barcode",
    "schema",
    "sign",
    "debit_credit",
]
CheckStatus = Literal["pass", "fail", "skipped"]
BarcodePayload = Literal["epc_qr", "swiss_qr", "zatca_tlv", "pdf417", "ean_upc", "other"]

FileInput = Union[str, "os.PathLike[str]", bytes, bytearray, memoryview, IO[bytes]]
"""A path, the file's bytes, or a binary file object."""


class JobOutput(TypedDict):
    name: OutputName
    #: Signed download link. Treat it as a secret; it expires at expires_at.
    url: str
    bytes: int
    expires_at: str


class JobFile(TypedDict):
    name: Optional[str]
    bytes: Optional[int]
    kind: Optional[FileKind]


class _JobDuplicate(TypedDict):
    job_id: str
    match_type: Literal["exact", "semantic"]


class JobDuplicate(_JobDuplicate, total=False):
    #: True for an exact duplicate whose earlier result was outdated, parsed again at no cost.
    reparsed: bool


class JobError(TypedDict):
    code: str
    message: str


class JobSummary(TypedDict):
    id: str
    status: JobStatus
    source: JobSource
    mode: JobMode
    preset: Optional[JobPreset]
    schema_id: Optional[str]
    inbox_id: Optional[str]
    file: JobFile
    pages: Optional[int]
    digital_pages: Optional[int]
    ocr_pages: Optional[int]
    repaired_fields: Optional[int]
    cost_usd: float
    #: The worst status across the job's documents.
    verification_status: Optional[VerificationStatus]
    duplicate: Optional[JobDuplicate]
    outputs: List[JobOutput]
    webhook_status: Optional[WebhookStatus]
    error: Optional[JobError]
    metadata: Optional[Dict[str, str]]
    created_at: str
    started_at: Optional[str]
    finished_at: Optional[str]


class _FieldProvenance(TypedDict):
    page: Optional[int]
    #: [x0, y0, x1, y1], each 0..1 of the page width or height.
    bbox: Optional[List[float]]
    band: Optional[List[float]]
    row: Optional[int]
    line: Optional[int]
    origin: FieldOrigin
    confidence: float
    #: The checks this value passed.
    checks: List[FieldCheck]


class FieldProvenance(_FieldProvenance, total=False):
    #: A field rule changed the value.
    by_rule: Literal[True]
    #: The page prints no year for this date, so it got the most likely one.
    year_assumed: Literal[True]
    #: The row prints no date and repeats the one at this path.
    inherited_from: str
    #: Something is printed here that could not be read, so the value is None.
    unread: Literal[True]


class VerificationCheck(TypedDict):
    kind: CheckKind
    #: The path the check judges.
    path: Optional[str]
    #: Every path the check read, in order.
    fields: List[str]
    status: CheckStatus
    expected: Union[float, str, None]
    actual: Union[float, str, None]
    difference: Optional[float]
    page: Optional[int]
    message: str


class Repair(TypedDict):
    page: int
    bbox: Optional[List[float]]
    band: Optional[List[float]]
    path: str
    before: Union[str, float, None]
    after: Union[str, float, None]
    tier: Literal["lite", "flash", "argon"]
    accepted: bool


class BarcodeMatch(TypedDict):
    field: str
    path: str
    status: Literal["match", "mismatch"]


class BarcodeRead(TypedDict):
    format: str
    payload: BarcodePayload
    page: Optional[int]
    bbox: Optional[List[float]]
    text: str
    fields: Dict[str, str]
    matches: List[BarcodeMatch]


class Coverage(TypedDict):
    #: Required non-null values.
    values: int
    #: How many of them carry at least one field check.
    checked: int


class Verification(TypedDict):
    status: VerificationStatus
    math_balanced: Optional[bool]
    coverage: Coverage
    checks: List[VerificationCheck]
    repairs: List[Repair]
    barcodes: List[BarcodeRead]


class JobWarning(TypedDict):
    code: str
    message: str
    document: Optional[int]
    page: Optional[int]


class DocumentDuplicate(TypedDict):
    job_id: str
    match_type: Literal["semantic"]


EInvoiceFormat = Literal["xrechnung", "zugferd", "facturx", "peppol"]


class EInvoiceEndpoint(TypedDict):
    #: A code of the EAS list, like 9930 for a German VAT ID.
    scheme: str
    id: str


class EInvoiceParty(TypedDict, total=False):
    name: str
    street: str
    postcode: str
    city: str
    country: str
    vat_id: str
    tax_id: str
    email: str
    phone: str
    contact_name: str
    registration_id: str
    endpoint: EInvoiceEndpoint


class EInvoiceMentions(TypedDict, total=False):
    late_payment: str
    collection_fee: str
    early_payment: str


class _EInvoiceOptions(TypedDict):
    format: EInvoiceFormat


class EInvoiceOptions(_EInvoiceOptions, total=False):
    #: The Leitweg-ID of a public buyer in Germany, or the buyer's own reference.
    buyer_reference: str
    #: Why the invoice charges no VAT, when it doesn't say so itself.
    vat_exemption: Literal[
        "reverse_charge", "intra_community", "export", "small_business", "exempt", "not_subject", "zero_rated"
    ]
    #: Between two French companies: what the invoice is for, when it doesn't show it.
    supply: Literal["goods", "services", "both"]
    #: Between two French companies: the payment terms the law wants on an invoice, when it doesn't print them.
    mentions: EInvoiceMentions
    seller: EInvoiceParty
    buyer: EInvoiceParty


class EInvoiceIssue(TypedDict):
    #: The official rule's id.
    rule: str
    severity: Literal["error", "warning"]
    #: The request field that fixes it, like e_invoice.buyer.email.
    field: Optional[str]
    message: str


class EInvoice(TypedDict):
    format: EInvoiceFormat
    #: Its file in the job's outputs; None until the invoice passes the rules of its format.
    file: Optional[str]
    valid: bool
    issues: List[EInvoiceIssue]


class _Payer(TypedDict):
    #: The holder of the account, as the bank knows it.
    name: str
    iban: str


class Payer(_Payer, total=False):
    """The account the invoices are paid from."""

    #: The day of each payment. Defaults to its due date; "today" suits banks that take one date a file.
    pay_on: Literal["due_date", "today"]


class _DatevOptions(TypedDict):
    #: Beraternummer
    consultant_number: int
    #: Mandantennummer
    client_number: int


class DatevOptions(_DatevOptions, total=False):
    """Whose books a DATEV booking batch is for."""

    #: Defaults to SKR03.
    chart: Literal["SKR03", "SKR04"]
    #: Sachkontenlaenge, 4 to 8. Defaults to 4.
    account_length: int
    #: The month the financial year begins in. Defaults to 1.
    fiscal_year_start: int


class AnonymizeOptions(TypedDict, total=False):
    """What resume-anonymous.docx leaves out besides who the candidate is."""

    #: School names become School 1, School 2.
    schools: bool
    #: Employer names become Employer 1, Employer 2.
    employers: bool
    #: No dates of jobs, projects and certificates.
    dates: bool


class MatchTolerance(TypedDict, total=False):
    """How far an invoice may be off its order before it counts as a finding."""

    #: How many percent above the order's a price may be.
    price_percent: float
    #: How many units more than delivered or ordered an invoice may bill.
    quantity: float


class ReadFrom(TypedDict):
    format: Literal["ubl", "cii"]
    profile: Optional[str]
    #: The XML's file name inside the PDF; None when the document is the XML itself.
    file: Optional[str]
    #: True when the XML is a credit note, whose amounts are mostly positive.
    credit_note: bool


class _JobDocument(TypedDict):
    index: int
    name: str
    source: DocumentOrigin
    kind: FileKind
    pages: int
    digital_pages: int
    ocr_pages: int
    repaired_fields: int
    data: Optional[Dict[str, Any]]
    #: Keyed by data path, like "grand_total" or "line_items[3].total".
    provenance: Optional[Dict[str, FieldProvenance]]
    verification: Optional[Verification]
    duplicate: Optional[DocumentDuplicate]


class JobDocument(_JobDocument, total=False):
    #: What it was read as; None for a schema of your own.
    preset: Optional[Preset]
    #: With preset "auto": how sure the type is, 0..1, and the next likely one.
    confidence: float
    runner_up: Optional[Preset]
    #: Its folder and name in renamed.zip.
    new_name: Optional[str]
    #: Its pages in the file, when the file holds several documents.
    first_page: int
    last_page: int
    #: Set when the job asked for an e_invoice.
    e_invoice: EInvoice
    #: Set when an invoice was read from an e-invoice's own XML.
    read_from: ReadFrom


class _Job(JobSummary):
    data: Optional[Dict[str, Any]]
    verification: Optional[Verification]
    documents: List[JobDocument]
    warnings: List[JobWarning]


class Job(_Job, total=False):
    """A job. data and verification are set only when it succeeded with exactly one document; see documents."""

    #: True when the data is too big to send inline: data, verification and every document's data,
    #: provenance and verification are None, and jobs.load_data(job) fetches them from data_url.
    data_omitted: bool
    #: A signed link to the omitted data, re-signed on every jobs.get; None when nothing is omitted.
    data_url: Optional[str]
    data_url_expires_at: Optional[str]


JsonSchemaType = Literal["object", "array", "string", "number", "integer", "boolean", "null"]
JsonSchemaFormat = Literal["date", "date-time", "time", "currency", "country", "email", "uri", "iban"]


class JsonSchema(TypedDict, total=False):
    type: Union[JsonSchemaType, List[JsonSchemaType]]
    description: str
    properties: Dict[str, JsonSchema]
    required: List[str]
    additionalProperties: bool
    items: JsonSchema
    enum: List[Union[str, float, bool, None]]
    format: JsonSchemaFormat
    minimum: float
    maximum: float
    title: str
    readOnly: bool


class _IsoDateRule(TypedDict):
    field: str
    transform: Literal["iso_date"]


class IsoDateRule(_IsoDateRule, total=False):
    day_first: bool


class IsoCurrencyRule(TypedDict):
    field: str
    transform: Literal["iso_currency"]


class _NetOfVatRule(TypedDict):
    field: str
    transform: Literal["net_of_vat"]


class NetOfVatRule(_NetOfVatRule, total=False):
    vat_rate: float


class _RegexRule(TypedDict):
    field: str
    transform: Literal["regex"]
    pattern: str
    replacement: str


class RegexRule(_RegexRule, total=False):
    flags: str


class _EnumMapRule(TypedDict):
    field: str
    transform: Literal["enum_map"]
    map: Dict[str, str]


class EnumMapRule(_EnumMapRule, total=False):
    fallback: str


class InstructionRule(TypedDict):
    field: str
    transform: Literal["instruction"]
    text: str


FieldRule = Union[IsoDateRule, IsoCurrencyRule, NetOfVatRule, RegexRule, EnumMapRule, InstructionRule]


class _GlAccount(TypedDict):
    code: str
    name: str


class GlAccount(_GlAccount, total=False):
    keywords: List[str]
    description: str


class SchemaFromSampleData(TypedDict):
    schema: JsonSchema
    sample: Dict[str, Any]


class SplitPart(TypedDict):
    file: str
    """The document's PDF in the job's outputs."""
    preview: str
    """Its first page as a 400 px wide JPEG in the job's outputs."""
    type: SplitDocumentType
    title: Optional[str]
    date: Optional[str]
    party: Optional[str]
    reference: Optional[str]
    first_page: int
    last_page: int
    pages: int


class SplitData(TypedDict):
    """A split job's data."""

    parts: List[SplitPart]


class RedactedPage(TypedDict):
    page: int
    redactions: int


class RedactData(TypedDict):
    """A redact job's data; pages lists only the pages with at least one box."""

    redactions: int
    categories: Dict[RedactCategory, int]
    pages: List[RedactedPage]


class AccessibilityProblem(TypedDict):
    title: str
    wcag: Optional[str]
    count: int


class AccessibilityBefore(TypedDict):
    failed_rules: int
    failed_checks: int
    #: The 12 worst.
    issues: List[AccessibilityProblem]


class AccessibilityFixes(TypedDict):
    mode: str
    headings: int
    paragraphs: int
    tables: int
    lists: int
    figures: int
    alt_texts: int
    decorative_images: int
    links: int
    form_fields: int
    ocr_pages: int
    title: Optional[str]
    language: Optional[str]


class RemediateData(TypedDict):
    """A remediate job's data. remediated.pdf passes PDF/UA-1; a file that can't fails with REMEDIATION_FAILED."""

    compliant: Literal[True]
    standard: str
    #: None when the original could not be checked.
    before: Optional[AccessibilityBefore]
    fixes: AccessibilityFixes


class AccessibilityIssue(TypedDict):
    title: str
    wcag: Optional[str]
    description: str
    rules: List[str]
    count: int
    pages: List[int]


class AccessibilityCheckData(TypedDict):
    """An accessibility_check job's data; issues holds the 12 worst, in plain English."""

    standard: str
    validator: str
    compliant: bool
    failed_rules: int
    failed_checks: int
    issues: List[AccessibilityIssue]


class PdfaProblem(TypedDict):
    title: str
    count: int


class PdfaBefore(TypedDict):
    claimed: Optional[str]
    failed_rules: int
    failed_checks: int
    issues: List[PdfaProblem]


class PdfaChanges(TypedDict):
    fonts_embedded: List[str]
    fonts_repaired: List[str]
    removed: List[str]
    #: Pages that became a picture of themselves with their text behind it.
    flattened_pages: List[int]
    attachments: List[str]


class PdfaData(TypedDict):
    """A pdfa job's data. pdfa.pdf passes veraPDF; a file that can't fails with REMEDIATION_FAILED."""

    compliant: Literal[True]
    #: PDF/A-2b, or PDF/A-3b for a PDF with files attached.
    standard: str
    #: The file was valid PDF/A before and came back as it was.
    already_compliant: bool
    before: Optional[PdfaBefore]
    changes: PdfaChanges


class PdfaIssue(TypedDict):
    title: str
    fix: str
    rules: List[str]
    count: int
    pages: List[int]


class PdfaCheckData(TypedDict):
    """A pdfa_check job's data; issues holds the 12 most serious, each with how to fix it."""

    #: The level the file was checked against: the one it claims, else PDF/A-2b.
    standard: str
    claimed: Optional[str]
    validator: str
    compliant: bool
    failed_rules: int
    failed_checks: int
    issues: List[PdfaIssue]


class _EditedPlace(TypedDict):
    page: int
    bbox: List[float]
    text: str


class EditedPlace(_EditedPlace, total=False):
    """Where an edit is: the text there now, and in was the text it replaced where the file still holds that."""

    was: str
    note: str


class EditSign(TypedDict):
    kind: str
    title: str
    detail: str
    count: int
    pages: List[int]
    #: A weak sign says little by itself: merging or signing a file leaves some too.
    strength: Literal["strong", "weak"]
    items: List[EditedPlace]


class PdfSignature(TypedDict):
    kind: Literal["signature", "timestamp"]
    name: Optional[str]
    date: Optional[str]
    covers_whole_file: bool


class PdfHistory(TypedDict):
    created: Optional[str]
    modified: Optional[str]
    creator: Optional[str]
    producer: Optional[str]
    saves: int
    signatures: List[PdfSignature]


class EditCheckData(TypedDict):
    """An edit_check job's data. none_found is no proof that a file is untouched."""

    #: cannot_tell: the pages are pictures or could not be read.
    verdict: Literal["signs_found", "none_found", "cannot_tell"]
    summary: str
    signs: List[EditSign]
    history: PdfHistory


class MarkdownPage(TypedDict):
    page: int
    markdown: str
    #: The page's running header and footer, like a letterhead or a page number. They are not part of markdown.
    header: Optional[str]
    footer: Optional[str]
    #: Numbers in this page's Markdown that the page's own text doesn't have.
    unconfirmed_numbers: List[str]


class MarkdownData(TypedDict):
    """A markdown job's data."""

    #: The whole text. A paragraph or table that runs over a page end is whole here; each page has its own part.
    markdown: str
    #: A workbook has one per sheet; Word, HTML and email text have one in total.
    pages: List[MarkdownPage]


class MarkdownDocument(MarkdownData):
    index: int
    name: str
    kind: FileKind
    verification: Optional[Verification]


class MarkdownResult(MarkdownData):
    #: The documents of the file, each with its own Markdown. pages above has the pages of all of them, and markdown
    #: joins them, each under a comment with its name (<!-- file: report.pdf -->) when there are several.
    documents: List[MarkdownDocument]
    job: Job


class Deleted(TypedDict):
    id: str
    deleted: bool


class Upload(TypedDict):
    upload_id: str
    method: Literal["PUT"]
    url: str
    max_bytes: int
    expires_at: str


class UploadedFile(TypedDict):
    upload_id: str
    bytes: int
    sha256: str


class Schema(TypedDict):
    id: str
    name: str
    description: Optional[str]
    preset: Optional[Preset]
    json_schema: Optional[JsonSchema]
    field_rules: List[FieldRule]
    gl_accounts: List[GlAccount]
    version: int
    created_at: str
    updated_at: str


class InboxVerification(TypedDict):
    received_at: str
    source: str
    link: Optional[str]
    code: Optional[str]
    via: str


class Inbox(TypedDict):
    id: str
    address: str
    local_part: str
    forwarding_address: Optional[str]
    preset: Optional[JobPreset]
    schema_id: Optional[str]
    webhook_url: Optional[str]
    allowed_senders: List[str]
    allowed_domains: List[str]
    accept_anyone: bool
    daily_page_cap: int
    status: Literal["active", "paused"]
    #: The last confirmation mail a mail provider sent to the address, like a Gmail forwarding code.
    last_verification: Optional[InboxVerification]
    created_at: str


class InboxEvent(TypedDict):
    id: str
    from_domain: Optional[str]
    reason: str
    created_at: str


class VaultPassword(TypedDict):
    id: str
    label: str
    created_at: str


class JobEvent(TypedDict):
    id: str
    type: Literal["job.succeeded", "job.discrepancy_flagged", "job.failed"]
    created_at: str
    data: Job


class InboxVerificationData(InboxVerification):
    inbox_id: str
    address: str


class InboxVerificationEvent(TypedDict):
    id: str
    type: Literal["inbox.verification_received"]
    created_at: str
    data: InboxVerificationData


class WebhookTestData(TypedDict):
    account_id: str


class WebhookTestEvent(TypedDict):
    id: str
    type: Literal["webhook.test"]
    created_at: str
    data: WebhookTestData


WebhookEvent = Union[JobEvent, InboxVerificationEvent, WebhookTestEvent]
"""The id stays the same across delivery attempts; use it to drop repeats."""
