# Rust pilot: uncertainty allocation

The experiment independently computes the numeric recommendation for already
classified evidence. It never authorizes an action, reads credentials, or
executes a tool. The Python module still evaluates assumption status and text;
the native code does not decide whether a claim is true. A recommended
speculative budget is never larger than the lower cap supplied to the evaluator.

```sh
python3 -B -m unittest discover -s tests -p test_uncertainty_governance.py
python3 -B experiments/rust-uncertainty/check_parity.py
rustc --edition=2021 --test experiments/rust-uncertainty/allocation.rs -o /tmp/aperture-allocation-tests
/tmp/aperture-allocation-tests
```

The fixture comparison is not a proof or production security assessment.
The native pilot is offline and not used by the interceptor.
