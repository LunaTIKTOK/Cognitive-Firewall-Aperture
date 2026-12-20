//! Pure allocation recommendation. No policy authority, network or execution.

#[derive(Debug, PartialEq)]
pub enum Decision {
    Invalid,
    Block,
    Speculate(f64),
    Allow(f64),
}

pub fn allocation(confidence: f64, cap: f64, critical_ok: bool) -> Decision {
    use Decision::*;
    if !(0.0..=1.0).contains(&confidence) || !(0.0..=100.0).contains(&cap) {
        return Invalid;
    }
    if confidence < 0.45 {
        Block
    } else if confidence < 0.50 {
        Speculate(cap.min(0.5))
    } else if confidence < 0.60 {
        Speculate(cap.min(1.0))
    } else if confidence < 0.75 || !critical_ok {
        Speculate(cap.min(2.0))
    } else {
        Allow(cap)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normal_thresholds_are_inclusive_on_the_next_band() {
        assert_eq!(allocation(0.449, 5.0, true), Decision::Block);
        assert_eq!(allocation(0.45, 5.0, true), Decision::Speculate(0.5));
        assert_eq!(allocation(0.50, 5.0, true), Decision::Speculate(1.0));
        assert_eq!(allocation(0.60, 5.0, true), Decision::Speculate(2.0));
        assert_eq!(allocation(0.75, 5.0, true), Decision::Allow(5.0));
    }

    #[test]
    fn a_lower_supplied_cap_is_never_raised() {
        for c in [0.45, 0.50, 0.60, 0.75, 0.99] {
            assert_eq!(allocation(c, 0.2, false), Decision::Speculate(0.2));
        }
    }

    #[test]
    fn undefined_and_out_of_range_values_cannot_pass() {
        assert_eq!(allocation(f64::NAN, 1.0, true), Decision::Invalid);
        assert_eq!(allocation(0.75, 101.0, true), Decision::Invalid);
        assert_eq!(allocation(0.75, f64::INFINITY, true), Decision::Invalid);
    }
}
