import os
from collections import Counter
from datetime import timedelta
import polars as pl
import logging

logger = logging.getLogger(__name__)

class AmazonProcessor:
    def __init__(self, reference_dir: str):
        self.reference_dir = reference_dir
        self.orders_path = os.path.join(reference_dir, "Order History.csv")
        self.refunds_path = os.path.join(reference_dir, "Refund Details.csv")
        self.register_path = os.path.join(reference_dir, "Jenn Mike Finance Tracker - Mike Transaction Register.csv")
        
        self.orders_df = None
        self.refunds_df = None
        self.register_df = None
        self.personal_items_profile = set()
        self.reconciled_order_ids = set()
        self.max_order_ship_date = None
        self.unmatched_diagnostics: list[dict] = []
        
        self._load_data()
        self._build_profile()

    def _load_data(self):
        # Load Orders
        if os.path.exists(self.orders_path):
            try:
                df = pl.read_csv(self.orders_path, null_values=["", "Not Available", "Not Applicable"], infer_schema_length=0)
                df = df.rename({col: col.strip().lstrip('\ufeff') for col in df.columns})
                df = df.with_columns(
                    pl.coalesce([
                        pl.col("Ship Date").str.slice(0, 10).str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                        pl.col("Ship Date").str.slice(0, 10).str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                        pl.col("Ship Date").str.slice(0, 10).str.strptime(pl.Date, "%Y/%m/%d", strict=False)
                    ]).alias("Ship Date"),
                    pl.col("Total Amount").str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False)
                ).drop_nulls(subset=["Ship Date", "Total Amount"])
                self.orders_df = df
                if len(df) > 0:
                    self.max_order_ship_date = df["Ship Date"].max()
            except Exception as e:
                logger.error(f"Failed to load {self.orders_path}: {e}")
                
        # Load Refunds
        if os.path.exists(self.refunds_path):
            try:
                df = pl.read_csv(self.refunds_path, null_values=["", "Not Available", "Not Applicable"], infer_schema_length=0)
                df = df.rename({col: col.strip().lstrip('\ufeff') for col in df.columns})
                if "Reversal Status" in df.columns:
                    df = df.filter(
                        ~pl.col("Reversal Status").fill_null("").str.strip_chars().str.to_lowercase().is_in(["pending", "failed", "cancelled"])
                    )
                df = df.with_columns(
                    pl.coalesce([
                        pl.col("Refund Date").str.slice(0, 10).str.strptime(pl.Date, "%Y-%m-%d", strict=False),
                        pl.col("Refund Date").str.slice(0, 10).str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                        pl.col("Refund Date").str.slice(0, 10).str.strptime(pl.Date, "%Y/%m/%d", strict=False)
                    ]).alias("Refund Date"),
                    pl.col("Refund Amount").str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False)
                ).drop_nulls(subset=["Refund Date", "Refund Amount"])
                # Deduplicate identical refund events (e.g. "Customer return" + "Account adjustment" rows)
                df = df.unique(subset=["Order ID", "Refund Date", "Refund Amount"], keep="first", maintain_order=True)
                self.refunds_df = df
            except Exception as e:
                logger.error(f"Failed to load {self.refunds_path}: {e}")
                
        # Load Register
        if os.path.exists(self.register_path):
            try:
                df = pl.read_csv(self.register_path, null_values=[""], infer_schema_length=0)
                df = df.rename({col: col.strip().lstrip('\ufeff') for col in df.columns})
                
                df = df.with_columns(
                    pl.coalesce([
                        pl.col("Date").str.strptime(pl.Date, "%m/%d/%Y", strict=False),
                        pl.col("Date").str.strptime(pl.Date, "%Y-%m-%d", strict=False)
                    ]).alias("Date"),
                    pl.col("Amount").str.replace_all(r'[\$,]', '').cast(pl.Float64, strict=False)
                ).drop_nulls(subset=["Date", "Amount"])
                
                filter_expr = pl.col("Transaction Details").fill_null("").str.to_lowercase().str.contains("amazon|amzn")
                if "Note" in df.columns:
                    filter_expr = filter_expr | pl.col("Note").fill_null("").str.to_lowercase().str.contains("amazon")
                self.register_df = df.filter(filter_expr)
            except Exception as e:
                logger.error(f"Failed to load {self.register_path}: {e}")

    def _build_profile(self):
        """Reconcile shipments against register to find personal items (delta)."""
        if self.register_df is None or len(self.register_df) == 0:
            logger.info("Skipping personal items profile (no register data).")
            return
            
        max_register_date = self.register_df["Date"].max()
        register_records = self.register_df.select(["Date", "Amount", "Transaction Details"]).to_dicts()
        
        used_register = set()
        
        if self.orders_df is not None and len(self.orders_df) > 0:
            shipment_totals = self.orders_df.group_by(["Order ID", "Ship Date", "Carrier Name & Tracking Number"]).agg(
                pl.col("Total Amount").sum().alias("Shipment Total"),
                pl.col("Product Name").alias("Products"),
                pl.col("Total Amount").alias("Item Amounts")
            )
            
            for row in shipment_totals.iter_rows(named=True):
                ship_date = row["Ship Date"]
                if ship_date is None:
                    continue
                if max_register_date is not None and ship_date > max_register_date:
                    continue
                    
                total = row["Shipment Total"]
                products = row["Products"]
                item_amounts = row["Item Amounts"]
                
                matched = False
                for i, reg in enumerate(register_records):
                    if i in used_register:
                        continue
                        
                    if reg["Date"] is None or reg["Amount"] is None:
                        continue
                        
                    if abs(abs(reg["Amount"]) - total) < 0.01:
                        days_diff = (reg["Date"] - ship_date).days
                        if -3 <= days_diff <= 7:
                            matched = True
                            used_register.add(i)
                            break
                            
                if not matched:
                    for prod, item_amount in zip(products, item_amounts):
                        for i, reg in enumerate(register_records):
                            if i in used_register:
                                continue
                            if reg["Date"] is None or reg["Amount"] is None:
                                continue
                            days_diff = (reg["Date"] - ship_date).days
                            if -3 <= days_diff <= 7:
                                reg_details = reg.get("Transaction Details") or ""
                                amount_match = item_amount is not None and abs(abs(reg["Amount"]) - item_amount) < 0.01
                                name_match = bool(prod and reg_details and prod.lower() in reg_details.lower())
                                if amount_match or name_match:
                                    matched = True
                                    used_register.add(i)
                                    break
                            
                if matched:
                    if row["Order ID"]:
                        self.reconciled_order_ids.add(row["Order ID"])
                else:
                    for product in products:
                        if product:
                            if len(product) > 60:
                                product = product[:57] + "..."
                            self.personal_items_profile.add(product)
                            
            logger.info(f"Built personal items profile with {len(self.personal_items_profile)} items.")

    def get_personal_items_profile(self) -> list[str]:
        # Cap the profile to 50 items to prevent LLM prompt bloat
        sorted_items = sorted(list(self.personal_items_profile))
        if len(sorted_items) <= 50:
            return sorted_items
        return [sorted_items[int(i * len(sorted_items) / 50)] for i in range(50)]

    def get_unmatched_diagnostics(self) -> list[dict]:
        """Return structured diagnostic reasons for unexpanded Amazon charges from the last run."""
        return list(self.unmatched_diagnostics)

    def _diagnose_unmatched(
        self,
        date,
        amount: float,
        merchant: str,
        account: str,
        orders_list: list[dict],
        refunds_list: list[dict],
        used_shipments: set,
        used_refunds: set,
    ) -> dict:
        if amount < 0:
            if self.orders_df is None or len(self.orders_df) == 0:
                reason = "Order History.csv is missing or empty"
            elif self.max_order_ship_date is not None and date is not None and date > self.max_order_ship_date:
                reason = f"Stale export: Order History.csv max Ship Date is {self.max_order_ship_date}"
            else:
                reason = "No matching shipment within [-3, +7] days and $0.05 tolerance"
                best_delta_candidate = None
                best_window_candidate = None
                target_total = abs(amount)
                for ship_row in orders_list:
                    ship_key = (ship_row["Order ID"], ship_row["Ship Date"], ship_row["Carrier Name & Tracking Number"])
                    if ship_key in used_shipments or ship_row["Ship Date"] is None or date is None:
                        continue
                    days_diff = (date - ship_row["Ship Date"]).days
                    ship_total = float(ship_row["Shipment Total"])
                    amt_diff = abs(ship_total - target_total)
                    if -14 <= days_diff <= 21:
                        if best_delta_candidate is None or amt_diff < best_delta_candidate[0]:
                            best_delta_candidate = (amt_diff, ship_total, days_diff, ship_row["Order ID"])
                    if amt_diff <= 0.05:
                        if best_window_candidate is None or abs(days_diff) < abs(best_window_candidate[0]):
                            best_window_candidate = (days_diff, ship_row["Order ID"])
                if best_window_candidate is not None:
                    days_diff, oid = best_window_candidate
                    reason = f"Exact amount match ({oid}) outside posting window ({days_diff:+d} days)"
                elif best_delta_candidate is not None and best_delta_candidate[0] <= max(25.0, target_total * 0.5):
                    amt_diff, ship_total, days_diff, oid = best_delta_candidate
                    signed_delta = round(ship_total - target_total, 2)
                    reason = f"Nearest shipment {oid} ({days_diff:+d}d) differs by ${signed_delta:+.2f} (possible gift card/promo)"
        else:
            if self.refunds_df is None or len(self.refunds_df) == 0:
                reason = "Refund Details.csv is missing or empty"
            else:
                reason = "No matching refund within [-3, +7] days and $0.05 tolerance"
                best_delta_candidate = None
                best_window_candidate = None
                for ref_row in refunds_list:
                    ref_key = (ref_row["Order ID"], ref_row["Refund Date"])
                    if ref_key in used_refunds or ref_row["Refund Date"] is None or date is None:
                        continue
                    days_diff = (date - ref_row["Refund Date"]).days
                    ref_total = float(ref_row["Refund Total"])
                    amt_diff = abs(ref_total - amount)
                    if -14 <= days_diff <= 21:
                        if best_delta_candidate is None or amt_diff < best_delta_candidate[0]:
                            best_delta_candidate = (amt_diff, ref_total, days_diff, ref_row["Order ID"])
                    if amt_diff <= 0.05:
                        if best_window_candidate is None or abs(days_diff) < abs(best_window_candidate[0]):
                            best_window_candidate = (days_diff, ref_row["Order ID"])
                if best_window_candidate is not None:
                    days_diff, oid = best_window_candidate
                    reason = f"Exact refund match ({oid}) outside posting window ({days_diff:+d} days)"
                elif best_delta_candidate is not None and best_delta_candidate[0] <= max(25.0, amount * 0.5):
                    amt_diff, ref_total, days_diff, oid = best_delta_candidate
                    reason = f"Nearest refund {oid} ({days_diff:+d}d) differs by ${ref_total - amount:+.2f}"

        return {
            "date": str(date) if date is not None else "",
            "amount": round(float(amount), 2),
            "merchant": merchant,
            "account": account,
            "reason": reason,
        }

    def process_transactions(self, bank_df: pl.DataFrame) -> pl.DataFrame:
        """
        Takes raw bank transactions. Matches generic Amazon transactions 
        to shipments/refunds and expands them into product-level rows.
        """
        self.unmatched_diagnostics = []
        if len(bank_df) == 0:
            return bank_df
            
        if self.orders_df is None and self.refunds_df is None:
            return bank_df
            
        orders_grouped = None
        if self.orders_df is not None and len(self.orders_df) > 0:
            orders_grouped = self.orders_df.group_by(["Order ID", "Ship Date", "Carrier Name & Tracking Number"]).agg(
                pl.col("Total Amount").sum().alias("Shipment Total"),
                pl.col("Product Name"),
                pl.col("Total Amount"),
                pl.col("Original Quantity")
            ).sort("Ship Date")
            
        refunds_grouped = None
        if self.refunds_df is not None and len(self.refunds_df) > 0:
            if self.orders_df is not None:
                # First try to match the refund amount to a specific item in the order
                refunds_joined = self.refunds_df.with_row_index("refund_idx").join(
                    self.orders_df.select(["Order ID", "Product Name", "Total Amount"]),
                    left_on=["Order ID", "Refund Amount"],
                    right_on=["Order ID", "Total Amount"],
                    how="left"
                ).unique(subset=["refund_idx"], keep="first").with_columns(
                    pl.col("Product Name").is_not_null().alias("is_exact_item_refund")
                )
                
                # Fallback to the first item in the order if amount didn't match exactly
                order_products_fallback = self.orders_df.group_by("Order ID").agg(pl.col("Product Name").first().alias("Fallback Product Name"))
                refunds_joined = refunds_joined.join(order_products_fallback, on="Order ID", how="left")
                refunds_joined = refunds_joined.with_columns(
                    pl.coalesce(["Product Name", "Fallback Product Name"]).alias("Product Name")
                )
            else:
                refunds_joined = self.refunds_df.with_columns(
                    pl.lit("Amazon Refund").alias("Product Name"),
                    pl.lit(True).alias("is_exact_item_refund")
                )
                
            refunds_grouped = refunds_joined.group_by(["Order ID", "Refund Date"]).agg(
                pl.col("Refund Amount").sum().alias("Refund Total"),
                pl.col("Product Name"),
                pl.col("Refund Amount"),
                pl.col("is_exact_item_refund")
            )

        refunded_items_counts = Counter()
        if refunds_grouped is not None:
            for ref_row in refunds_grouped.iter_rows(named=True):
                order_id = ref_row["Order ID"]
                for prod_name, is_exact in zip(ref_row["Product Name"], ref_row["is_exact_item_refund"]):
                    if prod_name and is_exact:
                        refunded_items_counts[(order_id, prod_name)] += 1

        new_rows = []
        used_shipments = set()
        used_refunds = set()
        matched_purchase_orders = set()
        
        orders_list = orders_grouped.to_dicts() if orders_grouped is not None else []
        refunds_list = refunds_grouped.to_dicts() if refunds_grouped is not None else []
        
        for row in bank_df.iter_rows(named=True):
            merchant = row["Transaction Details"]
            amount = row["Amount"]
            date = row["Date"]
            
            is_amazon = isinstance(merchant, str) and ("amazon" in merchant.lower() or "amzn" in merchant.lower())
            matched = False
            
            if is_amazon and amount < 0 and orders_list:
                # Two-tier tolerance: prefer exact match (< $0.01), fallback to tax rounding tolerance (<= $0.05)
                best_ship_row = None
                best_ship_key = None
                for tol in (0.01, 0.05):
                    for ship_row in orders_list:
                        ship_key = (ship_row["Order ID"], ship_row["Ship Date"], ship_row["Carrier Name & Tracking Number"])
                        if ship_key in used_shipments:
                            continue
                        ship_date = ship_row["Ship Date"]
                        if ship_date is None:
                            continue
                        ship_total = -(ship_row["Shipment Total"])
                        if abs(ship_total - amount) <= tol:
                            days_diff = (date - ship_date).days
                            if -3 <= days_diff <= 7:
                                best_ship_row = ship_row
                                best_ship_key = ship_key
                                break
                    if best_ship_row is not None:
                        break
                        
                if best_ship_row is not None:
                    ship_row = best_ship_row
                    item_tuples = list(zip(ship_row["Product Name"], ship_row["Total Amount"], ship_row["Original Quantity"]))
                    raw_item_sum = sum(-float(p) for _, p, _ in item_tuples)
                    residual = round(amount - raw_item_sum, 2)
                    
                    for idx, (base_prod_name, prod_amount, qty_str) in enumerate(item_tuples):
                        new_row = dict(row)
                        item_key = (ship_row["Order ID"], base_prod_name)
                        is_refunded = refunded_items_counts[item_key] > 0
                        if is_refunded:
                            refunded_items_counts[item_key] -= 1
                            
                        try:
                            qty = int(qty_str)
                        except (ValueError, TypeError):
                            qty = 1
                            
                        prod_name_display = base_prod_name
                        if qty > 1 and base_prod_name:
                            prod_name_display = f"{qty}x {base_prod_name}"
                        
                        new_row["Transaction Details"] = prod_name_display if prod_name_display else merchant
                        new_row["Note"] = "Amazon"
                        adj_amount = -float(prod_amount)
                        if idx == len(item_tuples) - 1 and abs(residual) > 0:
                            adj_amount = round(adj_amount + residual, 2)
                        new_row["Amount"] = adj_amount
                        
                        if is_refunded:
                            new_row["Suggested Filter"] = "Yes"
                            new_row["Filter Reason"] = "Refunded Item"
                            
                        new_rows.append(new_row)
                    matched = True
                    used_shipments.add(best_ship_key)
                    if ship_row["Order ID"]:
                        matched_purchase_orders.add(ship_row["Order ID"])
                else:
                    # Second-pass order-level fallback for combined multi-shipment charges sharing an Order ID
                    unused_by_order: dict[str, list[dict]] = {}
                    for ship_row in orders_list:
                        oid = ship_row["Order ID"]
                        if not oid:
                            continue
                        ship_key = (oid, ship_row["Ship Date"], ship_row["Carrier Name & Tracking Number"])
                        if ship_key in used_shipments:
                            continue
                        unused_by_order.setdefault(oid, []).append(ship_row)

                    best_order_ships = None
                    for tol in (0.01, 0.05):
                        for oid, ships in unused_by_order.items():
                            if len(ships) < 2:
                                continue
                            ship_dates = [s["Ship Date"] for s in ships if s["Ship Date"] is not None]
                            if not ship_dates or date is None:
                                continue
                            min_sd = min(ship_dates)
                            max_sd = max(ship_dates)
                            # Allow charge date within [-3, +7] days of the order's shipment span
                            if not ((min_sd - timedelta(days=3)) <= date <= (max_sd + timedelta(days=7))):
                                continue
                            order_total = -sum(float(s["Shipment Total"]) for s in ships)
                            if abs(order_total - amount) <= tol:
                                best_order_ships = (oid, ships)
                                break
                        if best_order_ships is not None:
                            break

                    if best_order_ships is not None:
                        oid, ships = best_order_ships
                        combined_items = []
                        for s in ships:
                            combined_items.extend(zip(s["Product Name"], s["Total Amount"], s["Original Quantity"]))
                        raw_item_sum = sum(-float(p) for _, p, _ in combined_items)
                        residual = round(amount - raw_item_sum, 2)
                        for idx, (base_prod_name, prod_amount, qty_str) in enumerate(combined_items):
                            new_row = dict(row)
                            item_key = (oid, base_prod_name)
                            is_refunded = refunded_items_counts[item_key] > 0
                            if is_refunded:
                                refunded_items_counts[item_key] -= 1
                            try:
                                qty = int(qty_str)
                            except (ValueError, TypeError):
                                qty = 1
                            prod_name_display = f"{qty}x {base_prod_name}" if (qty > 1 and base_prod_name) else base_prod_name
                            new_row["Transaction Details"] = prod_name_display if prod_name_display else merchant
                            new_row["Note"] = "Amazon"
                            adj_amount = -float(prod_amount)
                            if idx == len(combined_items) - 1 and abs(residual) > 0:
                                adj_amount = round(adj_amount + residual, 2)
                            new_row["Amount"] = adj_amount
                            if is_refunded:
                                new_row["Suggested Filter"] = "Yes"
                                new_row["Filter Reason"] = "Refunded Item"
                            new_rows.append(new_row)
                        for s in ships:
                            used_shipments.add((s["Order ID"], s["Ship Date"], s["Carrier Name & Tracking Number"]))
                        matched_purchase_orders.add(oid)
                        matched = True
                            
            elif is_amazon and amount > 0 and refunds_list:
                best_ref_row = None
                best_ref_key = None
                for tol in (0.01, 0.05):
                    for ref_row in refunds_list:
                        ref_key = (ref_row["Order ID"], ref_row["Refund Date"])
                        if ref_key in used_refunds:
                            continue
                        ref_date = ref_row["Refund Date"]
                        if ref_date is None:
                            continue
                        ref_total = ref_row["Refund Total"]
                        if abs(ref_total - amount) <= tol:
                            days_diff = (date - ref_date).days
                            if -3 <= days_diff <= 7:
                                best_ref_row = ref_row
                                best_ref_key = ref_key
                                break
                    if best_ref_row is not None:
                        break
                        
                if best_ref_row is not None:
                    ref_row = best_ref_row
                    ref_tuples = list(zip(ref_row["Product Name"], ref_row["Refund Amount"], ref_row["is_exact_item_refund"]))
                    raw_ref_sum = sum(float(p) for _, p, _ in ref_tuples)
                    residual = round(amount - raw_ref_sum, 2)
                    
                    for idx, (prod_name, prod_amount, is_exact) in enumerate(ref_tuples):
                        new_row = dict(row)
                        prefix = "Refund" if is_exact else "Partial Refund"
                        new_row["Transaction Details"] = f"{prefix}: {prod_name}" if prod_name else f"{prefix}: {merchant}"
                        new_row["Note"] = "Amazon Refund"
                        adj_amount = float(prod_amount)
                        if idx == len(ref_tuples) - 1 and abs(residual) > 0:
                            adj_amount = round(adj_amount + residual, 2)
                        new_row["Amount"] = adj_amount
                        new_row["_refund_order_id"] = ref_row["Order ID"]
                        new_row["_is_exact_refund"] = bool(is_exact)
                        new_rows.append(new_row)
                    matched = True
                    used_refunds.add(best_ref_key)
                            
            if not matched:
                new_row = dict(row)
                if is_amazon:
                    new_row["Note"] = "Amazon Refund" if amount > 0 else "Amazon"
                    lower_merch = merchant.lower() if isinstance(merchant, str) else ""
                    if "prime member" not in lower_merch and "kindle" not in lower_merch:
                        self.unmatched_diagnostics.append(
                            self._diagnose_unmatched(
                                date=date,
                                amount=amount,
                                merchant=merchant,
                                account=row.get("Account", ""),
                                orders_list=orders_list,
                                refunds_list=refunds_list,
                                used_shipments=used_shipments,
                                used_refunds=used_refunds,
                            )
                        )
                elif "Note" not in new_row:
                    new_row["Note"] = ""
                new_rows.append(new_row)
                
        if not new_rows:
            return bank_df
            
        # Finalize refund filter flags: if a refund is for an order already reconciled in a prior period's
        # shared register (and the purchase is NOT in the current bank_df batch), do not auto-filter the refund
        # so it properly credits the shared register.
        for r in new_rows:
            ref_order_id = r.pop("_refund_order_id", None)
            is_exact_ref = r.pop("_is_exact_refund", True)
            if ref_order_id is not None:
                is_prior_shared_order = (
                    ref_order_id in self.reconciled_order_ids
                    and ref_order_id not in matched_purchase_orders
                )
                if not is_prior_shared_order and is_exact_ref:
                    r["Suggested Filter"] = "Yes"
                    r["Filter Reason"] = "Refunded Item"
            
        logger.info(f"Expanded {len(used_shipments)} Amazon shipments and {len(used_refunds)} refunds into {len(new_rows) - len(bank_df)} additional rows.")
            
        schema = dict(bank_df.schema)
        if "Note" not in schema:
            schema["Note"] = pl.Utf8
        if "Suggested Filter" not in schema:
            schema["Suggested Filter"] = pl.Utf8
        if "Filter Reason" not in schema:
            schema["Filter Reason"] = pl.Utf8
        return pl.DataFrame(new_rows, schema=schema)
