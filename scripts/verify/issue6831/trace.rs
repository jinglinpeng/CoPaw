// Ephemeral CI-only ffmpeg launcher. Trace actual media decoding and forward all IO unchanged.
use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::{exit, Command};

fn main() {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.iter().any(|arg| arg == "-i") {
        let trace = PathBuf::from(env::var_os("WHISPER_PROBE").unwrap());
        fs::write(trace.join("selected.txt"), env::current_exe().unwrap().to_str().unwrap()).unwrap();
        fs::write(trace.join("search.txt"), env::var("PATH").unwrap()).unwrap();
    }
    let status = Command::new(env!("REAL_FFMPEG")).args(args).status().unwrap();
    exit(status.code().unwrap_or(1));
}
