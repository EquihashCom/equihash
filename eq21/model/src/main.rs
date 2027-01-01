use snapshot_supply::{
    bitcoin_subsidy, child_subsidy, lifetime_bound, next_change, scheduled_from, COIN, SLOTS,
    TARGET_SECONDS,
};

fn coins(value: u64) -> String {
    format!("{}.{:08}", value / COIN, value % COIN)
}

fn run() -> Result<(), &'static str> {
    let mut args = std::env::args().skip(1);
    let h: u32 = args
        .next()
        .ok_or("missing height")?
        .parse()
        .map_err(|_| "invalid height")?;
    let total = args
        .next()
        .map(|s| {
            let reserve = s
                .parse()
                .map_err(|_| "reserve must be an integer in satoshis")?;
            lifetime_bound(h, reserve)
        })
        .transpose()?;
    if args.next().is_some() {
        return Err("unexpected argument");
    }
    println!("Hypothetical snapshot at Bitcoin height {h} inclusive");
    println!("Child block target       {TARGET_SECONDS} seconds");
    println!("First child subsidy      {}", coins(child_subsidy(h, 1)));
    println!(
        "First {SLOTS} blocks total    {}",
        coins(bitcoin_subsidy(u64::from(h) + 1))
    );
    if let Some(next) = next_change(h) {
        println!("Next era at child block  {next}");
        println!(
            "First subsidy that era   {}",
            coins(child_subsidy(h, next as u32))
        );
    }
    println!(
        "Future mining budget     {}",
        coins(scheduled_from(u64::from(h) + 1))
    );
    if let Some(bound) = total {
        println!(
            "Lifetime upper bound     {} (assumes the supplied reserve)",
            coins(bound)
        );
    } else {
        println!("Lifetime total unknown until the UTXO reserve is measured.");
    }
    Ok(())
}

fn main() {
    if let Err(reason) = run() {
        eprintln!("{reason}\nUsage: snapshot-supply HEIGHT [RESERVE_IN_SATOSHIS]");
        std::process::exit(2);
    }
}
