# Contributing

Bug reports, ideas and pull requests are welcome.

## Set up

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python generate_data.py --rows 3000 --out data_ci_sample.csv
DATAPULSE_DATA_FILE=./data_ci_sample.csv pytest -q
```

## Before you open a pull request

- The tests pass. A bug fix comes with a test that fails without it.
- Every number an insight shows is calculated from the rows. Don't add generated claims.
- Quote column names and pass values as bound parameters; never put user input into SQL text.
- Keep one change per pull request.
