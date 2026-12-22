# Synthetic benchmark fixtures

Run these separately from the checkout root with the virtual environment active.

```sh
python -m pytest benchmarks/B01-parser-demo
python -m pytest benchmarks/B02-misleading
```

Both commands should exit 1. B01 mirrors the input paths of parser-demo and plants an off-by-one bug. B02 exposes a normalization failure through the report renderer. The default test suite only collects tests under the root tests directory. Mock agents do not run these fixtures or claim to repair them.
