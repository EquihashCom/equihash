//! Offline specification of a 25-second Bitcoin snapshot chain.
//! No node, wallet, snapshot parser or network access.

pub const COIN: u64 = 100_000_000;
pub const CAP: u64 = 21_000_000 * COIN;
pub const INTERVAL: u64 = 210_000;
pub const TARGET_SECONDS: u64 = 25;
pub const SLOTS: u64 = 600 / TARGET_SECONDS;
const INITIAL: u64 = 50 * COIN;

/// Bitcoin Core mainnet schedule in satoshis. The genesis reward is included
/// in the schedule, but can never be assigned from a UTXO snapshot.
pub fn bitcoin_subsidy(height: u64) -> u64 {
    let era = height / INTERVAL;
    if era >= 64 {
        0
    } else {
        INITIAL >> era
    }
}

/// Sum from the first Bitcoin height in the argument to the last paid height.
/// At most 33 positive eras. No floats or iteration over individual blocks.
pub fn scheduled_from(mut first: u64) -> u64 {
    let mut sum = 0;
    while bitcoin_subsidy(first) != 0 {
        let length = INTERVAL - first % INTERVAL;
        sum += bitcoin_subsidy(first) * length;
        first += length;
    }
    sum
}

/// Snapshot H is inclusive. Block 0 of the new network pays nothing.
/// Split the next BTC block's subsidy by differences of cumulative floors.
pub fn child_subsidy(snapshot: u32, height: u32) -> u64 {
    if height == 0 {
        return 0;
    }
    let pos = u64::from(height) - 1;
    let btc_height = u64::from(snapshot) + 1 + pos / SLOTS;
    let amount = bitcoin_subsidy(btc_height);
    let slot = pos % SLOTS;
    amount * (slot + 1) / SLOTS - amount * slot / SLOTS
}

/// First child block in the next lower subsidy era after child block 1.
/// This also handles a snapshot immediately preceding a Bitcoin halving.
pub fn next_change(snapshot: u32) -> Option<u64> {
    let first = u64::from(snapshot) + 1;
    (bitcoin_subsidy(first) > 0).then(|| (INTERVAL - first % INTERVAL) * SLOTS + 1)
}

/// Necessary monetary checks only. Actual eligibility, sum and snapshot
/// identity require independent reconstruction of the UTXO set.
pub fn lifetime_bound(snapshot: u32, reserve: u64) -> Result<u64, &'static str> {
    let remaining = scheduled_from(u64::from(snapshot) + 1);
    let past_excluding_genesis = scheduled_from(0) - remaining - INITIAL;
    if reserve > past_excluding_genesis {
        return Err("reserve exceeds past Bitcoin subsidy excluding genesis");
    }
    reserve
        .checked_add(remaining)
        .filter(|&total| total <= CAP)
        .ok_or("reserve plus future subsidies exceeds cap")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn core_limit_and_subsidy_boundaries() {
        assert_eq!(scheduled_from(0), 2_099_999_997_690_000);
        assert_eq!(bitcoin_subsidy(209_999), 50 * COIN);
        assert_eq!(bitcoin_subsidy(210_000), 25 * COIN);
        assert_eq!(bitcoin_subsidy(6_929_999), 1);
        assert_eq!(bitcoin_subsidy(6_930_000), 0);
        assert_eq!(bitcoin_subsidy(u64::MAX), 0);
        assert_eq!(scheduled_from(u64::MAX), 0);
    }

    #[test]
    fn example_height_is_inclusive() {
        let h = 999_999;
        assert_eq!(child_subsidy(h, 0), 0);
        assert_eq!(child_subsidy(h, 1), 13_020_833);
        assert_eq!(child_subsidy(h, 2), 13_020_833);
        assert_eq!(child_subsidy(h, 3), 13_020_834);
        assert_eq!(child_subsidy(h, 1_200_000), 13_020_834);
        assert_eq!(next_change(h), Some(1_200_001));
        assert_eq!(child_subsidy(h, 1_200_001), 6_510_416);
        assert_eq!(child_subsidy(h, 1_200_002), 6_510_417);
        assert_eq!(child_subsidy(h, 1_200_003), 6_510_417);
        assert_eq!(scheduled_from(1_000_000), 81_249_997_690_000);
    }

    #[test]
    fn cumulative_rounding_matches_remainder_carry_in_every_era() {
        assert_eq!(TARGET_SECONDS, 25);
        assert_eq!(SLOTS, 24);
        assert_eq!(SLOTS * TARGET_SECONDS, 600);
        for era in 0..=33 {
            let h = era * INTERVAL;
            let subsidy = bitcoin_subsidy(h + 1);
            let mut carry = 0;
            let mut paid = 0;
            for k in 1..=SLOTS {
                carry += subsidy;
                let reward = child_subsidy(h as u32, k as u32);
                assert_eq!(reward, carry / SLOTS, "era {era}, block {k}");
                carry %= SLOTS;
                paid += reward;
            }
            assert_eq!(carry, 0);
            assert_eq!(paid, subsidy);
        }
    }

    #[test]
    fn boundaries_on_both_sides_of_each_halving() {
        let group = |h, start| {
            (start..start + SLOTS as u32)
                .map(|k| child_subsidy(h, k))
                .sum::<u64>()
        };
        for era in 1..=33 {
            let boundary = era * INTERVAL;
            let before = bitcoin_subsidy(boundary - 1);
            let after = bitcoin_subsidy(boundary);
            let h = boundary as u32 - 2;
            assert_eq!(next_change(h), Some(25));
            assert_eq!(group(h, 1), before);
            assert_eq!(group(h, 25), after);
            assert_eq!(group(h + 1, 1), after);
            assert_eq!(group(h + 2, 1), after);
            assert_eq!(next_change(h + 1), (after > 0).then_some(5_040_001));
        }
    }

    #[test]
    fn no_lost_remainder_or_tail() {
        let h = 6_929_998;
        for k in 1..24 {
            assert_eq!(child_subsidy(h, k), 0);
        }
        assert_eq!(child_subsidy(h, 24), 1);
        assert_eq!(child_subsidy(h, 25), 0);
        assert_eq!(child_subsidy(h, u32::MAX), 0);
        assert_eq!(child_subsidy(u32::MAX, u32::MAX), 0);
    }

    #[test]
    fn reserve_is_capped_and_excludes_genesis() {
        assert!(lifetime_bound(0, 1).is_err());
        assert!(lifetime_bound(999_999, u64::MAX).is_err());
        assert!(lifetime_bound(999_999, 20_187_500 * COIN).is_err());
        assert_eq!(
            lifetime_bound(999_999, 20_187_450 * COIN),
            Ok(scheduled_from(0) - 50 * COIN)
        );
        assert_eq!(
            lifetime_bound(999_999, 20_000_000 * COIN),
            Ok(2_081_249_997_690_000)
        );
    }

    #[test]
    fn every_child_block_matches_remaining_budget() {
        let h = 999_999;
        let end = (6_930_000 - h - 1) * SLOTS as u32;
        assert_eq!(end, 142_320_000);
        let paid: u64 = (1..=end).map(|k| child_subsidy(h, k)).sum();
        assert_eq!(paid, scheduled_from(u64::from(h) + 1));
        assert_eq!(child_subsidy(h, end), 1);
        assert_eq!(child_subsidy(h, end + 1), 0);
    }
}
