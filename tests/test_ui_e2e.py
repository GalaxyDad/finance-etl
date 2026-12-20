import ast
import http.client
import json
import os
import re
import shutil
import stat
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlsplit

import polars as pl

from src.etl import check_and_update_keywords_hash, normalize_merchant_name
from src.ui.files import EXPECTED_LEDGER_COLUMNS
from src.ui.security import SECURITY_HEADERS
from src.ui.server import create_ui_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def _raw_request(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    host_header: str | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15.0)
    try:
        req_headers = dict(headers or {})
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host_header if host_header is not None else f"127.0.0.1:{port}")
        for key, value in req_headers.items():
            conn.putheader(key, value)
        if body is not None and not any(k.lower() == "content-length" for k in req_headers):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def _stream_until_complete(port: int, cookie_pair: str, timeout: float = 20.0) -> list[tuple[str, dict]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    resp = None
    events: list[tuple[str, dict]] = []
    try:
        conn.putrequest("GET", "/api/jobs/stream", skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.putheader("Cookie", cookie_pair)
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.headers.get("Content-Type") or "")

        current_event = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("event: "):
                current_event = line[len("event: ") :]
            elif line.startswith("data: "):
                data_obj = json.loads(line[len("data: ") :])
                events.append((current_event, data_obj))
                if current_event == "status" and data_obj.get("running") is False:
                    break
        return events
    finally:
        if resp is not None:
            resp.close()
        conn.close()


def _upload_csv(
    port: int,
    cookie_pair: str,
    csrf_token: str,
    filename: str,
    content: bytes,
    allow_overwrite: bool = False,
) -> tuple[int, dict]:
    headers = {
        "Cookie": cookie_pair,
        "Origin": f"http://127.0.0.1:{port}",
        "X-CSRF-Token": csrf_token,
        "Content-Type": "application/octet-stream",
        "X-Upload-Filename": quote(filename),
    }
    if allow_overwrite:
        headers["X-Allow-Overwrite"] = "true"
    status, _, body = _raw_request(port, "POST", "/api/files/upload", headers=headers, body=content)
    return status, json.loads(body.decode("utf-8"))


ROGERS_CSV = (
    "Date,Activity Status,Merchant Name,Amount,Reference Number\n"
    "2026-10-05,Posted,WALMART SUPERCENTER,45.67,REF100\n"
    "2026-10-12,Posted,AMZN Mktp CA*123ABC,25.99,REF101\n"
).encode("utf-8")

SIMPLII_CSV = (
    " Date, Transaction Details, Funds Out, Funds In \n"
    "10/06/2026,MCDONALDS RESTAURANT,12.50,\n"
    "10/15/2026,PAYROLL DEPOSIT,,2500.00\n"
).encode("utf-8")

CIBC_CSV = (
    "2026-10-20,COSTCO WHOLESALE,113.60,,5223********3915\n"
).encode("utf-8")

WS_CHEQUING_CSV = (
    "transaction_date,transaction_type,transaction_sub_type,status,payee,amount\n"
    "2026-10-25,Deposit,Aft,Completed,ACME CORP,500.00\n"
).encode("utf-8")

WS_CREDIT_CSV = (
    "transaction_date,transaction_type,status,merchant,amount\n"
    "2026-10-26,Purchase,Completed,COFFEE SHOP,-5.75\n"
).encode("utf-8")

CATEGORIES_CSV = (
    "Category,Jenn Mike Category,Full Category\n"
    "Groceries,Food & Dining,Food & Dining: Groceries\n"
    "Fast Food,Food & Dining,Food & Dining: Fast Food\n"
    "Shopping,Shopping,Shopping: Electronics\n"
    "Salary,_Income,_Income: Salary\n"
).encode("utf-8")

REGISTER_CSV = (
    "Year Month,Date,Transaction Details,Amount,Category,Account,Note,Reporting Category\n"
    "2026-09,2026-09-30,WALMART SUPERCENTER,35.00,Food & Dining: Groceries,rogers_cc,,Food & Dining\n"
).encode("utf-8")

ORDER_HISTORY_CSV = (
    "Order ID,Ship Date,Carrier Name & Tracking Number,Total Amount,Product Name,Original Quantity\n"
    "701-1111111-1111111,2026-10-10T10:00:00Z,AMZL(123),25.99,USB-C Cable,1\n"
).encode("utf-8")

REFUND_DETAILS_CSV = (
    "Order ID,Refund Date,Refund Amount,Reversal Status\n"
    "701-9999999-9999999,2026-09-01T10:00:00Z,10.00,Completed\n"
).encode("utf-8")


class _E2EHTMLCSPAuditor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        assert "style" not in attr_map
        assert not any(k.startswith("on") for k in attr_map)
        assert tag_l not in {"style", "base", "iframe"}
        if tag_l == "script":
            self._in_script = True
            assert (attr_map.get("src") or "").startswith("/static/")
        if tag_l == "link":
            assert (attr_map.get("href") or "").startswith("/static/")
        for sub_attr in ("src", "action", "poster", "data", "srcset", "formaction"):
            val = (attr_map.get(sub_attr) or "").strip().lower()
            assert not (val.startswith("http://") or val.startswith("https://") or val.startswith("//"))
        if tag_l == "a":
            href = (attr_map.get("href") or "").strip()
            if href.lower().startswith("https://"):
                assert attr_map.get("target") == "_blank"
                rel_tokens = set((attr_map.get("rel") or "").lower().split())
                assert {"noopener", "noreferrer"}.issubset(rel_tokens)
                assert urlsplit(href).hostname in {
                    "www.rogersbank.com",
                    "www.simplii.com",
                    "www.cibconline.cibc.com",
                    "my.wealthsimple.com",
                    "help.wealthsimple.com",
                    "www.amazon.ca",
                }

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            assert not data.strip()
        assert "http://" not in data.lower()
        assert "https://" not in data.lower()


def test_full_e2e_user_journey_over_http_and_sse(tmp_path: Path, monkeypatch):
    # Prepare isolated workspace copy containing src/ so subprocesses run fully isolated
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shutil.copytree(
        REPO_ROOT / "src",
        workspace / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    server = create_ui_server(repo_root=workspace, host="127.0.0.1", port=0, idle_timeout_seconds=900.0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    try:
        port = server.server_port

        # 1. Security & Static Asset Audit
        status, _, _ = _raw_request(port, "GET", "/")
        assert status == 401

        status, _, _ = _raw_request(port, "GET", "/healthz", host_header="evil.example")
        assert status == 403

        status, headers, _ = _raw_request(port, "GET", f"/launch?token={server.session.bootstrap_token}")
        assert status == 302
        set_cookie = headers.get("Set-Cookie")
        assert set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
        cookie_pair = set_cookie.split(";", 1)[0]

        status, _, session_body = _raw_request(port, "GET", "/api/session", headers={"Cookie": cookie_pair})
        assert status == 200
        csrf_token = json.loads(session_body.decode("utf-8"))["csrf_token"]

        for asset_path in ("/", "/static/styles.css", "/static/app.js"):
            status, asset_headers, asset_bytes = _raw_request(
                port, "GET", asset_path, headers={"Cookie": cookie_pair}
            )
            assert status == 200
            for sec_k, sec_v in SECURITY_HEADERS.items():
                assert asset_headers.get(sec_k) == sec_v
            text = asset_bytes.decode("utf-8")
            assert "http://" not in text.lower()
            if asset_path == "/":
                auditor = _E2EHTMLCSPAuditor()
                auditor.feed(text)
                auditor.close()
            else:
                assert "https://" not in text.lower()

        # 2. Full Guided File Intake Journey (all 5 bank + 4 reference CSVs)
        uploads = [
            ("rogers_transactions.csv", ROGERS_CSV),
            ("simplii.csv", SIMPLII_CSV),
            ("bank_october.csv", CIBC_CSV),  # generic name -> cibc_bank_october.csv
            ("chequing-activities.csv", WS_CHEQUING_CSV),
            ("credit-card-activities.csv", WS_CREDIT_CSV),
            ("Categories_export.csv", CATEGORIES_CSV),
            ("Register_copy.csv", REGISTER_CSV),
            ("Order History (1).csv", ORDER_HISTORY_CSV),
            ("Refund Details (1).csv", REFUND_DETAILS_CSV),
        ]
        for fname, data in uploads:
            status, res = _upload_csv(port, cookie_pair, csrf_token, fname, data)
            assert status == 200, f"Upload failed for {fname}: {res}"

        assert (workspace / "data" / "raw" / "cibc_bank_october.csv").is_file()

        # Duplicate raw upload auto-timestamps without overwriting existing file
        rogers_dup_csv = (
            "Date,Activity Status,Merchant Name,Amount,Reference Number\n"
            "2026-10-05,Posted,WALMART SUPERCENTER,45.67,REF100\n"
        ).encode("utf-8")
        status, dup_res = _upload_csv(port, cookie_pair, csrf_token, "rogers_transactions.csv", rogers_dup_csv)
        assert status == 200
        assert dup_res["renamed"] is True
        assert dup_res["overwritten"] is False
        assert dup_res["target_filename"] != "rogers_transactions.csv"
        assert (workspace / "data" / "raw" / "rogers_transactions.csv").read_bytes() == ROGERS_CSV
        assert (workspace / "data" / "raw" / dup_res["target_filename"]).read_bytes() == rogers_dup_csv

        # Reference overwrite protection: 409 without flag, 200 with X-Allow-Overwrite: true
        status, _ = _upload_csv(port, cookie_pair, csrf_token, "Order History.csv", ORDER_HISTORY_CSV)
        assert status == 409
        status, res = _upload_csv(
            port, cookie_pair, csrf_token, "Order History.csv", ORDER_HISTORY_CSV, allow_overwrite=True
        )
        assert status == 200 and res["overwritten"] is True

        # Inventory check
        status, _, inv_body = _raw_request(port, "GET", "/api/files/inventory", headers={"Cookie": cookie_pair})
        assert status == 200
        inv = json.loads(inv_body.decode("utf-8"))
        assert len(inv["raw_files"]) == 6
        assert all(item["recognized"] is True for item in inv["raw_files"])
        assert len(inv["reference_files"]) == 4
        assert all(item["present"] is True for item in inv["reference_files"])

        # 3. In-App Rule Update & Cache Invalidation
        ref_dir = workspace / "data" / "reference"
        cache_path = ref_dir / "merchant_cache.json"
        cache_path.write_text(json.dumps({"DUMMY": {"category": "Food & Dining: Groceries"}}), encoding="utf-8")

        mut_headers = {
            "Cookie": cookie_pair,
            "Origin": f"http://127.0.0.1:{port}",
            "X-CSRF-Token": csrf_token,
            "Content-Type": "application/json",
        }
        status, _, rule_body = _raw_request(
            port,
            "PUT",
            "/api/rules/category_hints",
            headers=mut_headers,
            body=json.dumps({"content": "# Hints\nMcDonalds -> Food & Dining: Fast Food\n"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(rule_body.decode("utf-8"))["cache_invalidated"] is True
        assert not cache_path.exists()

        cache_path.write_text(json.dumps({"DUMMY": {"category": "Food & Dining: Groceries"}}), encoding="utf-8")
        status, _, rule_body = _raw_request(
            port,
            "PUT",
            "/api/rules/personal_keywords",
            headers=mut_headers,
            body=json.dumps({"content": "# Personal\nArt supplies\n"}).encode("utf-8"),
        )
        assert status == 200
        assert json.loads(rule_body.decode("utf-8"))["cache_invalidated"] is True
        assert not cache_path.exists()

        # 4. Live Dry-Run Preview via POST /api/jobs/pipeline + SSE
        status, _, _ = _raw_request(
            port,
            "POST",
            "/api/jobs/pipeline",
            headers=mut_headers,
            body=json.dumps({"dry_run": True, "since_last_register": True, "lookback_days": 2}).encode("utf-8"),
        )
        assert status == 202
        dry_events = _stream_until_complete(port, cookie_pair)
        dry_stages = {d["stage"]: d["status"] for et, d in dry_events if et == "stage"}
        assert dry_stages["extract"] == "completed"
        assert dry_stages["amazon"] == "completed"
        assert dry_stages["categorize"] == "skipped"
        assert dry_stages["validate"] == "skipped"
        assert dry_stages["export"] == "skipped"
        dry_logs = "\n".join(d.get("line", "") for et, d in dry_events if et == "log")
        assert "[DRY-RUN] Merchant Cache Breakdown:" in dry_logs
        dry_terminal = [d for et, d in dry_events if et == "status" and d.get("running") is False][-1]
        assert dry_terminal["exit_code"] == 0

        # 5. Full Offline Cached Pipeline Execution + 13-Column Export + --archive-raw
        merchant_map = {
            "WALMART SUPERCENTER": ("Food & Dining: Groceries", "No", ""),
            "USB-C Cable": ("Shopping: Electronics", "No", ""),
            "MCDONALDS RESTAURANT": ("Food & Dining: Fast Food", "No", ""),
            "PAYROLL DEPOSIT": ("_Income: Salary", "No", ""),
            "COSTCO WHOLESALE": ("Food & Dining: Groceries", "No", ""),
            "ACME CORP": ("_Income: Salary", "No", ""),
            "COFFEE SHOP": ("Food & Dining: Fast Food", "No", ""),
        }
        cache_dict = {}
        for raw_name, (cat, filt, reason) in merchant_map.items():
            entry = {
                "category": cat,
                "categorization_explanation": "Cached test mapping",
                "flag": "",
                "suggested_filter": filt,
                "filter_reason": reason,
            }
            cache_dict[raw_name] = entry
            cache_dict[normalize_merchant_name(raw_name)] = entry
        cache_path.write_text(json.dumps(cache_dict, indent=2), encoding="utf-8")
        check_and_update_keywords_hash(
            str(ref_dir),
            personal_keywords=["Art supplies"],
            exclusion_keywords=[],
            category_hints=["McDonalds -> Food & Dining: Fast Food"],
        )

        status, _, _ = _raw_request(
            port,
            "POST",
            "/api/jobs/pipeline",
            headers=mut_headers,
            body=json.dumps(
                {
                    "dry_run": False,
                    "since_last_register": True,
                    "lookback_days": 2,
                    "no_clipboard": True,
                    "archive_raw": True,
                    "abort_on_validation_failure": True,
                }
            ).encode("utf-8"),
        )
        assert status == 202
        full_events = _stream_until_complete(port, cookie_pair)
        full_terminal = [d for et, d in full_events if et == "status" and d.get("running") is False][-1]
        assert full_terminal["exit_code"] == 0, "\n".join(d.get("line", "") for et, d in full_events if et == "log")

        full_stages = {d["stage"]: d["status"] for et, d in full_events if et == "stage"}
        for stage_name in ("extract", "amazon", "categorize", "validate", "export"):
            assert full_stages[stage_name] == "completed", f"Stage {stage_name} was {full_stages.get(stage_name)}"

        # Validate 13-column schema, Amazon expansion, and sign conventions
        latest_csv = workspace / "data" / "processed" / "consolidated_ledger_latest.csv"
        assert latest_csv.is_file()
        out_df = pl.read_csv(latest_csv, infer_schema_length=0, null_values=[""])
        assert list(out_df.columns) == EXPECTED_LEDGER_COLUMNS

        amazon_rows = out_df.filter(pl.col("Note") == "Amazon")
        assert len(amazon_rows) == 1
        assert "USB-C Cable" in amazon_rows["Transaction Details"][0]

        walmart_amt = float(out_df.filter(pl.col("Transaction Details") == "WALMART SUPERCENTER")["Amount"][0])
        payroll_amt = float(out_df.filter(pl.col("Transaction Details") == "PAYROLL DEPOSIT")["Amount"][0])
        assert walmart_amt > 0, "Expense must be positive"
        assert payroll_amt < 0, "Income must be negative"

        manifest_lines = (workspace / "data" / "processed" / "run_manifest.jsonl").read_text(encoding="utf-8").splitlines()
        last_manifest = json.loads(manifest_lines[-1])
        assert last_manifest["validation_passed"] is True

        # Verify --archive-raw moved files and inventory reflects archived_batches_count == 1
        status, _, inv_after_body = _raw_request(port, "GET", "/api/files/inventory", headers={"Cookie": cookie_pair})
        assert status == 200
        inv_after = json.loads(inv_after_body.decode("utf-8"))
        assert inv_after["archived_batches_count"] == 1
        assert inv_after["raw_files"] == []

        # 6. One-Click Clipboard Re-Copy Verification using stub pbcopy in PATH
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        clipboard_out = tmp_path / "clipboard.tsv"
        pbcopy_stub = bin_dir / "pbcopy"
        pbcopy_stub.write_text(f'#!/usr/bin/env bash\ncat > "{clipboard_out}"\n', encoding="utf-8")
        pbcopy_stub.chmod(stat.S_IRWXU)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

        status, _, clip_body = _raw_request(port, "POST", "/api/actions/clipboard", headers=mut_headers)
        assert status == 200
        clip_res = json.loads(clip_body.decode("utf-8"))
        assert clip_res["ok"] is True
        assert clip_res["copied_rows"] == len(out_df)

        tsv_lines = clipboard_out.read_text(encoding="utf-8").strip("\r\n").split("\n")
        assert len(tsv_lines) == len(out_df) + 1
        assert tsv_lines[0].split("\t") == EXPECTED_LEDGER_COLUMNS
        assert len(tsv_lines[1].split("\t")) == 13

        # 7. Verify Review Workbench, Cache Inspector, Run History & Diff endpoints
        status, _, rev_body = _raw_request(port, "GET", "/api/output/latest", headers={"Cookie": cookie_pair})
        assert status == 200
        assert json.loads(rev_body.decode("utf-8"))["summary"]["total"] == len(out_df)

        status, _, cache_body = _raw_request(port, "GET", "/api/cache", headers={"Cookie": cookie_pair})
        assert status == 200
        assert json.loads(cache_body.decode("utf-8"))["total_count"] >= 1

        status, _, hist_body = _raw_request(port, "GET", "/api/runs/history", headers={"Cookie": cookie_pair})
        assert status == 200
        assert json.loads(hist_body.decode("utf-8"))["total_runs"] == 1

        status, _, diff_body = _raw_request(port, "GET", "/api/runs/diff", headers={"Cookie": cookie_pair})
        assert status == 200
        assert "available" in json.loads(diff_body.decode("utf-8"))
    finally:
        server.shutdown()
        thread.join(timeout=2.0)
        server.server_close()


# 7. Automated Codebase Policy Assertions (AGENTS.md Rules 2, 3, 10)
def test_codebase_policy_zero_prints_and_zero_ui_dependencies():
    bad_prints = []
    for py_file in (REPO_ROOT / "src").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "print":
                bad_prints.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
    assert bad_prints == [], f"Forbidden print() calls found: {bad_prints}"

    req_lines = [
        line.strip()
        for line in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    pkg_names = {re.split(r"[<>=!~;\s]+", line)[0].lower() for line in req_lines}
    assert pkg_names == {"polars", "pytest", "google-genai", "python-dotenv"}
