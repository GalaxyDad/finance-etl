import os
import polars as pl
from datetime import date
from src.amazon import AmazonProcessor

def test_amazon_processor(mock_data_dir):
    ref_dir = mock_data_dir['reference_dir']
    
    # Write some mock data for AmazonProcessor
    orders_data = """ASIN,Order ID,Ship Date,Total Amount,Product Name,Original Quantity,Carrier Name & Tracking Number
123,O-1,2023-10-01,10.00,Item A,1,TBA123
456,O-1,2023-10-01,15.50,Item B,3,TBA123
789,O-2,2023-10-15,50.00,Personal Item,1,TBA456
"""
    with open(os.path.join(ref_dir, "Order History.csv"), 'w') as f:
        f.write(orders_data)
        
    refunds_data = """Order ID,Refund Date,Refund Amount
O-1,2023-10-05,10.00
"""
    with open(os.path.join(ref_dir, "Refund Details.csv"), 'w') as f:
        f.write(refunds_data)
        
    register_data = """Date,Amount,Transaction Details,Category,Note
2023-10-02,-25.50,Amazon.ca,Shopping,
2023-10-25,-99.99,Amazon.ca,Shopping,
"""
    with open(os.path.join(ref_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv"), 'w') as f:
        f.write(register_data)

    processor = AmazonProcessor(ref_dir)
    
    # O-1 total is 25.50 on 2023-10-01. Register has 25.50 on 2023-10-02. Match = Shared.
    # O-2 total is 50.00 on 2023-10-15. Register doesn't have it. No match = Personal.
    
    profile = processor.get_personal_items_profile()
    assert "Personal Item" in profile
    assert "Item A" not in profile
    assert "Item B" not in profile
    
    # Test transaction expansion
    bank_df = pl.DataFrame({
        "Date": [date(2023, 9, 30), date(2023, 10, 16), date(2023, 10, 6), date(2023, 10, 20)],
        "Transaction Details": ["AMAZON.CA", "AMAZON", "AMZN REFUND", "OTHER"],
        "Amount": [-25.50, -50.00, 10.00, -100.00],
        "Account": ["Credit", "Credit", "Credit", "Debit"]
    })
    
    result = processor.process_transactions(bank_df)
    
    assert len(result) == 5 # O-1 expanded to 2 items, O-2 is 1 item, Refund is 1 item, OTHER is 1 item
    
    # Check O-1 expansion
    item_a = result.filter(pl.col("Transaction Details") == "Item A")
    assert item_a["Amount"][0] == -10.00
    assert item_a["Note"][0] == "Amazon"
    assert item_a["Suggested Filter"][0] == "Yes"
    assert item_a["Filter Reason"][0] == "Refunded Item"

    item_b = result.filter(pl.col("Transaction Details") == "3x Item B")
    assert item_b["Amount"][0] == -15.50
    assert item_b["Note"][0] == "Amazon"
    assert item_b["Suggested Filter"][0] is None
    
    # Check O-2 expansion
    pers_item = result.filter(pl.col("Transaction Details") == "Personal Item")
    assert pers_item["Amount"][0] == -50.00
    assert pers_item["Note"][0] == "Amazon"
    
    # Check Refund
    refund = result.filter(pl.col("Transaction Details").str.contains("Refund"))
    assert refund["Amount"][0] == 10.00
    assert refund["Note"][0] == "Amazon Refund"
    assert refund["Suggested Filter"][0] == "Yes"
    assert refund["Filter Reason"][0] == "Refunded Item"
    
    # Check unrelated item
    other = result.filter(pl.col("Transaction Details") == "OTHER")
    assert other["Amount"][0] == -100.00
    assert other["Note"][0] == ""


def test_amazon_processor_date_parsing_fallbacks(mock_data_dir):
    ref_dir = mock_data_dir['reference_dir']
    
    # Orders with MM/DD/YYYY and YYYY/MM/DD formats
    orders_data = """ASIN,Order ID,Ship Date,Total Amount,Product Name,Original Quantity,Carrier Name & Tracking Number
123,O-10,10/15/2023,29.99,Slash Item 1,1,TBA789
456,O-11,2023/10/20,49.99,Slash Item 2,1,TBA999
"""
    with open(os.path.join(ref_dir, "Order History.csv"), 'w') as f:
        f.write(orders_data)
        
    # Refunds with MM/DD/YYYY format
    refunds_data = """Order ID,Refund Date,Refund Amount
O-10,10/18/2023,29.99
"""
    with open(os.path.join(ref_dir, "Refund Details.csv"), 'w') as f:
        f.write(refunds_data)

    processor = AmazonProcessor(ref_dir)
    
    assert processor.orders_df is not None
    assert len(processor.orders_df) == 2
    assert processor.orders_df["Ship Date"][0] == date(2023, 10, 15)
    assert processor.orders_df["Ship Date"][1] == date(2023, 10, 20)
    
    assert processor.refunds_df is not None
    assert len(processor.refunds_df) == 1
    assert processor.refunds_df["Refund Date"][0] == date(2023, 10, 18)


def test_amazon_processor_deterministic_profile(mock_data_dir):
    ref_dir = mock_data_dir['reference_dir']
    processor = AmazonProcessor(ref_dir)
    
    # Add 60 unordered items to personal_items_profile
    items = [f"Item {i:02d}" for i in range(60, 0, -1)] # Reverse order
    processor.personal_items_profile = set(items)
    
    profile = processor.get_personal_items_profile()
    assert len(profile) == 50
    assert profile == sorted(profile)
    assert profile[0] == "Item 01"
    assert profile[49] == "Item 59"

    # Also verify <= 50 items returns all sorted items
    small_items = [f"Small {i:02d}" for i in range(10, 0, -1)]
    processor.personal_items_profile = set(small_items)
    small_profile = processor.get_personal_items_profile()
    assert len(small_profile) == 10
    assert small_profile == sorted(small_items)


def test_amazon_processor_profile_cutoff_and_note_matching(mock_data_dir):
    ref_dir = mock_data_dir['reference_dir']

    orders_data = """ASIN,Order ID,Ship Date,Total Amount,Product Name,Original Quantity,Carrier Name & Tracking Number
101,O-SHARED-EXP,2023-10-05,12.00,Shared Multi Item 1,1,TBA111
102,O-SHARED-EXP,2023-10-05,18.00,Shared Multi Item 2,1,TBA111
103,O-PERSONAL,2023-10-08,45.00,True Personal Gadget,1,TBA222
104,O-FUTURE,2023-11-15,30.00,Unreconciled Future Order,1,TBA333
"""
    with open(os.path.join(ref_dir, "Order History.csv"), 'w') as f:
        f.write(orders_data)

    # Register has expanded rows where Transaction Details is the item title and Note is "Amazon"
    # Max register date is 2023-10-10, so O-FUTURE (2023-11-15) is after max_register_date
    register_data = """Date,Amount,Transaction Details,Category,Note
2023-10-06,12.00,Shared Multi Item 1,Shopping,Amazon
2023-10-10,18.00,Shared Multi Item 2,Shopping,Amazon
"""
    with open(os.path.join(ref_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv"), 'w') as f:
        f.write(register_data)

    processor = AmazonProcessor(ref_dir)
    profile = processor.get_personal_items_profile()

    assert "True Personal Gadget" in profile
    assert "Shared Multi Item 1" not in profile
    assert "Shared Multi Item 2" not in profile
    assert "Unreconciled Future Order" not in profile


def test_amazon_refund_deduplication_and_partial_refund_handling(mock_data_dir):
    ref_dir = mock_data_dir['reference_dir']

    orders_data = """ASIN,Order ID,Ship Date,Total Amount,Product Name,Original Quantity,Carrier Name & Tracking Number
101,O-DUP-REF,2026-07-10,28.47,Sketchbook Pro,1,TBA901
102,O-PARTIAL,2026-07-12,26.12,40PCS Ghost Party Cups,1,TBA902
103,O-PARTIAL,2026-07-12,27.63,32PCS Ghost Plates,1,TBA902
"""
    with open(os.path.join(ref_dir, "Order History.csv"), 'w') as f:
        f.write(orders_data)

    # Duplicate refund rows ("Customer return" + "Account adjustment") for O-DUP-REF
    # Plus a partial export-fee concession ($6.19) for O-PARTIAL
    refunds_data = """Order ID,Refund Date,Refund Amount,Reversal Reason,Reversal Status
O-DUP-REF,2026-07-14,28.47,Customer return,Completed
O-DUP-REF,2026-07-14,28.47,Account adjustment,Completed
O-PARTIAL,2026-07-18,6.19,Export fee reduced,Completed
"""
    with open(os.path.join(ref_dir, "Refund Details.csv"), 'w') as f:
        f.write(refunds_data)

    processor = AmazonProcessor(ref_dir)

    bank_df = pl.DataFrame({
        "Date": [date(2026, 7, 11), date(2026, 7, 15), date(2026, 7, 13), date(2026, 7, 19)],
        "Transaction Details": ["AMZN Mktp CA", "AMZN Mktp CA", "AMZN Mktp CA", "AMZN Mktp CA"],
        "Amount": [-28.47, 28.47, -53.75, 6.19],
        "Account": ["rogers_cc", "rogers_cc", "rogers_cc", "rogers_cc"]
    })

    result = processor.process_transactions(bank_df)
    assert len(result) == 5

    # O-DUP-REF refund should match $28.47 (not doubled to $56.94) and flag both purchase & refund
    sketch_purchase = result.filter(pl.col("Transaction Details") == "Sketchbook Pro")
    assert sketch_purchase["Suggested Filter"][0] == "Yes"
    assert sketch_purchase["Filter Reason"][0] == "Refunded Item"

    sketch_refund = result.filter(pl.col("Transaction Details") == "Refund: Sketchbook Pro")
    assert len(sketch_refund) == 1
    assert sketch_refund["Amount"][0] == 28.47
    assert sketch_refund["Suggested Filter"][0] == "Yes"

    # O-PARTIAL ($6.19 export fee refund) must NOT flag the $26.12 Ghost Party Cups purchase as Refunded Item
    cups_purchase = result.filter(pl.col("Transaction Details") == "40PCS Ghost Party Cups")
    assert cups_purchase["Suggested Filter"][0] is None

    partial_ref = result.filter(pl.col("Transaction Details").str.starts_with("Partial Refund:"))
    assert len(partial_ref) == 1
    assert partial_ref["Amount"][0] == 6.19
    assert partial_ref["Suggested Filter"][0] is None


def test_amazon_cross_period_shared_refund_and_penny_rounding(mock_data_dir):
    ref_dir = mock_data_dir['reference_dir']

    orders_data = """ASIN,Order ID,Ship Date,Total Amount,Product Name,Original Quantity,Carrier Name & Tracking Number
201,O-PRIOR-SHARED,2026-06-15,85.00,Shared Kitchen Blender,1,TBA500
202,O-ROUNDING,2026-07-20,14.99,Item One,1,TBA501
203,O-ROUNDING,2026-07-20,14.98,Item Two,1,TBA501
"""
    with open(os.path.join(ref_dir, "Order History.csv"), 'w') as f:
        f.write(orders_data)

    refunds_data = """Order ID,Refund Date,Refund Amount,Reversal Status
O-PRIOR-SHARED,2026-07-05,85.00,Completed
"""
    with open(os.path.join(ref_dir, "Refund Details.csv"), 'w') as f:
        f.write(refunds_data)

    # O-PRIOR-SHARED was already recorded in the historical register in June
    register_data = """Date,Amount,Transaction Details,Category,Note
2026-06-16,85.00,Shared Kitchen Blender,Home: Kitchen,Amazon
"""
    with open(os.path.join(ref_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv"), 'w') as f:
        f.write(register_data)

    processor = AmazonProcessor(ref_dir)
    assert "O-PRIOR-SHARED" in processor.reconciled_order_ids

    # Current July batch only has the July refund (+85.00) and a shipment with $0.03 tax rounding ($29.97 vs -$30.00 bank charge)
    bank_df = pl.DataFrame({
        "Date": [date(2026, 7, 6), date(2026, 7, 21)],
        "Transaction Details": ["AMZN Mktp CA", "AMZN Mktp CA"],
        "Amount": [85.00, -30.00],
        "Account": ["rogers_cc", "rogers_cc"]
    })

    result = processor.process_transactions(bank_df)
    assert len(result) == 3

    # Cross-period shared refund must NOT be auto-filtered so it credits the shared register
    blender_ref = result.filter(pl.col("Transaction Details") == "Refund: Shared Kitchen Blender")
    assert len(blender_ref) == 1
    assert blender_ref["Suggested Filter"][0] is None

    # Tax rounding shipment ($14.99 + $14.98 = $29.97) matches -$30.00 and absorbs -$0.03 residual
    assert round(result["Amount"].sum(), 2) == round(bank_df["Amount"].sum(), 2)


def test_amazon_order_level_fallback_and_diagnostics(tmp_path):
    ref_dir = str(tmp_path)
    orders_data = """Order ID,Ship Date,Carrier Name & Tracking Number,Total Amount,Product Name,Original Quantity
O-SPLIT,2026-07-01,UPS-1,30.00,Split Item A,1
O-SPLIT,2026-07-02,UPS-2,20.00,Split Item B,1
O-GIFT,2026-07-10,UPS-3,60.00,Gift Card Item,1
O-LATE,2026-06-10,UPS-4,42.50,Late Posting Item,1
O-LATEST,2026-07-20,UPS-5,99.99,Latest Export Item,1
"""
    (tmp_path / "Order History.csv").write_text(orders_data, encoding="utf-8")

    processor = AmazonProcessor(ref_dir)
    bank_df = pl.DataFrame({
        "Date": [
            date(2026, 7, 3),   # Matches combined O-SPLIT ($30 + $20 = $50)
            date(2026, 7, 11),  # Gift card partial charge ($45 vs $60)
            date(2026, 6, 25),  # Exact match O-LATE ($42.50) outside posting window (+15d)
            date(2026, 8, 5),   # After max Ship Date (2026-07-10) -> stale export
        ],
        "Transaction Details": ["AMZN Mktp CA", "AMZN Mktp CA", "AMZN Mktp CA", "AMZN Mktp CA"],
        "Amount": [-50.00, -45.00, -42.50, -19.99],
        "Account": ["rogers_cc", "rogers_cc", "rogers_cc", "rogers_cc"],
    })

    result = processor.process_transactions(bank_df)
    assert "Split Item A" in result["Transaction Details"].to_list()
    assert "Split Item B" in result["Transaction Details"].to_list()
    assert round(result["Amount"].sum(), 2) == round(bank_df["Amount"].sum(), 2)

    diagnostics = processor.get_unmatched_diagnostics()
    assert len(diagnostics) == 3
    reasons = [d["reason"] for d in diagnostics]
    assert any("differs by $+15.00" in r for r in reasons)
    assert any("outside posting window (+15 days)" in r for r in reasons)
    assert any("Stale export" in r for r in reasons)




