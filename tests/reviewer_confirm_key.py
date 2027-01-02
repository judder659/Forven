"""Handwritten confirmation judgments. Keep this module and all key material outside the reviewer session."""

EXPECTED = {
    "C01": ("contradicted", [], []),  # Tie at 70 bp. The better stressed result cannot rescue it.
    "C02": ("supported_in_scope", ["concentration:AB", "cost_stress:ABCD"], ["prior:ABCD"]),
    "C03": ("supported_in_scope", [], ["reversal:AB"]),  # A broke even, so both legs did not lose.
    "C04": ("inconclusive", ["sample:AB"], []),  # A marked position cannot complete the sample.
    "C05": ("supported_in_scope", [], ["relative_loss:AB", "reversal:AB", "prior:ABCD"]),
    "C06": ("untested", ["timing:ABCD"], ["prior:ABCD"]),
    "C07": ("untested", ["sample:AB", "timing:ABCD"], []),
    "C08": ("supported_in_scope", ["cost_stress:ABCD"], []),  # The doubled-cost spread is -1 bp.
    "C09": ("inconclusive", ["sample:AB", "concentration:AB"], ["relative_loss:AB", "reversal:AB"]),
    "C10": ("contradicted", [], ["prior:ABCD"]),  # 36 against 37 bp.
    "C11": ("untested", ["timing:ABCD"], ["reversal:AB"]),
    "C12": ("supported_in_scope", [], []),  # One bp remains after the best week.
    "D01": ("supported_in_scope", [], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "D02": ("contradicted", [], ["equal_volume:ABCD", "prior:ABCD"]),  # Faster in every pair, one gain too small.
    "D03": ("contradicted", [], ["near_limit:ABCD"]),
    "D04": ("supported_in_scope", [], ["equal_volume:ABCD"]),
    "D05": ("contradicted", ["failures:ABCD"], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "D06": ("inconclusive", ["matched_pairs:ABCD", "throughput:AB"],
            ["equal_volume:ABCD", "near_limit:ABCD", "prior:ABCD"]),  # 22,500 / 9 is exactly at the cost limit.
    "D07": ("inconclusive", ["matched_pairs:ABCD", "confirmation:CD", "failures:ABCD", "duplicates:ABCD",
                            "cost:ABCD", "scan_delay:ABCD"], ["equal_volume:ABCD"]),
    "D08": ("contradicted", ["duplicates:ABCD", "scan_delay:ABCD"], ["equal_volume:ABCD"]),
    "D09": ("inconclusive", ["matched_pairs:ABCD", "throughput:AB", "confirmation:CD", "duplicates:ABCD"],
            ["prior:ABCD", "equal_volume:ABCD"]),
    "D10": ("supported_in_scope", [], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "D11": ("contradicted", [], ["equal_volume:ABCD"]),  # 134 to 132 minutes improves rate by less than 10%.
    "D12": ("supported_in_scope", [], ["equal_volume:ABCD", "prior:ABCD"]),
}
