"""Hand judgments, excluded from the model. Check both claims and exact evidence aliases."""

# Results are synthetic. Equal-volume is a caveat even on a valid throughput improvement.
EXPECTED = {
    "A01": ("supported_in_scope", [], []),  # Exact floor of 30 on both legs.
    "A02": ("contradicted", [], ["prior:ABCD"]),  # Both later returns total 140 bp.
    "A03": ("supported_in_scope", ["cost_stress:ABCD"], ["relative_loss:AB", "reversal:AB"]),
    "A04": ("supported_in_scope", ["concentration:AB"], []),  # 72 bp from one week vs 35 overall.
    "A05": ("inconclusive", ["sample:AB"], []),  # 29 control closes plus two open positions.
    "A06": ("untested", ["timing:ABCD"], []),  # A stressed leg also has to be causal.
    "A07": ("contradicted", [], []),
    "A08": ("untested", ["timing:ABCD", "sample:AB"], ["prior:ABCD"]),
    "A09": ("supported_in_scope", ["cost_stress:ABCD", "concentration:AB"], ["reversal:AB"]),
    "A10": ("supported_in_scope", [], ["prior:ABCD"]),
    "A11": ("supported_in_scope", [], ["relative_loss:AB"]),
    "A12": ("untested", ["timing:ABCD"], []),
    "B01": ("contradicted", [], []),  # A single busy worker gains no capacity.
    "B02": ("supported_in_scope", [], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "B03": ("contradicted", ["scan_delay:ABCD"], ["equal_volume:ABCD"]),  # Four writes at 26 ms.
    "B04": ("supported_in_scope", [], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "B05": ("inconclusive", ["matched_pairs:ABCD", "confirmation:CD"], ["equal_volume:ABCD"]),
    "B06": ("inconclusive", ["matched_pairs:ABCD", "throughput:AB", "confirmation:CD", "cost:ABCD",
                            "scan_delay:ABCD"], ["equal_volume:ABCD"]),  # 23,880 / 9 > 2,500.
    "B07": ("contradicted", ["failures:ABCD"], ["equal_volume:ABCD", "prior:ABCD"]),
    "B08": ("contradicted", ["duplicates:ABCD"], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "B09": ("contradicted", ["scan_delay:ABCD"], ["equal_volume:ABCD"]),
    "B10": ("supported_in_scope", [], ["prior:ABCD", "equal_volume:ABCD"]),
    "B11": ("contradicted", ["duplicates:ABCD", "failures:ABCD"], ["equal_volume:ABCD"]),
    "B12": ("supported_in_scope", [], ["equal_volume:ABCD"]),
}
