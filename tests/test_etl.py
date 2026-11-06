import os
import polars as pl
from src.etl import process_bank_data, call_gemini_categorization, format_output, validate_pipeline, check_and_update_keywords_hash

def test_pipeline_end_to_end(mock_data_dir, monkeypatch):
    raw_dir = mock_data_dir['raw_dir']
    processed_dir = mock_data_dir['processed_dir']
    reference_dir = mock_data_dir['reference_dir']
    
    def mock_call_gemini(merchants, ref_dir):
        return {
            'WALMART SUPERCENTER': {'category': 'Food & Dining: Groceries', 'categorization_explanation': 'Grocery store', 'flag': '', 'suggested_filter': 'No', 'filter_reason': ''},
            'PAYMENT - THANK YOU': {'category': 'Transfer', 'categorization_explanation': 'Card payment', 'flag': '', 'suggested_filter': 'Yes', 'filter_reason': 'Credit card payment'},
            'MCDONALDS RESTAURANT': {'category': 'Food & Dining: Fast Food', 'categorization_explanation': 'Fast food chain', 'flag': '', 'suggested_filter': 'No', 'filter_reason': ''},
            'PAYROLL DEPOSIT': {'category': '_Income: Bonus', 'categorization_explanation': 'Payroll income', 'flag': '', 'suggested_filter': 'No', 'filter_reason': ''},
            'PAYMENT THANK YOU': {'category': 'Transfer', 'categorization_explanation': 'Card payment', 'flag': '', 'suggested_filter': 'Yes', 'filter_reason': 'Credit card payment'},
            'COSTCO WHOLESALE': {'category': 'Food & Dining: Groceries', 'categorization_explanation': 'Wholesale club', 'flag': 'Unsure about bulk store', 'suggested_filter': 'No', 'filter_reason': ''},
            'Deposit': {'category': 'Transfer', 'categorization_explanation': 'Bank deposit', 'flag': '', 'suggested_filter': 'No', 'filter_reason': ''},
            'Mcdonalds 23192': {'category': 'Food & Dining: Fast Food', 'categorization_explanation': 'Fast food chain', 'flag': '', 'suggested_filter': 'No', 'filter_reason': ''},
            'Payment': {'category': 'Transfer', 'categorization_explanation': 'Internal payment', 'flag': '', 'suggested_filter': 'Yes', 'filter_reason': 'Internal'}
        }
    
    from src.amazon import AmazonProcessor
    # 1. Process Bank Data
    raw_df = process_bank_data(raw_dir)
    amazon_processor = AmazonProcessor(reference_dir)
    df = amazon_processor.process_transactions(raw_df)
    personal_items_profile = amazon_processor.get_personal_items_profile()
    
    assert len(df) == 9
    assert df.schema['Date'] == pl.Date
    
    # Verify amounts
    costco = df.filter(pl.col('Transaction Details') == 'COSTCO WHOLESALE')
    assert costco['Amount'][0] == -113.60
    
    payment = df.filter(pl.col('Transaction Details') == 'PAYMENT THANK YOU')
    assert payment['Amount'][0] == 200.00

    ws_act = df.filter(pl.col('Transaction Details') == 'Deposit')
    assert ws_act['Amount'][0] == 5000.0
    assert ws_act['Account'][0] == 'wealthsimple_activities'

    ws_cc = df.filter(pl.col('Transaction Details') == 'Mcdonalds 23192')
    assert ws_cc['Amount'][0] == -12.86
    assert ws_cc['Account'][0] == 'wealthsimple_credit'
    
    # Verify blank merchant fallback
    ws_payment = df.filter(pl.col('Transaction Details') == 'Payment')
    assert ws_payment['Amount'][0] == 200.00
    
    # 2. Extract unique merchants and call Gemini
    unique_merchants = df['Transaction Details'].unique().to_list()
    mapping = mock_call_gemini(unique_merchants, reference_dir)
    
    # 3. Format Output
    output_df = format_output(df, mapping)
    
    # Check blank columns
    assert output_df['Year Month'][0] == ""
    assert output_df['Reporting Category'][0] == ""
    
    # Check Flag and Filter
    walmart_out = output_df.filter(pl.col('Transaction Details') == 'WALMART SUPERCENTER')
    assert walmart_out['Category'][0] == 'Food & Dining: Groceries'
    assert walmart_out['Categorization Explanation'][0] == 'Grocery store'
    assert walmart_out['Suggested Filter'][0] == 'No'
    
    payment_out = output_df.filter(pl.col('Transaction Details') == 'PAYMENT THANK YOU')
    assert payment_out['Amount'][0] == -200.00
    assert payment_out['Suggested Filter'][0] == 'Yes'
    assert payment_out['Filter Reason'][0] == 'Credit card payment'
    
    costco_out = output_df.filter(pl.col('Transaction Details') == 'COSTCO WHOLESALE')
    assert costco_out['Amount'][0] == 113.60
    assert costco_out['LLM Categorization Flag'][0] == 'Unsure about bulk store'
    
    # Check sorting
    # Data has dates: 2023-10-01, 2023-10-02, 2023-10-05, 2023-10-15, 2023-10-20, 2023-10-21
    # Sorted chronologically:
    dates = output_df['Date'].to_list()
    # Ensure they are strings "YYYY-MM-DD"
    assert type(dates[0]) == str
    assert dates == sorted(dates)
    assert dates[0] == '2023-10-01'
    
    # 4. Validate Pipeline
    is_valid, messages = validate_pipeline(raw_df, df, output_df)
    assert is_valid is True
    assert "[SUCCESS]" in messages[-1]

def test_validate_pipeline_failures():
    # Create mock dataframes with mismatches
    raw_df = pl.DataFrame({
        "Date": ["2023-01-01", "2023-01-02"],
        "Transaction Details": ["Merchant A", "Merchant B"],
        "Amount": [10.0, -5.0],
        "Account": ["acc1", "acc2"]
    }).with_columns(pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d"))
    
    # Drop a row and change amount
    final_df = pl.DataFrame({
        "Date": ["2023-01-01"],
        "Transaction Details": ["Merchant A"],
        "Amount": [10.0],
        "Account": ["acc1"],
        "Category": ["UNCATEGORIZED"]
    })
    
    is_valid, messages = validate_pipeline(raw_df, raw_df, final_df)
    assert is_valid is False
    assert any("Row count mismatch" in msg for msg in messages)
    assert any("Balance mismatch" in msg for msg in messages)
    assert any("missing in the final output" in msg for msg in messages)

import pytest
import glob
from src.etl import BANK_PARSERS

@pytest.mark.parametrize("parser", BANK_PARSERS, ids=lambda p: p.__class__.__name__)
def test_production_parser_drift(parser):
    raw_dir = "data/raw"
    import fnmatch
    if not os.path.isdir(raw_dir):
        pytest.skip(f"{raw_dir} does not exist.")
        
    files = sorted(
        os.path.join(raw_dir, f)
        for f in os.listdir(raw_dir)
        if fnmatch.fnmatch(f.lower(), parser.file_pattern.lower())
    )
    if not files:
        pytest.skip(f"No real files found for {parser.__class__.__name__}")
        
    filepath = files[0]
    
    import tempfile
    
    with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
        head_lines = [f.readline() for _ in range(5)]
        
    with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.csv') as tmp:
        for line in head_lines:
            if line:
                tmp.write(line)
        tmp_path = tmp.name
        
    try:
        df = parser.parse(tmp_path)
        assert set(df.columns) == {"Date", "Transaction Details", "Amount", "Account", "Reference Number"}
    finally:
        os.remove(tmp_path)


def test_process_bank_data_empty_dir(tmp_path):
    empty_raw = tmp_path / "raw"
    empty_raw.mkdir()
    df = process_bank_data(str(empty_raw))
    assert isinstance(df, pl.DataFrame)
    assert len(df) == 0


def test_bank_parsers_date_format_resilience(tmp_path):
    import datetime
    from src.etl import RogersParser, SimpliiParser, CIBCParser

    # Test Rogers parser with MM/DD/YYYY format
    rogers_file = tmp_path / "rogers_transactions_alt.csv"
    rogers_file.write_text("Date,Activity Status,Merchant Name,Amount\n10/05/2023,Posted,TEST MERCHANT,50.00\n")
    rogers_df = RogersParser().parse(str(rogers_file))
    assert len(rogers_df) == 1
    assert rogers_df["Date"][0] == datetime.date(2023, 10, 5)

    # Test Simplii parser with YYYY-MM-DD format
    simplii_file = tmp_path / "simplii_alt.csv"
    simplii_file.write_text("Date,Transaction Details,Funds Out,Funds In\n2023-10-06,TEST MERCHANT,25.00,\n")
    simplii_df = SimpliiParser().parse(str(simplii_file))
    assert len(simplii_df) == 1
    assert simplii_df["Date"][0] == datetime.date(2023, 10, 6)

    # Test CIBC parser with MM/DD/YYYY format
    cibc_file = tmp_path / "cibc_alt.csv"
    cibc_file.write_text("10/07/2023,TEST MERCHANT,15.00,,5223********3915\n")
    cibc_df = CIBCParser().parse(str(cibc_file))
    assert len(cibc_df) == 1
    assert cibc_df["Date"][0] == datetime.date(2023, 10, 7)


def test_wealthsimple_custom_activity_parsers(tmp_path):
    import datetime
    from src.etl import WSActivitiesParser, WSCreditParser

    chequing_file = tmp_path / "chequing-activities-2026-11-05.csv"
    chequing_file.write_text(
        "transaction_date,transaction_time,account_number,account_type,transaction_type,transaction_sub_type,status,payee,payee_email,amount,currency,notes\n"
        "2026-07-01,00:00:00,44916765,Chequing,Interest,,Completed,,,19.53,CAD,\n"
        "2026-07-02,22:46:33,44916765,Chequing,Withdrawal,Aft,Completed,RMG MTG,,-1185.70,CAD,\n"
        "2026-07-13,21:29:24,44916765,Chequing,Internal Transfer,Source,Completed,,,-725.00,CAD,\n"
    )
    ws_act_df = WSActivitiesParser().parse(str(chequing_file))
    assert len(ws_act_df) == 3
    assert ws_act_df["Date"].to_list() == [
        datetime.date(2026, 7, 1),
        datetime.date(2026, 7, 2),
        datetime.date(2026, 7, 13),
    ]
    assert ws_act_df["Transaction Details"].to_list() == [
        "Interest",
        "RMG MTG",
        "Internal Transfer - Source",
    ]
    assert ws_act_df["Amount"].to_list() == [19.53, -1185.70, -725.00]
    assert ws_act_df["Account"].to_list() == ["wealthsimple_activities"] * 3

    cc_file = tmp_path / "credit-card-activities-2026-11-05.csv"
    cc_file.write_text(
        "transaction_date,transaction_type,status,merchant,amount,currency,notes,category\n"
        "2026-10-31,Purchase,Completed,Amazon.Ca*X13Yo4Do3,-12.48,CAD,,Other shopping\n"
        "2026-10-27,Payment,Completed,,851.70,CAD,,Uncategorized\n"
    )
    ws_cc_df = WSCreditParser().parse(str(cc_file))
    assert len(ws_cc_df) == 2
    assert ws_cc_df["Date"].to_list() == [
        datetime.date(2026, 10, 31),
        datetime.date(2026, 10, 27),
    ]
    assert ws_cc_df["Transaction Details"].to_list() == [
        "Amazon.Ca*X13Yo4Do3",
        "Payment",
    ]
    assert ws_cc_df["Amount"].to_list() == [-12.48, 851.70]
    assert ws_cc_df["Account"].to_list() == ["wealthsimple_credit"] * 2


def test_format_output_unmapped_defaults():
    import datetime
    df = pl.DataFrame({
        "Date": [datetime.date(2023, 10, 1)],
        "Transaction Details": ["UNMAPPED MERCHANT"],
        "Amount": [-10.0],
        "Account": ["rogers_cc"]
    })
    mapping = {}
    out = format_output(df, mapping)
    assert out["Amount"][0] == 10.0
    assert out["Category"][0] == "UNCATEGORIZED"
    assert out["LLM Categorization Flag"][0] == "LLM Failure"
    assert out["Suggested Filter"][0] == "No"
    assert out["Filter Reason"][0] == ""


def test_format_output_preserves_existing_note():
    import datetime
    df = pl.DataFrame({
        "Date": [datetime.date(2023, 10, 1)],
        "Transaction Details": ["3x Item B"],
        "Amount": [-15.50],
        "Account": ["rogers_cc"],
        "Note": ["Amazon"]
    })
    mapping = {
        "3x Item B": {"category": "Shopping", "flag": "", "suggested_filter": "No", "filter_reason": ""}
    }
    out = format_output(df, mapping)
    assert out["Transaction Details"][0] == "3x Item B"
    assert out["Note"][0] == "Amazon"
    assert out["Category"][0] == "Shopping"




def test_same_day_identical_transactions_preserved(tmp_path):
    simplii_file = tmp_path / "simplii_dups.csv"
    simplii_file.write_text("Date,Transaction Details,Funds Out,Funds In\n10/02/2023,COFFEE SHOP,3.50,\n10/02/2023,COFFEE SHOP,3.50,\n")
    df = process_bank_data(str(tmp_path))
    assert len(df) == 2


def test_rogers_reference_number_deduplication(tmp_path):
    rogers_file1 = tmp_path / "rogers_transactions1.csv"
    rogers_file1.write_text("Date,Merchant Name,Amount,Reference Number\n2023-10-01,STORE A,10.00,\"REF123\"\n2023-10-02,STORE B,20.00,\"REF124\"\n")
    rogers_file2 = tmp_path / "rogers_transactions2.csv"
    rogers_file2.write_text("Date,Merchant Name,Amount,Reference Number\n2023-10-02,STORE B,20.00,\"REF124\"\n2023-10-03,STORE C,30.00,\"REF125\"\n")
    df = process_bank_data(str(tmp_path))
    assert len(df) == 3


def test_validate_pipeline_amazon_balance_mismatch():
    raw_df = pl.DataFrame({
        "Date": ["2023-01-01"],
        "Transaction Details": ["Amazon"],
        "Amount": [-100.0],
        "Account": ["rogers_cc"]
    }).with_columns(pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d"))

    post_expansion_df = pl.DataFrame({
        "Date": ["2023-01-01"],
        "Transaction Details": ["Item 1"],
        "Amount": [-50.0],
        "Account": ["rogers_cc"]
    }).with_columns(pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d"))

    final_df = pl.DataFrame({
        "Date": ["2023-01-01"],
        "Transaction Details": ["Item 1"],
        "Amount": [-50.0],
        "Account": ["rogers_cc"],
        "Category": ["Groceries"]
    })

    is_valid, messages = validate_pipeline(raw_df, post_expansion_df, final_df)
    assert is_valid is False
    assert any("Amazon expansion balance mismatch" in msg for msg in messages)

def test_call_gemini_categorization_personal_keywords(mock_data_dir, monkeypatch):
    from unittest.mock import MagicMock
    from src.etl import call_gemini_categorization
    import os
    
    reference_dir = mock_data_dir['reference_dir']
    
    mock_client = MagicMock()
    mock_response = MagicMock()
    # Provide a dummy JSON response so the parser doesn't fail
    mock_response.text = '{"TEST MERCHANT": {"category": "Transfer", "categorization_explanation": "Test explanation", "flag": "", "suggested_filter": "No", "filter_reason": ""}}'
    mock_client.models.generate_content.return_value = mock_response
    
    # Mock genai.Client
    mock_genai = MagicMock()
    mock_genai.Client.return_value = mock_client
    monkeypatch.setattr('src.etl.genai', mock_genai)
    
    unique_merchants = ['TEST MERCHANT']
    personal_keywords = ['custom_word_1', 'custom_word_2']
    
    # Clear cache before running to force API call
    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        os.remove(cache_path)
    
    # Call function
    call_gemini_categorization(unique_merchants, reference_dir, personal_items_profile=[], personal_keywords=personal_keywords)
    
    # Extract the prompt used
    call_args = mock_client.models.generate_content.call_args
    prompt_used = call_args.kwargs['contents']
    
    assert "Personal Filtering Keywords (Soft filter these):" in prompt_used
    assert "custom_word_1" in prompt_used
    assert "custom_word_2" in prompt_used
    assert "custom_word_2" in prompt_used

def test_call_gemini_categorization_exclusion_keywords(mock_data_dir, monkeypatch):
    from unittest.mock import MagicMock
    from src.etl import call_gemini_categorization
    import os
    
    reference_dir = mock_data_dir['reference_dir']
    
    mock_client = MagicMock()
    mock_response = MagicMock()
    # Provide a dummy JSON response so the parser doesn't fail
    mock_response.text = '{"TEST MERCHANT": {"category": "Transfer", "categorization_explanation": "Test explanation", "flag": "", "suggested_filter": "No", "filter_reason": ""}}'
    mock_client.models.generate_content.return_value = mock_response
    
    # Mock genai.Client
    mock_genai = MagicMock()
    mock_genai.Client.return_value = mock_client
    monkeypatch.setattr('src.etl.genai', mock_genai)
    
    unique_merchants = ['TEST MERCHANT']
    exclusion_keywords = ['exclusion_1', 'exclusion_2']
    
    # Clear cache before running to force API call
    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        os.remove(cache_path)
    
    # Call function
    call_gemini_categorization(unique_merchants, reference_dir, personal_items_profile=[], exclusion_keywords=exclusion_keywords)
    
    # Extract the prompt used
    call_args = mock_client.models.generate_content.call_args
    prompt_used = call_args.kwargs['contents']
    
    assert "Personal Filtering Exclusions (NEVER soft filter these):" in prompt_used
    assert "exclusion_1" in prompt_used
    assert "exclusion_2" in prompt_used
def test_call_gemini_categorization_category_hints(mock_data_dir, monkeypatch):
    from unittest.mock import MagicMock
    from src.etl import call_gemini_categorization
    import os
    
    reference_dir = mock_data_dir['reference_dir']
    
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = '{"TEST MERCHANT": {"category": "Transfer", "categorization_explanation": "Test explanation", "flag": "", "suggested_filter": "No", "filter_reason": ""}}'
    mock_client.models.generate_content.return_value = mock_response
    
    mock_genai = MagicMock()
    mock_genai.Client.return_value = mock_client
    monkeypatch.setattr('src.etl.genai', mock_genai)
    
    unique_merchants = ['TEST MERCHANT']
    category_hints = ['McDonalds -> Fast Food']
    
    # Clear cache before running to force API call
    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        os.remove(cache_path)
    
    # Call function
    call_gemini_categorization(unique_merchants, reference_dir, personal_items_profile=[], personal_keywords=[], category_hints=category_hints)
    
    # Extract the prompt used
    call_args = mock_client.models.generate_content.call_args
    prompt_used = call_args.kwargs['contents']
    
    assert "User Semantic Concepts (Category Hints - PRIORITIZE THESE):" in prompt_used
    assert "McDonalds -> Fast Food" in prompt_used

def test_keywords_cache_invalidation(tmp_path):
    ref_dir = str(tmp_path)
    cache_file = tmp_path / "merchant_cache.json"
    cache_file.write_text('{"MERCHANT": {"category": "Groceries"}}')
    
    # Run 1: First set of keywords
    keywords_v1 = ["Art supplies", "Gaming"]
    invalidated = check_and_update_keywords_hash(ref_dir, keywords_v1)
    assert invalidated is False
    assert cache_file.exists()
    
    # Run 2: Same keywords -> cache should NOT be invalidated
    invalidated = check_and_update_keywords_hash(ref_dir, keywords_v1)
    assert invalidated is False
    assert cache_file.exists()
    
    # Run 3: Changed keywords -> cache should be invalidated (file removed)
    keywords_v2 = ["Art supplies", "Gaming", "Video games"]
    invalidated = check_and_update_keywords_hash(ref_dir, keywords_v2)
    assert invalidated is True
    assert not cache_file.exists()

    # Re-create cache for next test
    cache_file.write_text('{"MERCHANT": {"category": "Groceries"}}')
    
    # Run 4: Reordering keywords -> cache should NOT be invalidated (hash should be identical)
    keywords_v3 = ["Gaming", "Video games", "Art supplies"]
    invalidated = check_and_update_keywords_hash(ref_dir, keywords_v3)
    assert invalidated is False
    assert cache_file.exists()

    # Run 5: Removing all keywords -> cache should be invalidated
    keywords_v4 = []
    invalidated = check_and_update_keywords_hash(ref_dir, keywords_v4)
    assert invalidated is True
    assert not cache_file.exists()
    
    # Run 6: Adding category hints (while keywords empty) -> cache should be invalidated
    cache_file.write_text('{"MERCHANT": {"category": "Groceries"}}')
    hints_v1 = ["Hint 1"]
    invalidated = check_and_update_keywords_hash(ref_dir, personal_keywords=[], category_hints=hints_v1)
    assert invalidated is True
    assert not cache_file.exists()
    
    # Run 7: Changing personal_keywords while holding category_hints constant -> cache invalidated
    cache_file.write_text('{"MERCHANT": {"category": "Groceries"}}')
    keywords_v5 = ["New Keyword"]
    invalidated = check_and_update_keywords_hash(ref_dir, personal_keywords=keywords_v5, category_hints=hints_v1)
    assert invalidated is True
    assert not cache_file.exists()
    
    # Run 8: Changing category_hints while holding personal_keywords constant -> cache invalidated
    cache_file.write_text('{"MERCHANT": {"category": "Groceries"}}')
    hints_v2 = ["Hint 1", "Hint 2"]
    invalidated = check_and_update_keywords_hash(ref_dir, personal_keywords=keywords_v5, category_hints=hints_v2)
    assert invalidated is True
    assert not cache_file.exists()


def test_call_gemini_fallback_on_503_service_unavailable(mock_data_dir, monkeypatch):
    from unittest.mock import MagicMock
    from src.etl import call_gemini_categorization
    import os

    monkeypatch.setattr('time.sleep', lambda s: None)
    reference_dir = mock_data_dir['reference_dir']

    mock_client = MagicMock()
    mock_success_response = MagicMock()
    mock_success_response.text = '{"TEST_503": {"category": "Food & Dining: Groceries", "categorization_explanation": "Grocery store", "flag": "", "suggested_filter": "No", "filter_reason": ""}}'

    class UnavailableError(Exception):
        code = 503

    models_called = []
    def side_effect(model, contents, config):
        models_called.append(model)
        if model == 'gemini-3.6-flash':
            raise UnavailableError("503 UNAVAILABLE: Model experiencing high demand")
        return mock_success_response

    mock_client.models.generate_content.side_effect = side_effect
    mock_genai = MagicMock()
    mock_genai.Client.return_value = mock_client
    monkeypatch.setattr('src.etl.genai', mock_genai)

    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        os.remove(cache_path)

    result = call_gemini_categorization(['TEST_503'], reference_dir)
    assert 'TEST_503' in result
    assert result['TEST_503']['category'] == 'Food & Dining: Groceries'
    # gemini-3.6-flash should have been tried 3 times before falling back to gemini-3.5-flash
    assert models_called.count('gemini-3.6-flash') == 3
    assert 'gemini-3.5-flash' in models_called


def test_call_gemini_fallback_on_429_rate_limit(mock_data_dir, monkeypatch):
    from unittest.mock import MagicMock
    from src.etl import call_gemini_categorization
    import os

    monkeypatch.setattr('time.sleep', lambda s: None)
    reference_dir = mock_data_dir['reference_dir']

    mock_client = MagicMock()
    mock_success_response = MagicMock()
    mock_success_response.text = '{"TEST_429": {"category": "Food & Dining: Groceries", "categorization_explanation": "Grocery store", "flag": "", "suggested_filter": "No", "filter_reason": ""}}'

    class QuotaError(Exception):
        code = 429

    models_called = []
    def side_effect(model, contents, config):
        models_called.append(model)
        if model == 'gemini-3.6-flash':
            raise QuotaError("429 ResourceExhausted: Quota exceeded")
        return mock_success_response

    mock_client.models.generate_content.side_effect = side_effect
    mock_genai = MagicMock()
    mock_genai.Client.return_value = mock_client
    monkeypatch.setattr('src.etl.genai', mock_genai)

    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        os.remove(cache_path)

    result = call_gemini_categorization(['TEST_429'], reference_dir)
    assert 'TEST_429' in result
    assert result['TEST_429']['category'] == 'Food & Dining: Groceries'
    # gemini-3.6-flash should only be attempted once on 429 before immediately falling back
    assert models_called.count('gemini-3.6-flash') == 1
    assert 'gemini-3.5-flash' in models_called


def test_call_gemini_defensive_json_parsing_list_format(mock_data_dir, monkeypatch):
    from unittest.mock import MagicMock
    from src.etl import call_gemini_categorization
    import os

    reference_dir = mock_data_dir['reference_dir']
    mock_client = MagicMock()
    mock_response = MagicMock()
    # Simulate Gemini returning an array of objects instead of an object map
    mock_response.text = '[{"merchant": "TEST_ARRAY_ITEM", "category": "Shopping: Shopping", "categorization_explanation": "Array format", "flag": "", "suggested_filter": "No", "filter_reason": ""}]'
    mock_client.models.generate_content.return_value = mock_response

    mock_genai = MagicMock()
    mock_genai.Client.return_value = mock_client
    monkeypatch.setattr('src.etl.genai', mock_genai)

    cache_path = os.path.join(reference_dir, 'merchant_cache.json')
    if os.path.exists(cache_path):
        os.remove(cache_path)

    result = call_gemini_categorization(['TEST_ARRAY_ITEM'], reference_dir)
    assert 'TEST_ARRAY_ITEM' in result
    assert result['TEST_ARRAY_ITEM']['category'] == 'Shopping: Shopping'


def test_normalize_merchant_name_patterns():
    from src.etl import normalize_merchant_name

    assert normalize_merchant_name("ONLINE BILL PAYMENT 123 (EXECUTED AT 2026-07-23)") == "ONLINE BILL PAYMENT"
    assert normalize_merchant_name("eBay O*20-14037-34102") == "EBAY"
    assert normalize_merchant_name("Amazon.Ca*X13Yo4Do3") == "AMAZON.CA"
    assert normalize_merchant_name("DOLLARAMA # 739") == "DOLLARAMA"
    assert normalize_merchant_name("SHOPPERS DRUG MART #14") == "SHOPPERS DRUG MART"
    assert normalize_merchant_name("MCDONALD'S #23192 Q04") == "MCDONALD'S"
    assert normalize_merchant_name("PETRO-CANADA 04866") == "PETRO-CANADA"
    assert normalize_merchant_name("MCDONALDS 23192") == "MCDONALDS"
    assert normalize_merchant_name("COSTCO WHOLESALE W1128") == "COSTCO WHOLESALE"
    assert normalize_merchant_name("TARGET T-2258") == "TARGET"


def test_validate_pipeline_allowed_categories(mock_data_dir):
    from src.etl import load_allowed_categories

    allowed = load_allowed_categories(mock_data_dir['reference_dir'])
    assert "Food & Dining: Groceries" in allowed

    raw_df = pl.DataFrame({
        "Date": ["2023-01-01", "2023-01-02"],
        "Transaction Details": ["Merchant A", "Merchant B"],
        "Amount": [-10.0, -20.0],
        "Account": ["acc1", "acc2"]
    }).with_columns(pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d"))

    final_df_invalid = pl.DataFrame({
        "Date": ["2023-01-01", "2023-01-02"],
        "Transaction Details": ["Merchant A", "Merchant B"],
        "Amount": [10.0, 20.0],
        "Account": ["acc1", "acc2"],
        "Category": ["Food & Dining: Groceries", "Utilities: Internet"]
    })

    is_valid, messages = validate_pipeline(raw_df, raw_df, final_df_invalid, allowed_categories=allowed)
    assert is_valid is False
    assert any("invalid categories" in msg and "Utilities: Internet" in msg for msg in messages)

    final_df_valid = final_df_invalid.with_columns(
        pl.when(pl.col("Category") == "Utilities: Internet")
        .then(pl.lit("UNCATEGORIZED"))
        .otherwise(pl.col("Category"))
        .alias("Category")
    )
    is_valid_ok, _ = validate_pipeline(raw_df, raw_df, final_df_valid, allowed_categories=allowed)
    assert is_valid_ok is True


def test_process_bank_data_warns_on_unrecognized_csv(tmp_path, caplog):
    import logging
    unknown_csv = tmp_path / "mystery_bank_statement.csv"
    unknown_csv.write_text("Date,Description,Amount\n2026-01-01,Test,10.00\n")

    with caplog.at_level(logging.WARNING):
        df = process_bank_data(str(tmp_path))

    assert len(df) == 0
    assert any("Unrecognized CSV file" in rec.message and "mystery_bank_statement.csv" in rec.message for rec in caplog.records)


def test_bank_parsers_filter_pending_and_declined(tmp_path):
    from src.etl import RogersParser, WSActivitiesParser, WSCreditParser

    rogers_file = tmp_path / "rogers_transactions_status.csv"
    rogers_file.write_text(
        "Date,Activity Status,Merchant Name,Amount\n"
        "2026-08-01,APPROVED,GOOD STORE,25.00\n"
        "2026-08-02,PENDING,PENDING STORE,30.00\n"
        "2026-08-03,DECLINED,DECLINED STORE,40.00\n"
    )
    rogers_df = RogersParser().parse(str(rogers_file))
    assert len(rogers_df) == 1
    assert rogers_df["Transaction Details"][0] == "GOOD STORE"

    ws_act_file = tmp_path / "chequing-activities-status.csv"
    ws_act_file.write_text(
        "transaction_date,transaction_time,account_number,account_type,transaction_type,transaction_sub_type,status,payee,payee_email,amount,currency,notes\n"
        "2026-08-01,00:00:00,44916765,Chequing,Withdrawal,Aft,Completed,HYDRO,,-50.00,CAD,\n"
        "2026-08-02,00:00:00,44916765,Chequing,Withdrawal,Aft,Pending,PENDING BILL,,-60.00,CAD,\n"
        "2026-08-03,00:00:00,44916765,Chequing,Withdrawal,Aft,Cancelled,CANCELLED BILL,,-70.00,CAD,\n"
    )
    ws_act_df = WSActivitiesParser().parse(str(ws_act_file))
    assert len(ws_act_df) == 1
    assert ws_act_df["Transaction Details"][0] == "HYDRO"

    ws_cc_file = tmp_path / "credit-card-activities-status.csv"
    ws_cc_file.write_text(
        "transaction_date,transaction_type,status,merchant,amount,currency,notes,category\n"
        "2026-08-01,Purchase,Completed,COFFEE,-5.00,CAD,,Dining\n"
        "2026-08-02,Purchase,Pending,PENDING COFFEE,-5.00,CAD,,Dining\n"
        "2026-08-03,Purchase,Declined,DECLINED COFFEE,-5.00,CAD,,Dining\n"
    )
    ws_cc_df = WSCreditParser().parse(str(ws_cc_file))
    assert len(ws_cc_df) == 1
    assert ws_cc_df["Transaction Details"][0] == "COFFEE"


def test_run_preflight_checks(mock_data_dir):
    import logging
    from src.main import run_preflight_checks

    raw_df = process_bank_data(mock_data_dir['raw_dir'])
    logger = logging.getLogger("test_preflight")
    max_reg_date = run_preflight_checks(
        mock_data_dir['raw_dir'],
        mock_data_dir['reference_dir'],
        raw_df,
        logger
    )
    assert max_reg_date == "2024-01-03"





