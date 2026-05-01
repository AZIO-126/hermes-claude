"""Fixtures for the sandbox harness.

Each fixture is a pure-Python builder — no bundled binary blobs. Seeds
are written into the ephemeral env dir the runner creates per scenario
run, so tests are hermetic and reproducible.
"""
