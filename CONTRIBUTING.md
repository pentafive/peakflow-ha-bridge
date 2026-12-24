# Contributing to Peak Flow Meter

Thank you for your interest in contributing!

## Ways to Contribute

- **Bug reports**: include your meter, the integration and Home Assistant versions, and how Bluetooth reaches the meter (adapter or proxy)
- **Another meter**: open a *New Meter* issue. The most useful thing is someone with a real one who can test
- **Documentation**: typos, unclear instructions, missing information
- **Code**: fork, make a branch, and open a pull request. Use conventional commits (`fix:`, `feat:`, `docs:`)

## How the Code Is Laid Out

Everything is in `custom_components/peakflow/`:

- `coordinator.py`: one meter's Bluetooth connection, storage, and whose reading it is
- `hub.py`: people, and the figures worked out from their readings on every meter
- `readings.py`, `zones.py`: a stored reading; percentages and zones
- `meters/`: one driver per meter family (`sonmol.py`, `cmi.py`), each with a `*_protocol.py` that only builds and reads frames. Do not import anything from Home Assistant in a protocol module

## Rules That Protect People's Readings

- A reading is on disk before the meter is told to remove or acknowledge it
- If it is unclear which reading the meter would remove, don't remove any
- The Sonmol's "delete all data" command must stay impossible to send
- A missing zone is better than a wrong one, and a wrong green is the worst

## Testing

```bash
# Parser tests and linter
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements_dev.txt
pytest -q && ruff check .

# Simulated meters, and real config entries, in the Home Assistant image (needs Docker; a few minutes)
for t in scenarios entries; do
  docker run --rm --network none -v "$PWD:/r:ro" -w /r --entrypoint python \
    ghcr.io/home-assistant/home-assistant:2026.11.3 -B tests/$t.py
done
```

Both scripts take part of a test's name to run only those. Add a test for each fix or feature.

## Pull Request Guidelines

- Keep a pull request to a single change
- Update the documentation, and CHANGELOG.md for user-facing changes
- **No personal health data**: use made-up readings, names, Bluetooth addresses and meter ids, also in pictures

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
