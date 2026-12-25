"""Live domain lookups. Nothing is stored: every call asks the outside world again."""
import asyncio
import logging

from . import dns, registration, tls, web
from .names import InvalidName, Name, parse, strip_url
from .net import LookupFailed, NotFound

__all__ = ["InvalidName", "Name", "SECTIONS", "collect", "parse", "strip_url"]

SECTION_TIMEOUT = 20.0
SECTIONS = {
    "registration": registration.collect,
    "dns":          dns.collect,
    "ssl":          tls.collect,
    "web":          web.collect,
}

log = logging.getLogger("uvicorn.error")


async def collect(section: str, name: Name) -> dict:
    """Never raises: one failing section must not take the others down."""
    try:
        async with asyncio.timeout(SECTION_TIMEOUT):
            return {"status": "ok", **await SECTIONS[section](name)}
    except NotFound as e:
        return {"status": "not_found", "error": str(e)}
    except LookupFailed as e:
        return {"status": "unavailable", "error": str(e)}
    except TimeoutError:
        return {"status": "unavailable", "error": "The lookup took too long"}
    except Exception:
        log.exception("Domain lookup failed: %s", section)
        return {"status": "unavailable", "error": "Something went wrong during this lookup"}
