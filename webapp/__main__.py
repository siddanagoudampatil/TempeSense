"""
Start the local chat UI.

  python -m webapp --demo   credential-free demo: synthetic data, no model
  python -m webapp          live: City of Tempe ArcGIS and the model in .env

It listens on 127.0.0.1 only; the model key stays in the server's environment.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

import uvicorn

from run_municipal_agent import MunicipalAgent
from webapp.app import create_app
from webapp.demo import DemoCatalog, build_demo_agent


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the TempeSense chat UI locally.")
    parser.add_argument("--demo", action="store_true", help="use synthetic data and no model (no credentials needed)")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    if args.demo:
        catalog = DemoCatalog.load()
        app = create_app(build_demo_agent(catalog), demo=catalog)
    else:
        try:
            app = create_app(MunicipalAgent())
        except ValueError as exc:
            print(f"[CONFIGURATION ERROR] {exc} Use --demo to run without credentials.", file=sys.stderr)
            return 2
    print(f"TempeSense chat UI ({'demo' if args.demo else 'live'}): http://127.0.0.1:{args.port}")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
