mod allocation;
use allocation::{allocation, Decision};

fn main() {
    use Decision::*;
    for score in [0.0, 0.449, 0.45, 0.499, 0.50, 0.599, 0.60, 0.749, 0.75, 1.0] {
        for cap in [0.0, 0.2, 0.75, 1.0, 1.75, 2.0, 5.0, 100.0] {
            for critical in [false, true] {
                match allocation(score, cap, critical) {
                    Invalid => println!("INVALID 0"),
                    Block => println!("BLOCK 0"),
                    Speculate(cap) => println!("SPECULATE {cap}"),
                    Allow(cap) => println!("ALLOW {cap}"),
                }
            }
        }
    }
}
