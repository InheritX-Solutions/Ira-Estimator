"""Use Uvicorn's preferred event loop in tests when its optional backend is installed."""

import asyncio

try:
    import uvloop
except ImportError:  # pragma: no cover - non-Linux or minimal development installs
    pass
else:
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
