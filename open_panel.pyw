"""Stable target for Windows shortcuts across controller upgrades."""
import json
import sys
from pathlib import Path


if __name__=="__main__":
    base=Path(__file__).resolve().parent
    version=Path(json.loads((base/"installed.json").read_bytes())["version"]).resolve()
    if version.parent!=(base/"versions").resolve():
        raise ValueError("控制器安装目录不正确")
    sys.path.insert(0,str(version))
    from panel import show
    show()
