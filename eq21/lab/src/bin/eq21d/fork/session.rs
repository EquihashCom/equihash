//! Local coordinator protocol. A new process always verifies its own input
//! and replays the block files. Requests never supply trusted coin metadata.
use super::{check_block, ensure, load, read, work, Action, Ledger, Result, MAX_FRAME};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, Read, Write},
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "lowercase")]
enum Request {
    Status {},
    Trace {
        outpoint: String,
    },
    Work {
        job: PathBuf,
        action: Option<Box<Action>>,
    },
    Check {
        file: PathBuf,
    },
    Append {
        file: PathBuf,
    },
}

fn dispatch(dir: &Path, state: &mut Ledger, request: Request) -> Result<Value> {
    match request {
        Request::Status {} => state.summary(),
        Request::Trace { outpoint } => state.trace(outpoint.parse()?),
        Request::Work { job, action } => {
            work(state, &job, action.map_or(Action::Empty {}, |a| *a), false)
        }
        Request::Check { file } => {
            check_block(dir, state, &read(&file, MAX_FRAME)?, false)?.summary()
        }
        Request::Append { file } => {
            *state = check_block(dir, state, &read(&file, MAX_FRAME)?, true)?;
            state.summary()
        }
    }
}

fn run(dir: &Path, mut input: impl BufRead, mut output: impl Write) -> Result<()> {
    let mut state = load(dir)?;
    writeln!(output, "{}", state.summary()?)?;
    output.flush()?;
    let mut line = Vec::new();
    loop {
        line.clear();
        if input
            .by_ref()
            .take(u64::try_from(MAX_FRAME)? + 1)
            .read_until(b'\n', &mut line)?
            == 0
        {
            return Ok(());
        }
        ensure(
            line.len() <= MAX_FRAME && line.last() == Some(&b'\n'),
            "invalid session frame",
        )?;
        let request = serde_json::from_slice(&line)?;
        // A failed write might have installed the block before a later fsync
        // failed. Never continue on an uncertain append using a stale tip.
        let write = matches!(request, Request::Append { .. });
        let response = match dispatch(dir, &mut state, request) {
            Ok(value) => value,
            Err(error) if !write => json!({"error":error.to_string()}),
            Err(error) => return Err(error),
        };
        writeln!(output, "{response}")?;
        output.flush()?;
    }
}

pub(super) fn serve(dir: &Path) -> Result<()> {
    run(dir, io::stdin().lock(), io::stdout().lock())
}
