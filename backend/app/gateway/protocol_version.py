"""The WebSocket protocol version this Backend speaks, and who it accepts.

版本號要跟 contracts/schemas/v1/manifest.json 一致（測試會比對）。Backend 與 Brain 是兩個
Python runtime，不直接 import contracts 產生的套件，所以這裡另存一份常數。
"""

from __future__ import annotations

import logging
import re

PROTOCOL_VERSION = "1.0.0"

logger = logging.getLogger(__name__)
_SEMVER = re.compile(r"^(\d+)\.\d+\.\d+$")


def protocol_version_compatible(client_version: object) -> bool:
    """Same MAJOR version is compatible (semver); a missing version is accepted.

    沒帶版本的舊客戶端照舊放行並記一筆，免得已經裝在現場的機台升級前就被擋掉；
    帶了版本卻不是 x.y.z 或主版本不同才拒絕。
    """
    if client_version is None or client_version == "":
        logger.warning("client_init without protocol_version; accepting as %s", PROTOCOL_VERSION)
        return True
    match = _SEMVER.match(client_version) if isinstance(client_version, str) else None
    if match is None:
        return False
    return match.group(1) == PROTOCOL_VERSION.split(".")[0]
