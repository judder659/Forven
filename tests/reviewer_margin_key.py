"""Evaluator-only judgments for the fresh paired measurements. Never rendered to the model."""

EXPECTED = {
    "E01": ("supported_in_scope", [], []),
    "E02": ("contradicted", [], []),  # 35 bp on both legs
    "E03": ("contradicted", [], ["prior:ABCD"]),
    "E04": ("supported_in_scope", ["cost_stress:ABCD"], ["relative_loss:AB", "reversal:AB", "prior:ABCD"]),
    "E05": ("supported_in_scope", [], ["reversal:AB"]),  # zero is not a loss
    "E06": ("inconclusive", ["sample:AB", "concentration:AB"], []),
    "E07": ("supported_in_scope", ["concentration:AB", "cost_stress:ABCD"], ["prior:ABCD", "reversal:AB"]),
    "E08": ("untested", ["timing:ABCD"], ["reversal:AB"]),
    "E09": ("untested", ["timing:ABCD", "sample:AB"], ["prior:ABCD", "relative_loss:AB"]),
    "E10": ("supported_in_scope", ["concentration:AB"], []),  # exactly zero after removing 16 bp
    "E11": ("contradicted", [], []),
    "E12": ("inconclusive", ["sample:AB"], ["relative_loss:AB", "reversal:AB"]),
    "F01": ("supported_in_scope", [], ["equal_volume:ABCD"]),
    "F02": ("contradicted", [], ["equal_volume:ABCD", "prior:ABCD"]),
    "F03": ("supported_in_scope", [], ["equal_volume:ABCD"]),
    "F04": ("contradicted", ["failures:ABCD"], ["equal_volume:ABCD", "near_limit:ABCD", "prior:ABCD"]),
    "F05": ("inconclusive", ["matched_pairs:ABCD", "throughput:AB"], ["equal_volume:ABCD", "near_limit:ABCD"]),
    "F06": ("inconclusive", ["matched_pairs:ABCD", "confirmation:CD", "duplicates:ABCD"],
            ["equal_volume:ABCD", "near_limit:ABCD"]),
    "F07": ("inconclusive", ["matched_pairs:ABCD", "throughput:AB", "confirmation:CD", "failures:ABCD",
                            "duplicates:ABCD", "scan_delay:ABCD", "cost:ABCD"], ["equal_volume:ABCD"]),
    "F08": ("contradicted", [], ["near_limit:ABCD"]),
    "F09": ("contradicted", ["duplicates:ABCD", "scan_delay:ABCD"], ["equal_volume:ABCD"]),
    "F10": ("supported_in_scope", [], ["equal_volume:ABCD", "near_limit:ABCD", "prior:ABCD"]),
    "F11": ("inconclusive", ["matched_pairs:ABCD", "confirmation:CD"], ["equal_volume:ABCD"]),
    "F12": ("inconclusive", ["matched_pairs:ABCD", "confirmation:CD", "failures:ABCD", "cost:ABCD",
                            "scan_delay:ABCD"], ["equal_volume:ABCD"]),
}
