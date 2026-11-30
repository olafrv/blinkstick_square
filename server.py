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
from typing import Annotated, Literal, Optional, Union
from pydantic import BaseModel, Field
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
    title="BlinkStick Square API Server",
    summary="RESTful API server to control the BlinkStick Square",
    version="2.0.0",
    description="""
Controls one BlinkStick Square USB light. All endpoints use HTTP Basic auth.

**All endpoints are `GET`, but every endpoint except `/color` changes the
light.** Do not call them speculatively, prefetch them or retry them blindly.

### How commands run
All commands go through **one worker thread that owns the USB device**, so
requests never drive the light in parallel. Commands run in arrival order
from a bounded queue (`BS_SQ_QUEUE_SIZE`, default 8); when it is full the
request gets **429** (retry later).

* **`/on` and `/off` take priority**: they stop the running animation within
  one step and drop queued commands, which return
  `{"result": "cancelled", "reason": "superseded"}`; the interrupted one
  returns `"reason": "preempted"`.
* **`/blink` and `/pulse` end with the light off**, also when cancelled, and
  off becomes the resting colour. Send `/on` afterwards to keep a colour.
* **`/morph`** ends in its target colour, which becomes the resting colour.
* **`/color`** reads the colour back from the device; it waits its turn
  behind a running animation.

### Waiting and timeouts
With `wait=true` (default) the response comes when the command has run,
which includes any time spent waiting in the queue. Command run times:
`/pulse` 2 × `duration`, `/blink` 2 × `delay` × `repeats` (up to 100 min),
`/morph` `duration`; `/on`, `/off`, `/color` a few ms.
Set your client timeout above that, or use **`wait=false`**, which answers
at once with `{"result": "queued", "pending": <n>}`. If a waiting client
disconnects before its command has started, the command is dropped.

### Colours
CSS colour names (`red`, `orange`) or hex `#rrggbb` / `#rgb`. In a URL,
send `#` as `%23` (e.g. `color=%23ff8800`).
""",
    openapi_tags=[{"name": "light",
                   "description": "Read and change the BlinkStick colour"}],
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
Wait = Annotated[bool, Query(
    description="true: answer when the command has run (including time "
                "queued); false: answer at once with the queue position")]
Color = Annotated[str, Query(
    description="CSS colour name or hex #rrggbb / #rgb (send # as %23)",
    examples=["red", "#ff8800"])]
Steps = Annotated[int, Query(
    ge=1, le=255,
    description="Number of colour steps per fade (smoothness)")]


def _ms(description):
    return Annotated[int, Query(ge=10, le=60000, description=description)]


# ---- OpenAPI response documentation --------------------------------------
# These models only document the responses; handlers return plain dicts.

class Done(BaseModel):
    result: Literal[True] = Field(description="The command has run")


class Queued(BaseModel):
    result: Literal["queued"] = Field(description="Accepted (wait=false)")
    pending: int = Field(description="Commands waiting in the queue")


class CancelledResult(BaseModel):
    result: Literal["cancelled"]
    reason: Literal["preempted", "superseded"] = Field(
        description="preempted: stopped while running by /on or /off; "
                    "superseded: dropped from the queue by /on or /off")


class ColorValue(BaseModel):
    name: Optional[str] = Field(
        description="CSS colour name, or null if the colour has none")
    hex: str = Field(description="Lowercase #rrggbb", examples=["#ff0000"])


class ColorRead(BaseModel):
    result: ColorValue


class ErrorDetail(BaseModel):
    detail: str


CommandResult = Union[Done, Queued, CancelledResult]

_EX = {
    "done": {"summary": "Command has run (wait=true)",
             "value": {"result": True}},
    "queued": {"summary": "Accepted, not run yet (wait=false)",
               "value": {"result": "queued", "pending": 1}},
    "cancelled": {"summary": "Cancelled by /on or /off",
                  "value": {"result": "cancelled", "reason": "preempted"}},
}


def _error(description, detail):
    return {"model": ErrorDetail, "description": description,
            "content": {"application/json": {"example": {"detail": detail}}}}


R200_COMMAND = {200: {
    "model": CommandResult,
    "description": "Done, queued (wait=false) or cancelled",
    "content": {"application/json": {"examples": _EX}}}}
R200_COLOR = {200: {
    "model": Union[ColorRead, CancelledResult],
    "description": "Current colour (or cancelled if dropped by /on, /off)",
    "content": {"application/json": {"examples": {
        "named": {"summary": "Colour with a CSS name",
                  "value": {"result": {"name": "red", "hex": "#ff0000"}}},
        "unnamed": {"summary": "Colour without a CSS name",
                    "value": {"result": {"name": None, "hex": "#ff8800"}}},
    }}}}}
R400 = {400: _error("Unknown colour", "unknown color 'nope'")}
R401 = {401: _error("Missing or wrong Basic auth credentials",
                    "Incorrect username or password")}
R429 = {429: _error("Command queue full, device busy: retry later",
                    "device busy, queue full")}
R503 = {503: _error(
    "Device error or not found (JSON body); it is looked up again on the "
    "next request, so re-plugging recovers. The server also answers 503 "
    "with a plain-text body when too many connections are open (retry).",
    "no device found")}
RESPONSES = {**R401, **R429, **R503}
COMMAND_RESPONSES = {**R200_COMMAND, **RESPONSES}
COLOR_RESPONSES = {**R200_COMMAND, **R400, **RESPONSES}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url='/docs#')


@app.get("/color", operation_id="getColor", tags=["light"],
         summary="Read the current colour",
         responses={**R200_COLOR, **RESPONSES})
async def color(_: Auth):
    """Read the colour back from the device. Read-only, but it waits its
    turn behind a running animation."""
    return await run("color")


@app.get("/on", operation_id="turnOn", tags=["light"],
         summary="Set a steady colour", responses=COLOR_RESPONSES)
async def on(_: Auth, color: Color = "green", wait: Wait = True):
    """**Changes the light.** Sets a steady (resting) colour. Takes priority:
    cancels the running animation and drops queued commands. Runs in a few
    ms."""
    return await run("on", wait, preempt=True, rgb=to_rgb(color))


@app.get("/off", operation_id="turnOff", tags=["light"],
         summary="Turn the light off", responses=COMMAND_RESPONSES)
async def off(_: Auth, wait: Wait = True):
    """**Changes the light.** Turns it off (resting colour black). Takes
    priority: cancels the running animation and drops queued commands. Runs
    in a few ms."""
    return await run("off", wait, preempt=True)


@app.get("/pulse", operation_id="pulse", tags=["light"],
         summary="Pulse a colour once", responses=COLOR_RESPONSES)
async def pulse(_: Auth, color: Color = "blue",
                duration: _ms("Milliseconds per fade (in, then out)") = 1000,
                steps: Steps = 50, wait: Wait = True):
    """**Changes the light.** Goes dark, fades in to `color` and back out,
    and ends with the light off (resting colour black). Takes
    2 × `duration`."""
    return await run("pulse", wait, rgb=to_rgb(color),
                     duration=duration, steps=steps)


@app.get("/blink", operation_id="blink", tags=["light"],
         summary="Blink a colour", responses=COLOR_RESPONSES)
async def blink(_: Auth, color: Color = "green",
                delay: _ms("Milliseconds on, and then off, per blink") = 500,
                repeats: Annotated[int, Query(
                    ge=1, le=50, description="Number of blinks")] = 3,
                wait: Wait = True):
    """**Changes the light.** Blinks `color` `repeats` times and ends with
    the light off (resting colour black). Takes 2 × `delay` × `repeats`."""
    return await run("blink", wait, rgb=to_rgb(color),
                     delay=delay, repeats=repeats)


@app.get("/morph", operation_id="morph", tags=["light"],
         summary="Fade to a new steady colour", responses=COLOR_RESPONSES)
async def morph(_: Auth, color: Color = "yellow",
                duration: _ms("Milliseconds for the whole fade") = 6000,
                steps: Steps = 100, wait: Wait = True):
    """**Changes the light.** Fades from the resting colour to `color`, which
    becomes the new resting colour. Takes `duration`."""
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
