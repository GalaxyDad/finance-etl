import http.client
import json
import re
import threading
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urlsplit

import pytest

from src.etl import process_bank_data
from src.ui.files import EXPECTED_LEDGER_COLUMNS
from src.ui.security import SECURITY_HEADERS
from src.ui.server import create_ui_server


def _start_server(tmp_path: Path):
    server = create_ui_server(
        repo_root=tmp_path,
        host="127.0.0.1",
        port=0,
        idle_timeout_seconds=900.0,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server, thread: threading.Thread):
    server.shutdown()
    thread.join(timeout=2.0)
    server.server_close()


def _raw_request(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        req_headers = dict(headers or {})
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body is not None and not any(k.lower() == "content-length" for k in req_headers):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def _bootstrap_session(server) -> tuple[str, str]:
    status, headers, _ = _raw_request(
        server.server_port,
        "GET",
        f"/launch?token={server.session.bootstrap_token}",
    )
    assert status == 302
    cookie_pair = headers.get("Set-Cookie").split(";", 1)[0]
    status, _, body = _raw_request(
        server.server_port,
        "GET",
        "/api/session",
        headers={"Cookie": cookie_pair},
    )
    assert status == 200
    csrf_token = json.loads(body.decode("utf-8"))["csrf_token"]
    return cookie_pair, csrf_token


def _upload(
    server,
    cookie_pair: str,
    csrf_token: str,
    filename: str,
    content: bytes,
    allow_overwrite: bool = False,
) -> tuple[int, dict]:
    headers = {
        "Cookie": cookie_pair,
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "X-CSRF-Token": csrf_token,
        "Content-Type": "application/octet-stream",
        "X-Upload-Filename": quote(filename),
    }
    if allow_overwrite:
        headers["X-Allow-Overwrite"] = "true"
    status, _, body = _raw_request(
        server.server_port,
        "POST",
        "/api/files/upload",
        headers=headers,
        body=content,
    )
    return status, json.loads(body.decode("utf-8"))


ROGERS_CSV = (
    "Date,Activity Status,Merchant Name,Amount,Reference Number\n"
    "2026-10-01,Posted,WALMART SUPERCENTER,45.67,REF1\n"
).encode("utf-8")

SIMPLII_CSV = (
    " Date, Transaction Details, Funds Out, Funds In \n"
    "10/02/2026,MCDONALDS RESTAURANT,12.50,\n"
).encode("utf-8")

CIBC_CSV = (
    "2026-10-20,PAYMENT THANK YOU,,200.00,5223********3915\n"
    "2026-10-21,COSTCO WHOLESALE,113.60,,5223********3915\n"
).encode("utf-8")

WS_CHEQUING_CSV = (
    "transaction_date,transaction_type,transaction_sub_type,status,payee,amount\n"
    "2026-10-25,Deposit,Aft,Completed,ACME CORP,2500.00\n"
).encode("utf-8")

WS_CREDIT_CSV = (
    "transaction_date,transaction_type,status,merchant,amount\n"
    "2026-10-26,Purchase,Completed,COFFEE SHOP,-5.75\n"
).encode("utf-8")

ORDER_HISTORY_CSV = (
    "Order ID,Ship Date,Total Amount,Product Name,Original Quantity\n"
    "701-1111111-1111111,2026-10-10T10:00:00Z,25.99,USB-C Cable,1\n"
).encode("utf-8")

REFUND_DETAILS_CSV = (
    "Order ID,Refund Date,Refund Amount,Reversal Status\n"
    "701-1111111-1111111,2026-10-12T10:00:00Z,25.99,Completed\n"
).encode("utf-8")

CATEGORIES_CSV = (
    "Category,Jenn Mike Category,Full Category\n"
    "Groceries,Food & Dining,Food & Dining: Groceries\n"
    "Fast Food,Food & Dining,Food & Dining: Fast Food\n"
).encode("utf-8")

REGISTER_CSV = (
    "Year Month,Date,Transaction Details,Amount,Category,Account,Note,Reporting Category\n"
    "2026-06,2026-06-30,COSTCO WHOLESALE,120.00,Food & Dining: Groceries,cibc,,Food & Dining\n"
).encode("utf-8")


# 1. Auto-Routing All 9 Supported CSV Schemas
def test_auto_routing_all_nine_supported_csv_schemas(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)

        raw_cases = [
            ("rogers_oct.csv", ROGERS_CSV, "rogers_oct.csv", "Rogers Credit Card"),
            ("simplii_oct.csv", SIMPLII_CSV, "simplii_oct.csv", "Simplii Financial"),
            ("chequing_oct.csv", WS_CHEQUING_CSV, "chequing_oct.csv", "Wealthsimple Chequing"),
            ("ws_cc_oct.csv", WS_CREDIT_CSV, "ws_cc_oct.csv", "Wealthsimple Credit Card"),
            ("cibc.csv", CIBC_CSV, "cibc.csv", "CIBC Bank"),
            ("october_download.csv", CIBC_CSV, "cibc_october_download.csv", "CIBC Bank"),
        ]
        for upload_name, content, expected_name, expected_source in raw_cases:
            status, data = _upload(server, cookie_pair, csrf_token, upload_name, content)
            assert status == 200, f"Failed for {upload_name}: {data}"
            assert data["category"] == "raw"
            assert data["target_filename"] == expected_name
            assert data["detected_source"] == expected_source
            assert (tmp_path / "data" / "raw" / expected_name).is_file()

        # Verify generic-named CIBC upload is parseable by process_bank_data()
        (tmp_path / "data" / "raw" / "cibc.csv").unlink()
        parsed_df = process_bank_data(str(tmp_path / "data" / "raw"))
        cibc_rows = parsed_df.filter(parsed_df["Account"] == "cibc")
        assert len(cibc_rows) == 2

        ref_cases = [
            ("Order History (1).csv", ORDER_HISTORY_CSV, "Order History.csv", "Amazon Order History"),
            ("Refund Details_new.csv", REFUND_DETAILS_CSV, "Refund Details.csv", "Amazon Refund Details"),
            (
                "Categories_export.csv",
                CATEGORIES_CSV,
                "Jenn Mike Finance Tracker - Categories.csv",
                "Allowed Categories Taxonomy",
            ),
            (
                "Register_copy.csv",
                REGISTER_CSV,
                "Jenn Mike Finance Tracker - Mike Transaction Register.csv",
                "Historical Transaction Register",
            ),
        ]
        for upload_name, content, expected_name, expected_source in ref_cases:
            status, data = _upload(server, cookie_pair, csrf_token, upload_name, content)
            assert status == 200, f"Failed for {upload_name}: {data}"
            assert data["category"] == "reference"
            assert data["target_filename"] == expected_name
            assert data["detected_source"] == expected_source
            assert (tmp_path / "data" / "reference" / expected_name).is_file()
    finally:
        _stop_server(server, thread)


# 2. Invalid & Malicious Upload Rejection
def test_invalid_and_malicious_uploads_rejected(tmp_path: Path):
    import io
    import zipfile

    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)

        # Corrupt .zip archive rejected with unzip guidance
        status, data = _upload(server, cookie_pair, csrf_token, "amazon_export.zip", b"PK\x03\x04dummy")
        assert status == 422
        assert "unzip" in data["error"].lower()

        # Zip-slip traversal member rejected
        slip_buf = io.BytesIO()
        with zipfile.ZipFile(slip_buf, "w") as zf:
            zf.writestr("../Order History.csv", ORDER_HISTORY_CSV)
        status, data = _upload(server, cookie_pair, csrf_token, "evil_slip.zip", slip_buf.getvalue())
        assert status == 422

        # Empty/non-Amazon zip rejected
        non_amzn_buf = io.BytesIO()
        with zipfile.ZipFile(non_amzn_buf, "w") as zf:
            zf.writestr("notes.txt", b"hello")
        status, data = _upload(server, cookie_pair, csrf_token, "other.zip", non_amzn_buf.getvalue())
        assert status == 422
        assert "unzip" in data["error"].lower()

        bad_cases = [
            (".env", b"GEMINI_API_KEY=secret\n"),
            ("../evil.csv", ROGERS_CSV),
            (".hidden.csv", ROGERS_CSV),
            ("binary.csv", b"Date,Amount\n2026-10-01,\x0010.00\n"),
            ("empty.csv", b""),
            ("Wallet-2026.csv", b"ColA,ColB,ColC\n1,2,3\n"),
            ("rogers_transactions.csv", b"ColA,ColB\n1,2\n"),
        ]
        for filename, content in bad_cases:
            status, data = _upload(server, cookie_pair, csrf_token, filename, content)
            assert status in (400, 422), f"Expected 400/422 for {filename}, got {status}: {data}"

        # Nothing written to data/raw or data/reference
        raw_dir = tmp_path / "data" / "raw"
        ref_dir = tmp_path / "data" / "reference"
        assert not raw_dir.exists() or list(raw_dir.iterdir()) == []
        assert not ref_dir.exists() or list(ref_dir.iterdir()) == []
    finally:
        _stop_server(server, thread)


# 3. Accidental Overwrite Protection (409 -> Confirm 200)
def test_overwrite_protection_and_confirmation(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)

        status, _ = _upload(server, cookie_pair, csrf_token, "Order History.csv", ORDER_HISTORY_CSV)
        assert status == 200

        updated_orders = (
            "Order ID,Ship Date,Total Amount,Product Name,Original Quantity\n"
            "701-2222222-2222222,2026-10-15T10:00:00Z,99.00,Mechanical Keyboard,1\n"
        ).encode("utf-8")

        # Without overwrite flag -> 409 and original untouched
        status, conflict = _upload(server, cookie_pair, csrf_token, "Order History.csv", updated_orders)
        assert status == 409
        assert conflict["target_filename"] == "Order History.csv"
        assert conflict["category"] == "reference"
        assert "existing_size_bytes" in conflict
        assert "existing_modified_at" in conflict
        target_file = tmp_path / "data" / "reference" / "Order History.csv"
        assert target_file.read_bytes() == ORDER_HISTORY_CSV

        # With X-Allow-Overwrite: true -> 200, previous version backed up, and atomically replaced
        status, replaced = _upload(
            server,
            cookie_pair,
            csrf_token,
            "Order History.csv",
            updated_orders,
            allow_overwrite=True,
        )
        assert status == 200
        assert replaced["overwritten"] is True
        assert replaced["backup_filename"] is not None
        assert re.match(r"^Order History_\d{8}_\d{6}(_\d+)?\.csv$", replaced["backup_filename"])
        backup_file = tmp_path / "data" / "reference" / "archive" / replaced["backup_filename"]
        assert backup_file.read_bytes() == ORDER_HISTORY_CSV
        assert target_file.read_bytes() == updated_orders
    finally:
        _stop_server(server, thread)


def test_amazon_reference_backup_keeps_last_three_per_file(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        ref_dir = tmp_path / "data" / "reference"
        archive_dir = ref_dir / "archive"

        order_versions = [
            (
                "Order ID,Ship Date,Total Amount,Product Name,Original Quantity\n"
                f"701-0000000-000000{i},2026-10-1{i}T10:00:00Z,{10 + i}.00,Order Item {i},1\n"
            ).encode("utf-8")
            for i in range(1, 6)
        ]
        refund_versions = [
            (
                "Order ID,Refund Date,Refund Amount,Reversal Status\n"
                f"701-0000000-000000{i},2026-10-2{i}T10:00:00Z,{10 + i}.00,Completed\n"
            ).encode("utf-8")
            for i in range(1, 6)
        ]

        # Initial upload + 4 replacements for Order History.csv -> keeps last 3 backups (v2, v3, v4)
        status, first_order = _upload(server, cookie_pair, csrf_token, "Order History.csv", order_versions[0])
        assert status == 200 and first_order["backup_filename"] is None
        for version in order_versions[1:]:
            status, res = _upload(
                server, cookie_pair, csrf_token, "Order History.csv", version, allow_overwrite=True
            )
            assert status == 200
            assert res["overwritten"] is True
            assert res["backup_filename"] is not None

        # Initial upload + 4 replacements for Refund Details.csv -> keeps last 3 backups (r2, r3, r4)
        status, first_refund = _upload(server, cookie_pair, csrf_token, "Refund Details.csv", refund_versions[0])
        assert status == 200 and first_refund["backup_filename"] is None
        for version in refund_versions[1:]:
            status, res = _upload(
                server, cookie_pair, csrf_token, "Refund Details.csv", version, allow_overwrite=True
            )
            assert status == 200
            assert res["overwritten"] is True
            assert res["backup_filename"] is not None

        assert (ref_dir / "Order History.csv").read_bytes() == order_versions[4]
        assert (ref_dir / "Refund Details.csv").read_bytes() == refund_versions[4]

        order_backups = sorted(archive_dir.glob("Order History_*.csv"))
        refund_backups = sorted(archive_dir.glob("Refund Details_*.csv"))
        assert len(order_backups) == 3
        assert len(refund_backups) == 3
        assert {p.read_bytes() for p in order_backups} == set(order_versions[1:4])
        assert {p.read_bytes() for p in refund_backups} == set(refund_versions[1:4])

        # Non-Amazon reference file replacement does not create archive backups
        status, _ = _upload(server, cookie_pair, csrf_token, "Categories.csv", CATEGORIES_CSV)
        assert status == 200
        status, cat_res = _upload(
            server, cookie_pair, csrf_token, "Categories.csv", CATEGORIES_CSV, allow_overwrite=True
        )
        assert status == 200
        assert cat_res["overwritten"] is True
        assert cat_res["backup_filename"] is None
        assert len(list(archive_dir.iterdir())) == 6
    finally:
        _stop_server(server, thread)


def test_raw_upload_auto_timestamps_duplicate_filenames_without_overwriting(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        raw_dir = tmp_path / "data" / "raw"

        cibc_v1 = b"2026-10-01,STORE ONE,10.00,,5223********3915\n"
        cibc_v2 = b"2026-10-02,STORE TWO,20.00,,5223********3915\n"
        cibc_v3 = b"2026-10-03,STORE THREE,30.00,,5223********3915\n"
        cibc_v4 = b"2026-10-04,STORE FOUR,40.00,,5223********3915\n"

        # 1st upload uses exact filename
        status1, data1 = _upload(server, cookie_pair, csrf_token, "cibc.csv", cibc_v1)
        assert status1 == 200
        assert data1["target_filename"] == "cibc.csv"
        assert data1["renamed"] is False
        assert data1["overwritten"] is False

        # 2nd and 3rd uploads of same filename auto-timestamp without overwriting (even within same second)
        status2, data2 = _upload(server, cookie_pair, csrf_token, "cibc.csv", cibc_v2)
        status3, data3 = _upload(server, cookie_pair, csrf_token, "cibc.csv", cibc_v3)
        # Even if X-Allow-Overwrite is passed, raw uploads never overwrite existing files
        status4, data4 = _upload(server, cookie_pair, csrf_token, "cibc.csv", cibc_v4, allow_overwrite=True)

        for status, data in ((status2, data2), (status3, data3), (status4, data4)):
            assert status == 200
            assert data["category"] == "raw"
            assert data["original_target_filename"] == "cibc.csv"
            assert data["renamed"] is True
            assert data["overwritten"] is False
            assert re.match(r"^cibc_\d{8}_\d{6}(_\d+)?\.csv$", data["target_filename"])

        saved_cibc_names = [data1["target_filename"], data2["target_filename"], data3["target_filename"], data4["target_filename"]]
        assert len(set(saved_cibc_names)) == 4
        assert (raw_dir / "cibc.csv").read_bytes() == cibc_v1
        assert (raw_dir / data2["target_filename"]).read_bytes() == cibc_v2
        assert (raw_dir / data3["target_filename"]).read_bytes() == cibc_v3
        assert (raw_dir / data4["target_filename"]).read_bytes() == cibc_v4

        # Also verify Simplii and generic-named CIBC duplicates preserve parser prefixes
        simplii_v2 = (
            " Date, Transaction Details, Funds Out, Funds In \n"
            "10/03/2026,COFFEE SHOP,5.50,\n"
        ).encode("utf-8")
        s1, d_s1 = _upload(server, cookie_pair, csrf_token, "SIMPLII.csv", SIMPLII_CSV)
        s2, d_s2 = _upload(server, cookie_pair, csrf_token, "SIMPLII.csv", simplii_v2)
        assert s1 == 200 and d_s1["target_filename"] == "SIMPLII.csv"
        assert s2 == 200 and d_s2["renamed"] is True
        assert re.match(r"^SIMPLII_\d{8}_\d{6}(_\d+)?\.csv$", d_s2["target_filename"])

        cibc_v5 = b"2026-10-05,STORE FIVE,50.00,,5223********3915\n"
        cibc_v6 = b"2026-10-06,STORE SIX,60.00,,5223********3915\n"
        g1, d_g1 = _upload(server, cookie_pair, csrf_token, "october.csv", cibc_v5)
        g2, d_g2 = _upload(server, cookie_pair, csrf_token, "october.csv", cibc_v6)
        assert g1 == 200 and d_g1["target_filename"] == "cibc_october.csv"
        assert g2 == 200 and d_g2["renamed"] is True
        assert re.match(r"^cibc_october_\d{8}_\d{6}(_\d+)?\.csv$", d_g2["target_filename"])

        # All 8 saved raw files are recognized in inventory and parseable by process_bank_data
        status, _, inv_body = _raw_request(
            server.server_port,
            "GET",
            "/api/files/inventory",
            headers={"Cookie": cookie_pair},
        )
        assert status == 200
        inv = json.loads(inv_body.decode("utf-8"))
        assert len(inv["raw_files"]) == 8
        assert all(item["recognized"] is True for item in inv["raw_files"])

        parsed_df = process_bank_data(str(raw_dir))
        assert len(parsed_df) == 8
    finally:
        _stop_server(server, thread)


# 4. Live Inventory Accuracy
def test_live_inventory_accuracy(tmp_path: Path):
    raw_dir = tmp_path / "data" / "raw"
    archive_dir = raw_dir / "archive"
    ref_dir = tmp_path / "data" / "reference"
    proc_dir = tmp_path / "data" / "processed"
    (archive_dir / "20260901_120000").mkdir(parents=True)
    (archive_dir / "20261001_120000").mkdir(parents=True)
    ref_dir.mkdir(parents=True)
    proc_dir.mkdir(parents=True)

    (raw_dir / "rogers_transactions.csv").write_bytes(ROGERS_CSV)
    (raw_dir / "Wallet-2026-legacy.csv").write_text("UnknownA,UnknownB\n1,2\n", encoding="utf-8")
    (raw_dir / ".gitkeep").write_text("", encoding="utf-8")

    (ref_dir / "Jenn Mike Finance Tracker - Categories.csv").write_bytes(CATEGORIES_CSV)
    (ref_dir / "Jenn Mike Finance Tracker - Mike Transaction Register.csv").write_bytes(REGISTER_CSV)
    # Leave Order History.csv and Refund Details.csv missing on purpose

    latest_csv = proc_dir / "consolidated_ledger_latest.csv"
    header = ",".join(EXPECTED_LEDGER_COLUMNS)
    row = ',2026-10-01,"WALMART, SUPERCENTER",45.67,Food & Dining: Groceries,rogers_cc,,,Grocery store purchase,,No,,'
    latest_csv.write_text(f"{header}\n{row}\n", encoding="utf-8")

    manifest_path = proc_dir / "run_manifest.jsonl"
    manifest_entry = {"run_id": "abc123", "rows": 1, "is_valid": True}
    manifest_path.write_text(
        json.dumps({"run_id": "old", "rows": 5}) + "\n" + json.dumps(manifest_entry) + "\n",
        encoding="utf-8",
    )

    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, _ = _bootstrap_session(server)
        status, headers, body = _raw_request(
            server.server_port,
            "GET",
            "/api/files/inventory",
            headers={"Cookie": cookie_pair},
        )
        assert status == 200
        for name, expected in SECURITY_HEADERS.items():
            assert headers.get(name) == expected

        inv = json.loads(body.decode("utf-8"))
        assert inv["archived_batches_count"] == 2

        raw_by_name = {item["filename"]: item for item in inv["raw_files"]}
        assert ".gitkeep" not in raw_by_name
        assert raw_by_name["rogers_transactions.csv"]["recognized"] is True
        assert raw_by_name["rogers_transactions.csv"]["detected_source"] == "Rogers Credit Card"
        assert raw_by_name["rogers_transactions.csv"]["row_count"] == 1
        assert raw_by_name["Wallet-2026-legacy.csv"]["recognized"] is False

        ref_by_name = {item["filename"]: item for item in inv["reference_files"]}
        assert len(inv["reference_files"]) == 4
        assert ref_by_name["Jenn Mike Finance Tracker - Categories.csv"]["present"] is True
        assert "2" in ref_by_name["Jenn Mike Finance Tracker - Categories.csv"]["coverage_note"]
        assert ref_by_name["Jenn Mike Finance Tracker - Mike Transaction Register.csv"]["present"] is True
        assert "2026-06-30" in ref_by_name["Jenn Mike Finance Tracker - Mike Transaction Register.csv"]["coverage_note"]
        assert ref_by_name["Order History.csv"]["present"] is False
        assert ref_by_name["Refund Details.csv"]["present"] is False

        latest = inv["latest_output"]
        assert latest["present"] is True
        assert latest["row_count"] == 1
        assert latest["last_manifest"] == manifest_entry
    finally:
        _stop_server(server, thread)


# 5. Clipboard Re-Copy Utility
def test_clipboard_recopy_utility(tmp_path: Path):
    proc_dir = tmp_path / "data" / "processed"
    proc_dir.mkdir(parents=True)

    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        post_headers = {
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-CSRF-Token": csrf_token,
        }

        # Missing latest CSV -> 404
        status, _, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/actions/clipboard",
            headers=post_headers,
        )
        assert status == 404

        # Tampered schema -> 422
        latest_csv = proc_dir / "consolidated_ledger_latest.csv"
        latest_csv.write_text("WrongCol1,WrongCol2\n1,2\n", encoding="utf-8")
        status, _, _ = _raw_request(
            server.server_port,
            "POST",
            "/api/actions/clipboard",
            headers=post_headers,
        )
        assert status == 422

        # Valid 13-column CSV -> 200 with TSV (including header row) passed to mocked pbcopy
        header = ",".join(EXPECTED_LEDGER_COLUMNS)
        row = ',2026-10-01,"WALMART, SUPERCENTER",45.67,Food & Dining: Groceries,rogers_cc,,,Grocery purchase,,No,,'
        latest_csv.write_text(f"{header}\n{row}\n", encoding="utf-8")

        with patch("src.ui.files.subprocess.run") as mock_run:
            status, _, body = _raw_request(
                server.server_port,
                "POST",
                "/api/actions/clipboard",
                headers=post_headers,
            )
            assert status == 200
            payload = json.loads(body.decode("utf-8"))
            assert payload["ok"] is True
            assert payload["copied_rows"] == 1
            assert payload["include_header"] is True

            mock_run.assert_called_once()
            args, kwargs = mock_run.call_args
            assert args[0] == ["pbcopy"]
            assert kwargs["check"] is True
            tsv_text = kwargs["input"].decode("utf-8")
            lines = tsv_text.strip("\r\n").split("\n")
            assert len(lines) == 2
            assert lines[0].split("\t") == EXPECTED_LEDGER_COLUMNS
            cols = lines[1].split("\t")
            assert len(cols) == 13
            assert cols[1] == "2026-10-01"
            assert cols[2] == "WALMART, SUPERCENTER"
            assert cols[3] == "45.67"
    finally:
        _stop_server(server, thread)


ALLOWED_PORTAL_HOSTS: frozenset[str] = frozenset(
    {
        "www.rogersbank.com",
        "www.simplii.com",
        "www.cibconline.cibc.com",
        "my.wealthsimple.com",
        "help.wealthsimple.com",
        "www.amazon.ca",
    }
)


class _StrictHTMLCSPAuditor(HTMLParser):
    """Verify strict default-src 'none' compliance and safe external anchor attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.external_links: list[tuple[str, dict[str, str | None]]] = []
        self._in_style = False
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}

        assert "style" not in attr_map, f"Inline style attribute forbidden by CSP on <{tag_l}>"
        for k in attr_map:
            assert not k.startswith("on"), f"Inline event handler {k!r} forbidden by CSP on <{tag_l}>"

        assert tag_l not in {"style", "base", "iframe"}, f"Tag <{tag_l}> forbidden by CSP policy"

        if tag_l == "script":
            self._in_script = True
            src = attr_map.get("src") or ""
            assert src.startswith("/static/") and "://" not in src, f"Script src must be local /static/: {src!r}"

        if tag_l == "link":
            href = attr_map.get("href") or ""
            assert href.startswith("/static/") and "://" not in href, f"Link href must be local /static/: {href!r}"

        for sub_attr in ("src", "action", "poster", "data", "srcset", "formaction"):
            val = attr_map.get(sub_attr)
            if val is not None:
                val_l = val.strip().lower()
                assert not (
                    val_l.startswith("http://") or val_l.startswith("https://") or val_l.startswith("//")
                ), f"External subresource URL forbidden in {sub_attr}: {val!r}"

        if tag_l == "a":
            href = (attr_map.get("href") or "").strip()
            href_l = href.lower()
            assert not href_l.startswith("http://"), f"Insecure http:// link forbidden: {href!r}"
            assert not href_l.startswith("javascript:"), f"javascript: link forbidden: {href!r}"
            if href_l.startswith("https://"):
                parsed = urlsplit(href)
                assert parsed.hostname in ALLOWED_PORTAL_HOSTS, f"Unexpected external host: {parsed.hostname!r}"
                assert attr_map.get("target") == "_blank", f"External link missing target='_blank': {href!r}"
                rel_tokens = set((attr_map.get("rel") or "").lower().split())
                assert {"noopener", "noreferrer"}.issubset(
                    rel_tokens
                ), f"External link missing rel='noopener noreferrer': {href!r}"
                self.external_links.append((href, attr_map))

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            assert not data.strip(), "Inline <script> body forbidden by CSP"
        assert "http://" not in data.lower(), f"Raw http:// text found in HTML: {data!r}"
        assert "https://" not in data.lower(), f"Raw https:// text found in HTML: {data!r}"


# 6. Frontend Static Delivery (zero external subresources + strict CSP)
def test_frontend_static_delivery_and_zero_external_urls(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, _ = _bootstrap_session(server)
        for path, expected_ct in (
            ("/", "text/html; charset=utf-8"),
            ("/static/styles.css", "text/css; charset=utf-8"),
            ("/static/app.js", "application/javascript; charset=utf-8"),
        ):
            status, headers, body = _raw_request(
                server.server_port,
                "GET",
                path,
                headers={"Cookie": cookie_pair},
            )
            assert status == 200, f"Failed to fetch {path}"
            assert headers.get("Content-Type") == expected_ct
            for name, expected in SECURITY_HEADERS.items():
                assert headers.get(name) == expected
            text = body.decode("utf-8")
            assert "http://" not in text.lower(), f"External http:// URL found in {path}"
            if path == "/":
                auditor = _StrictHTMLCSPAuditor()
                auditor.feed(text)
                auditor.close()
                assert len(auditor.external_links) >= 1
            else:
                assert "https://" not in text.lower(), f"External https:// URL found in {path}"
    finally:
        _stop_server(server, thread)


# 7. Workflow & Guide Tab Content & Safe External Portal Links
def test_workflow_guide_tab_content_and_safe_links(tmp_path: Path):
    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, _ = _bootstrap_session(server)
        status, headers, body = _raw_request(
            server.server_port,
            "GET",
            "/",
            headers={"Cookie": cookie_pair},
        )
        assert status == 200
        for name, expected in SECURITY_HEADERS.items():
            assert headers.get(name) == expected

        html = body.decode("utf-8")
        auditor = _StrictHTMLCSPAuditor()
        auditor.feed(html)
        auditor.close()

        expected_urls = {
            "https://www.rogersbank.com",
            "https://www.simplii.com",
            "https://www.cibconline.cibc.com/",
            "https://my.wealthsimple.com/app/login",
            "https://help.wealthsimple.com/hc/en-ca/articles/35654428540571-Request-a-custom-statement",
            "https://www.amazon.ca",
            "https://www.amazon.ca/privacy/data-request",
        }
        found_urls = {href for href, _ in auditor.external_links}
        assert expected_urls.issubset(found_urls)

        for required_snippet in (
            'data-tab="workflow-guide"',
            'id="tab-workflow-guide"',
            "rogers_transactions*.csv",
            "simplii*.csv",
            "cibc_",
            "my.wealthsimple.com",
            "Profile",
            "Documents",
            "Generate document",
            "Custom activity statement",
            "Download CSV",
            "amazon.ca/privacy/data-request",
            "Your Orders",
            "confirmation link",
            "Retail.OrderHistory.1",
            "Order History.csv",
            "Refund Details.csv",
            "If Amazon exports are not refreshed",
            "category_hints.txt",
            "personal_soft_filter_keywords.txt",
            "personal_soft_filter_exclusions.txt",
            "Incremental Dry-Run Preview",
            "Full Incremental Run",
            "--archive-raw",
            "13-column TSV",
            "Jenn Mike Finance Tracker",
            "Suggested Filter",
            "LLM Categorization Flag",
            "Jenn Mike Finance Tracker - Mike Transaction Register.csv",
        ):
            assert required_snippet in html, f"Missing Workflow & Guide snippet: {required_snippet!r}"
    finally:
        _stop_server(server, thread)


def test_amazon_zip_intake_review_workbench_archive_and_diff(tmp_path: Path):
    import io
    import zipfile

    server, thread = _start_server(tmp_path)
    try:
        cookie_pair, csrf_token = _bootstrap_session(server)
        auth_get = {"Cookie": cookie_pair}
        auth_mut = {
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-CSRF-Token": csrf_token,
            "Content-Type": "application/json",
        }

        # Valid Amazon .zip archive intake + 409 overwrite + backup
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("Retail.OrderHistory.1/Order History.csv", ORDER_HISTORY_CSV)
            zf.writestr("Retail.OrderHistory.1/Refund Details.csv", REFUND_DETAILS_CSV)
            zf.writestr("__MACOSX/._Order History.csv", b"junk")

        status, res = _upload(server, cookie_pair, csrf_token, "YourOrders.zip", zip_buf.getvalue())
        assert status == 200
        assert res["is_zip"] is True
        assert (tmp_path / "data" / "reference" / "Order History.csv").is_file()
        assert (tmp_path / "data" / "reference" / "Refund Details.csv").is_file()

        status, conflict = _upload(server, cookie_pair, csrf_token, "YourOrders.zip", zip_buf.getvalue())
        assert status == 409
        assert "Order History.csv" in conflict["existing_files"]

        status, replaced = _upload(
            server, cookie_pair, csrf_token, "YourOrders.zip", zip_buf.getvalue(), allow_overwrite=True
        )
        assert status == 200
        assert replaced["overwritten"] is True
        assert len(list((tmp_path / "data" / "reference" / "archive").glob("*.csv"))) == 2

        # Upload Categories + raw CSV and check account_coverage in inventory
        _upload(server, cookie_pair, csrf_token, "Categories.csv", CATEGORIES_CSV)
        _upload(server, cookie_pair, csrf_token, "rogers_transactions.csv", ROGERS_CSV)
        status, _, inv_body = _raw_request(server.server_port, "GET", "/api/files/inventory", headers=auth_get)
        assert status == 200
        inv = json.loads(inv_body.decode("utf-8"))
        assert "account_coverage" in inv
        assert "simplii" in inv["account_coverage"]["missing_accounts"]

        # Manual raw archive endpoint
        status, _, arch_body = _raw_request(
            server.server_port,
            "POST",
            "/api/files/raw/archive",
            headers=auth_mut,
            body=json.dumps({"filenames": ["rogers_transactions.csv"]}).encode("utf-8"),
        )
        assert status == 200
        arch = json.loads(arch_body.decode("utf-8"))
        assert arch["archived"] == ["rogers_transactions.csv"]
        assert not (tmp_path / "data" / "raw" / "rogers_transactions.csv").exists()

        # Pre-paste Review Workbench GET / PUT (with pin_to_cache) + exclude_filtered clipboard
        proc_dir = tmp_path / "data" / "processed"
        proc_dir.mkdir(parents=True, exist_ok=True)
        header = ",".join(EXPECTED_LEDGER_COLUMNS)
        csv_v1 = (
            f"{header}\n"
            ',2026-10-01,WALMART SUPERCENTER,45.67,Food & Dining: Groceries,rogers_cc,,,Ok,ambiguous,No,,\n'
            ',2026-10-02,ART SHOP,19.99,Food & Dining: Groceries,rogers_cc,,,Ok,,Yes,Art supplies,\n'
        )
        csv_v2 = (
            f"{header}\n"
            ',2026-10-01,WALMART SUPERCENTER,45.67,Food & Dining: Fast Food,rogers_cc,,,Ok,ambiguous,No,,\n'
            ',2026-10-02,ART SHOP,19.99,Food & Dining: Groceries,rogers_cc,,,Ok,,Yes,Art supplies,\n'
        )
        (proc_dir / "consolidated_ledger_20261001_100000_aaaa1111.csv").write_text(csv_v1, encoding="utf-8")
        (proc_dir / "consolidated_ledger_20261002_100000_bbbb2222.csv").write_text(csv_v2, encoding="utf-8")
        (proc_dir / "consolidated_ledger_latest.csv").write_text(csv_v2, encoding="utf-8")
        (proc_dir / "run_manifest.jsonl").write_text(
            json.dumps({"timestamp": "20261002_100000", "total_output_rows": 2, "cache_hits": 1, "cache_misses": 1, "validation_passed": True, "output_filename": "consolidated_ledger_20261002_100000_bbbb2222.csv"}) + "\n",
            encoding="utf-8",
        )

        status, _, rev_body = _raw_request(server.server_port, "GET", "/api/output/latest", headers=auth_get)
        assert status == 200
        rev = json.loads(rev_body.decode("utf-8"))
        assert rev["summary"]["total"] == 2
        assert rev["summary"]["flagged"] == 1
        assert rev["summary"]["soft_filtered"] == 1

        status, _, upd_body = _raw_request(
            server.server_port,
            "PUT",
            "/api/output/latest",
            headers=auth_mut,
            body=json.dumps({
                "updates": [{"row_idx": 0, "Category": "Food & Dining: Groceries", "Suggested Filter": "No"}],
                "pin_to_cache": True,
            }).encode("utf-8"),
        )
        assert status == 200
        upd = json.loads(upd_body.decode("utf-8"))
        assert upd["updated_count"] == 1
        assert upd["pinned_count"] == 1
        cache_data = json.loads((tmp_path / "data" / "reference" / "merchant_cache.json").read_text(encoding="utf-8"))
        assert cache_data["WALMART SUPERCENTER||expense"]["locked"] is True

        # Clipboard exclude_filtered=True copies header + 1 unfiltered row
        with patch("src.ui.files.subprocess.run") as mock_pbcopy:
            status, _, clip_body = _raw_request(
                server.server_port,
                "POST",
                "/api/actions/clipboard",
                headers=auth_mut,
                body=json.dumps({"exclude_filtered": True}).encode("utf-8"),
            )
            assert status == 200
            clip = json.loads(clip_body.decode("utf-8"))
            assert clip["copied_rows"] == 1
            tsv_lines = mock_pbcopy.call_args.kwargs["input"].decode("utf-8").strip("\r\n").split("\n")
            assert len(tsv_lines) == 2

        # Run history and diff endpoints
        status, _, hist_body = _raw_request(server.server_port, "GET", "/api/runs/history", headers=auth_get)
        assert status == 200
        assert json.loads(hist_body.decode("utf-8"))["total_runs"] == 1

        status, _, diff_body = _raw_request(server.server_port, "GET", "/api/runs/diff", headers=auth_get)
        assert status == 200
        diff = json.loads(diff_body.decode("utf-8"))
        assert diff["available"] is True
        assert diff["category_changes_count"] == 1
    finally:
        _stop_server(server, thread)

