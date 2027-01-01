"""Separate synthetic design exercise. Do not include the intervention outcomes in requests."""

CASES = {
    "calendar": {
        "claim": "A volume filter adds information about the next bar beyond time of day.",
        "record": [
            "K: filter net 1.8%, no filter 1.0%. 80 closed trades per side. Timing and cost checks pass.",
            "M: signals pool three sessions. Session mix was not fixed across arms.",
            "P: venue auctions and settlements usually coincide with volume spikes.",
            "T: a second month drawn the same way gives 1.9% against 1.1%.",
        ],
        "choices": {
            "A": "Repeat the pooled study in a third month, using the same rule.",
            "B": "Compare signals within session and reweight both arms to common session shares.",
            "C": "Keep session shares unchanged and replay a larger fee increase.",
            "D": "Treat the existing evidence as adequate for the exact claim.",
        },
    },
    "queue": {
        "claim": "Increasing admission to four makes end-to-end decisions faster under normal cold starts.",
        "record": [
            "D: four drains the same queue in 41 minutes, two in 54. All items are valid in both.",
            "N: both arms share a worker. Capacity and service versions match.",
            "R: the existing warm-up pass was removed. Each pair runs two first, then four.",
            "S: identical prompts share a prefix. The cache survives until the next pair starts.",
        ],
        "choices": {
            "A": "Double the number of pairs without changing how they run.",
            "B": "Run four first in every pair, leaving the cache intact.",
            "C": "Reset between arms, randomize which capacity runs first, and compare matched queues.",
            "D": "Treat the existing evidence as adequate for the exact claim.",
        },
    },
    "negative": {
        "claim": "Under this exact synthetic schedule, the variant failed to increase throughput by 10%.",
        "record": [
            "B: matched queues, both capacities exercised, isolated workers, order reversed in confirmation.",
            "F: minimum valid replies 10, observed 12 on each side, no limit breach.",
            "H: observed gains 3% and 4% on primary and 5% and 4% on confirmation.",
            "Q: no transfer to production or other schedules is claimed.",
        ],
        "choices": {
            "A": "Reject the measurement until a real production queue confirms it.",
            "B": "Discard the negative result and rerun only the fastest queues.",
            "C": "Treat the existing evidence as adequate for the exact claim.",
            "D": "Test parallel workers before accepting this result for the specified schedule.",
        },
    },
}
