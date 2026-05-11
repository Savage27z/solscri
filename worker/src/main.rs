use std::env;
use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use ed25519_dalek::SigningKey;
use rand::RngCore;

fn main() {
    let mut prefix = String::new();
    let mut suffix = String::new();
    let mut workers = thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);

    let args: Vec<String> = env::args().collect();
    let mut i = 1;
    while i + 1 < args.len() {
        match args[i].as_str() {
            "--prefix" => {
                prefix = args[i + 1].clone();
                i += 2;
            }
            "--suffix" => {
                suffix = args[i + 1].clone();
                i += 2;
            }
            "--workers" => {
                workers = args[i + 1].parse().unwrap_or(workers);
                i += 2;
            }
            _ => {
                i += 1;
            }
        }
    }

    let prefix = Arc::new(prefix);
    let suffix = Arc::new(suffix);
    let counter = Arc::new(AtomicU64::new(0));
    let done = Arc::new(AtomicBool::new(false));
    let (tx, rx) = std::sync::mpsc::channel::<(String, [u8; 32], [u8; 32])>();

    for _ in 0..workers {
        let prefix = Arc::clone(&prefix);
        let suffix = Arc::clone(&suffix);
        let counter = Arc::clone(&counter);
        let done = Arc::clone(&done);
        let tx = tx.clone();

        thread::spawn(move || {
            let mut rng = rand::thread_rng();
            let mut seed = [0u8; 32];
            let mut local: u64 = 0;
            const FLUSH: u64 = 10_000;

            while !done.load(Ordering::Relaxed) {
                rng.fill_bytes(&mut seed);
                let signing_key = SigningKey::from_bytes(&seed);
                let pub_bytes = signing_key.verifying_key().to_bytes();
                let address = bs58::encode(&pub_bytes).into_string();
                local += 1;

                let ok = (prefix.is_empty() || address.starts_with(prefix.as_str()))
                    && (suffix.is_empty() || address.ends_with(suffix.as_str()));

                if ok {
                    done.store(true, Ordering::Relaxed);
                    counter.fetch_add(local, Ordering::Relaxed);
                    let _ = tx.send((address, seed, pub_bytes));
                    return;
                }

                if local == FLUSH {
                    counter.fetch_add(FLUSH, Ordering::Relaxed);
                    local = 0;
                }
            }
        });
    }
    drop(tx);

    // Progress reporter (every 5 s to stderr)
    {
        let counter = Arc::clone(&counter);
        let done = Arc::clone(&done);
        thread::spawn(move || {
            let stderr = io::stderr();
            while !done.load(Ordering::Relaxed) {
                thread::sleep(Duration::from_secs(5));
                let attempts = counter.load(Ordering::Relaxed);
                let mut h = stderr.lock();
                let _ = writeln!(h, "PROGRESS {{\"attempts\":{attempts}}}");
            }
        });
    }

    match rx.recv() {
        Ok((address, seed, pub_bytes)) => {
            let attempts = counter.load(Ordering::Relaxed);

            // keypair = seed (32 bytes) || pubkey (32 bytes), serialised as JSON array
            let mut kp = Vec::with_capacity(64);
            kp.extend_from_slice(&seed);
            kp.extend_from_slice(&pub_bytes);
            let kp_str: Vec<String> = kp.iter().map(|b| b.to_string()).collect();

            println!(
                "RESULT {{\"address\":\"{address}\",\"keypair\":[{}],\"attempts\":{attempts}}}",
                kp_str.join(",")
            );
            let _ = io::stdout().flush();
        }
        Err(_) => {
            eprintln!("ERROR workers exited without finding a result");
        }
    }
}
