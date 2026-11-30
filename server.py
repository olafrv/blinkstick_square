import os
import asyncio
import logging.config
from contextlib import asynccontextmanager
import time
import logging
import webcolors
import secrets
import uvicorn
from dotenv import load_dotenv
from typing import Annotated
from fastapi import FastAPI, Request, Depends, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import (
    RedirectResponse,
)
from blinkstick_python.blinkstick import blinkstick
import colorlog
from device import DeviceController, QueueFull, Cancelled


class ColoredFormatter(colorlog.ColoredFormatter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.converter = time.gmtime


logging.config.fileConfig('logging.conf', disable_existing_loggers=False)
logger = logging.getLogger(__name__)

load_dotenv()

ctl = DeviceController(blinkstick.find_first,
                       maxsize=int(os.getenv("BS_SQ_QUEUE_SIZE", "8")))


@asynccontextmanager
async def lifespan(app: FastAPI):
    ctl.start()
    yield
    ctl.stop()  # leave the light off on shutdown/restart

app = FastAPI(
    lifespan=lifespan,
    title="BlickStick-Square API Server",
    summary="RESTful API server to control the BlinkStick Square",
    description="""
All commands go through **one worker thread that owns the USB device**, so
requests never drive the BlinkStick in parallel. Commands run in arrival
order from a bounded queue (`BS_SQ_QUEUE_SIZE`, default 8); when it is full
the request gets **429**.

* **`/on` and `/off` take priority**: they stop the running animation within
  one step and drop queued commands, which return `{"result": "cancelled"}`.
* **`/blink` and `/pulse` are temporary**: when they end, or are cancelled,
  the light returns to its resting colour (the last `/on`, `/off` or
  `/morph`).
* **`/morph`** ends in its target colour, which becomes the resting colour.
* **`/color`** reads the colour back from the device; it waits its turn
  behind a running animation.

`wait=true` (default) answers once the command has run; `wait=false` answers
at once with `{"result": "queued", "pending": <n>}`.

Colours are CSS names (`red`) or hex (`#ff0000`; send `#` as `%23`).
""",
    redoc_url=None
)

default_username = os.getenv("BS_SQ_API_USERNAME")
if default_username is None:
    default_username = 'admin'
    logger.warning(f"Username empty, set to '{default_username}'")   
default_username_bytes = default_username.encode("UTF-8")

default_password = os.getenv("BS_SQ_API_PASSWORD")
if default_password is None:
    default_password = secrets.token_hex(16)
    logger.warning(f"Password empty, set random for '{default_username}'")
default_password_bytes = default_password.encode("UTF-8")

security = HTTPBasic()


def check_login(
    credentials: Annotated[HTTPBasicCredentials, Depends(security)]
):
    current_username_bytes = credentials.username.encode("utf8")
    is_correct_username = secrets.compare_digest(
        current_username_bytes, default_username_bytes
    )
    current_password_bytes = credentials.password.encode("utf8")
    is_correct_password = secrets.compare_digest(
        current_password_bytes, default_password_bytes
    )
    if is_correct_username and is_correct_password:
        logging.info(f"user '{credentials.username}' authenticated")
        return credentials.username
    else:
        logging.error(f"user '{credentials.username}' authentication failed")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "*"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_process_time_header(request: Request, call_next):
    start_time = time.time()
    response = await call_next(request)
    process_time = time.time() - start_time
    response.headers["X-Process-Time"] = str(process_time)
    return response


def to_rgb(color: str):
    try:
        c = webcolors.name_to_rgb(color) if not color.startswith("#") \
            else webcolors.hex_to_rgb(color)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"unknown color '{color}'")
    return (c.red, c.green, c.blue)


async def run(cmd, wait=True, preempt=False, **kwargs):
    try:
        fut = ctl.submit(cmd, preempt=preempt, **kwargs)
    except QueueFull:
        raise HTTPException(status_code=429, detail="device busy, queue full")
    if not wait:
        return {"result": "queued", "pending": ctl.pending}
    try:
        return {"result": await asyncio.wrap_future(fut)}
    except Cancelled as e:
        return {"result": "cancelled", "reason": str(e)}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


Auth = Annotated[str, Depends(check_login)]
Ms = Annotated[int, Query(ge=10, le=60000, description="Milliseconds")]
Steps = Annotated[int, Query(ge=1, le=255,
                             description="Number of colour steps")]
Wait = Annotated[bool, Query(
    description="true: answer when the command has run; "
                "false: answer at once with the queue position")]
Color = Annotated[str, Query(
    description="CSS colour name or #rrggbb (send # as %23)")]


def _error(description, detail):
    return {"description": description,
            "content": {"application/json": {"example": {"detail": detail}}}}


R400 = {400: _error("Unknown colour", "unknown color 'nope'")}
R429 = {429: _error("Command queue full, device busy: retry later",
                    "device busy, queue full")}
R503 = {503: _error("Device error or not found; it is looked up again on "
                    "the next request, so re-plugging recovers",
                    "no device found")}
RESPONSES = {**R429, **R503}
COLOR_RESPONSES = {**R400, **RESPONSES}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url='/docs#')


@app.get("/color", responses=RESPONSES)
async def color(_: Auth):
    """Read the current colour back from the device
    (waits behind a running animation)."""
    return await run("color")


@app.get("/on", responses=COLOR_RESPONSES)
async def on(_: Auth, color: Color = "green", wait: Wait = True):
    """Set a steady colour. Cancels the running animation and drops
    queued commands."""
    return await run("on", wait, preempt=True, rgb=to_rgb(color))


@app.get("/off", responses=RESPONSES)
async def off(_: Auth, wait: Wait = True):
    """Turn the light off. Cancels the running animation and drops
    queued commands."""
    return await run("off", wait, preempt=True)


@app.get("/pulse", responses=COLOR_RESPONSES)
async def pulse(_: Auth, color: Color = "blue", duration: Ms = 1000,
                steps: Steps = 50, wait: Wait = True):
    """Fade in and out once (`duration` per fade), then return to the
    resting colour."""
    return await run("pulse", wait, rgb=to_rgb(color),
                     duration=duration, steps=steps)


@app.get("/blink", responses=COLOR_RESPONSES)
async def blink(_: Auth, color: Color = "green",
                delay: Annotated[int, Query(
                    ge=10, le=60000,
                    description="Milliseconds on and off")] = 500,
                repeats: Annotated[int, Query(ge=1, le=50)] = 3,
                wait: Wait = True):
    """Blink `repeats` times, then return to the resting colour."""
    return await run("blink", wait, rgb=to_rgb(color),
                     delay=delay, repeats=repeats)


@app.get("/morph", responses=COLOR_RESPONSES)
async def morph(_: Auth, color: Color = "yellow", duration: Ms = 6000,
                steps: Steps = 100, wait: Wait = True):
    """Fade from the resting colour to `color`, which becomes the new
    resting colour."""
    return await run("morph", wait, rgb=to_rgb(color),
                     duration=duration, steps=steps)


if __name__ == "__main__":
    logger.info(f"Started by python ({__name__})")
    host = "0.0.0.0"
    port = "8000"
    logger.info(f"Running uvicorn on {host}:{port}")
    uvicorn.run(app,
                host=host,
                port=port,
                workers=1,  # one process must own the USB device
                limit_concurrency=20,
                log_config="logging.conf",
                use_colors=False)
