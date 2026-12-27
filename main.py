"""Sandbox entrypoint for Harborline Steady Options.

Copies PREDICTED.json (the predicted.gg bind-by-receipt file sitting
next to this script) to /output/PREDICTED.json. Deterministic and
offline; the live trading bot is bot.py, which runs outside the
sandbox on the entrant's own machine against api.predicted.gg.
"""
import os
import shutil


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    with open(src, "rb") as fh:
        payload = fh.read()
    os.makedirs("/output", exist_ok=True)
    # Write the exact bytes so repeat runs are byte-identical.
    with open("/output/PREDICTED.json", "wb") as fh:
        fh.write(payload)


if __name__ == "__main__":
    main()
