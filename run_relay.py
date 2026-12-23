"""Run this checkout's Relay in the caller's working directory."""

from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

# -I and -P omit the script directory. Give the sibling package a private
# name so we neither reuse an imported relay nor add the checkout to sys.path.
package_init = Path(__file__).resolve().parent / "relay" / "__init__.py"
spec = spec_from_file_location("_relay_source", package_init)
package = module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)

cli = import_module(".cli", spec.name)
raise SystemExit(cli.main())
