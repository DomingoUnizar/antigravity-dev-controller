import json
import subprocess
import sys

# The parent attaches our Windows Job before releasing stdin.
if __name__ == "__main__":
    args = json.load(sys.stdin)
    sys.exit(subprocess.run(args,stdin=subprocess.DEVNULL).returncode)
