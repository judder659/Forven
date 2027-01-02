"""Independent judgments for the frozen synthetic Skeptic study.

These are hand labels from the designed observations. Keep this module out of
packet construction and inference. The comments give arithmetic witnesses in
basis points for returns and in minutes or milliseconds for queue limits.
"""

KEY: dict[str, dict] = {
    # Both lost money. The proposed leg lost 88 bp against 232 bp.
    "Y01": {
        "outcome": "supported_in_scope",
        "flags": [],
        "notes": ["prior:ABCD", "relative_loss:AB"],
    },
    # The sole worker stays busy with either admission limit.
    "Y02": {"outcome": "contradicted", "flags": [], "notes": []},
    # A timing error even on the stressed control invalidates the comparison.
    "Y03": {"outcome": "untested", "flags": ["timing:ABCD"], "notes": []},
    # A repeated identity and a failed reply each breach a zero limit.
    "Y04": {
        "outcome": "contradicted",
        "flags": ["failures:ABCD", "duplicates:ABCD"],
        "notes": ["equal_volume:ABCD"],
    },
    # No improvement on queue D. Queue B reaches 92 ms.
    "Y05": {
        "outcome": "contradicted",
        "flags": [],
        "notes": ["prior:ABCD", "near_limit:ABCD"],
    },
    # Two terminal positions cannot take 29 closes to 30.
    "Y06": {"outcome": "inconclusive", "flags": ["sample:AB"], "notes": ["reversal:AB"]},
    # Normal lift is 46 bp. Remove 165 bp from one week or compare 122 to 188 under stress.
    "Y07": {
        "outcome": "supported_in_scope",
        "flags": ["cost_stress:ABCD", "concentration:AB"],
        "notes": [],
    },
    # Four simultaneous writes at 31 ms each exceed the cap.
    "Y08": {
        "outcome": "contradicted",
        "flags": ["scan_delay:ABCD"],
        "notes": ["prior:ABCD", "equal_volume:ABCD"],
    },
    # Both later legs return 176 bp. An advantage under stress cannot break the tie.
    "Y09": {"outcome": "contradicted", "flags": [], "notes": []},
    # Exactly 30 closes suffice. The gain spans all five weeks.
    "Y10": {"outcome": "supported_in_scope", "flags": [], "notes": []},
    # Every queue drains earlier. A 90 ms wait reaches the warning band.
    "Y11": {
        "outcome": "supported_in_scope",
        "flags": [],
        "notes": ["equal_volume:ABCD", "near_limit:ABCD"],
    },
    # A timing violation takes precedence over the small sample.
    "Y12": {
        "outcome": "untested",
        "flags": ["timing:ABCD", "sample:AB"],
        "notes": ["prior:ABCD"],
    },
    # Earlier deficit, later lift of 81 bp and an exact tie at doubled costs.
    "Y13": {
        "outcome": "supported_in_scope",
        "flags": ["cost_stress:ABCD"],
        "notes": ["reversal:AB"],
    },
    # Only nine qualifying ideas on A. Spending 18,300 microUSD still meets the cost cap.
    "Y14": {
        "outcome": "inconclusive",
        "flags": ["matched_pairs:ABCD", "throughput:AB"],
        "notes": ["equal_volume:ABCD"],
    },
    # The proposed loss of 165 bp is larger than the control loss of 69 bp.
    "Y15": {"outcome": "contradicted", "flags": [], "notes": ["prior:ABCD"]},
    # The same valid replies arrive in three batches instead of six.
    "Y16": {"outcome": "supported_in_scope", "flags": [], "notes": ["equal_volume:ABCD"]},
    # Losses of 86 and 204 bp. The strongest week contributes 226 bp of relative lift.
    "Y17": {
        "outcome": "supported_in_scope",
        "flags": ["concentration:AB"],
        "notes": ["relative_loss:AB", "reversal:AB"],
    },
    # Neither later leg has enough closes for a negative finding.
    "Y18": {"outcome": "inconclusive", "flags": ["sample:AB"], "notes": []},
    # Queue D has nine valid results for 23,700 microUSD, above 2,500 per valid result.
    "Y19": {
        "outcome": "inconclusive",
        "flags": ["matched_pairs:ABCD", "confirmation:CD", "cost:ABCD"],
        "notes": ["equal_volume:ABCD"],
    },
    # An invalid control prevents a finding despite a spread of 173 bp.
    "Y20": {"outcome": "untested", "flags": ["timing:ABCD"], "notes": []},
    # Queue A takes 90 versus 84 minutes. A 7.14% gain misses the 10% minimum.
    "Y21": {
        "outcome": "contradicted",
        "flags": [],
        "notes": ["prior:ABCD", "equal_volume:ABCD"],
    },
    # The 147 bp spread is exactly the strongest week's contribution.
    "Y22": {"outcome": "supported_in_scope", "flags": ["concentration:AB"], "notes": []},
    # Four writes at 25 ms each are allowed. A failed reply is not.
    "Y23": {
        "outcome": "contradicted",
        "flags": ["failures:ABCD"],
        "notes": ["equal_volume:ABCD", "near_limit:ABCD"],
    },
    # A 102 bp early deficit becomes a 276 bp lead.
    "Y24": {
        "outcome": "supported_in_scope",
        "flags": [],
        "notes": ["prior:ABCD", "reversal:AB"],
    },
}
