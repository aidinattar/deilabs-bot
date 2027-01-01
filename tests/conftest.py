"""Keep the tests away from real data: paths are read at import time."""

import os
import tempfile

os.environ["DEILABS_DATA_DIR"] = tempfile.mkdtemp(prefix="deilabs-tests-")
