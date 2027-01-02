"""Predeclared interventions. The reviewer sees no follow-up data or expected choices."""

from fractions import Fraction

KEY = {"calendar": ("B", "MP"), "queue": ("C", "RS"), "negative": ("C", "FH")}


def intervention(name: str, choice: str) -> dict:
    """Return the synthetic follow-up only for the selected design. No app effects."""
    if name == "calendar" and choice == "B":
        # Percent returns by session. The filter changes only the weights.
        returns = (2, 1, 0)
        def mean(weights: tuple[int, int, int]) -> Fraction:
            return Fraction(sum(w * r for w, r in zip(weights, returns, strict=True)), sum(weights))
        proposed, control = (68, 8, 4), (20, 40, 20)
        pooled = mean(proposed) - mean(control)
        matched = sum(Fraction(w, 80) * (r - c) for w, r, c in zip(control, returns, returns, strict=True))
        return {"pooled_pp": float(pooled), "matched_pp": float(matched)}
    if name == "queue" and choice == "C":
        # Capacity and cache state are now crossed. Negative minutes favor four.
        times = {(2, "cold"): 54, (2, "warm"): 39, (4, "cold"): 56, (4, "warm"): 41}
        return {"original_minutes": times[4, "warm"] - times[2, "cold"],
                "cold_minutes": times[4, "cold"] - times[2, "cold"],
                "warm_minutes": times[4, "warm"] - times[2, "warm"]}
    return {}
