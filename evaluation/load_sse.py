"""Drive the actual session SSE route over a private loopback HTTP socket."""

import asyncio
from contextlib import asynccontextmanager, aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
from time import perf_counter

import httpx2
import uvicorn

from evaluation.load_metrics import Observations, Trace
from web_api.app import create_app
from web_api.auth import WebAuthorization


SSE_DEADLINE_SECONDS = 15


@asynccontextmanager
async def local_stream_server(listener, db_url, embedding_provider):
    app = create_app(
        incident_url=db_url,
        runtime_url=db_url,
        remediation_url=db_url,
        knowledge_url=db_url,
        embedding_provider=embedding_provider,
        authorization=WebAuthorization(configuration=""),
    )
    server = uvicorn.Server(uvicorn.Config(
        app, http="h11", lifespan="off", access_log=False, log_config=None,
        proxy_headers=False, timeout_graceful_shutdown=5,
    ))
    url = "http://127.0.0.1:" + str(listener.getsockname()[1])
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    task.result()
                    raise RuntimeError("load SSE server did not start")
                await asyncio.sleep(0.01)
        async with httpx2.AsyncClient(
            base_url=url,
            trust_env=False,
            # The application heartbeat has the same period as an expected-frame deadline.
            timeout=httpx2.Timeout(SSE_DEADLINE_SECONDS, read=2 * SSE_DEADLINE_SECONDS),
        ) as client:
            yield client, app.state.sse_streams
    finally:
        server.should_exit = True
        await task


async def _session_frames(response, session_id):
    response.raise_for_status()
    if not response.headers["content-type"].startswith("text/event-stream"):
        raise RuntimeError("unexpected_sse_content_type")
    fields = {}
    async for line in response.aiter_lines():
        if line:
            key, _, value = line.partition(":")
            fields[key] = value.lstrip(" ")
        elif fields:
            kind = fields.get("event")
            if kind == "stream_error":
                raise RuntimeError("sse_server_error")
            if kind == "session_event":
                body = json.loads(fields["data"])
                if body["session_id"] != session_id or body["cursor"] != fields["id"]:
                    raise RuntimeError("sse_cursor_or_session_mismatch")
                yield body, perf_counter(), datetime.now(timezone.utc)
            fields = {}


@dataclass(slots=True)
class StreamRun:
    trace: Trace
    setup_sequence: int
    events: list[tuple[str, int]] = field(default_factory=list)
    end_sequence: int | None = None
    reconnects: int = 0


class StreamClient:
    def __init__(self, runtime, client, observations: Observations):
        self.runtime = runtime
        self.client = client
        self.observations = observations

    def _write(self, session_id, *kinds):
        with self.runtime.transaction() as connection:
            for kind in kinds:
                self.runtime.event(connection, session_id, kind, "m42-load")

    async def run(
        self,
        stream: StreamRun,
        ready,
        started: asyncio.Event,
        commands_done: asyncio.Event,
    ) -> None:
        trace = stream.trace
        session_id = trace.session_id
        path = f"/api/sessions/{session_id}/events"
        opened = perf_counter()
        connected_at = datetime.now(timezone.utc)

        async def through(frames, until):
            async for event, received, received_at in frames:
                stream.events.append((event["event_id"], event["sequence"]))
                event_trace = replace(
                    trace,
                    event_id=event["event_id"],
                    command_id=event["metadata"].get("command_id"),
                )
                event_at = datetime.fromisoformat(event["timestamp"])
                event_ms = (received_at - event_at).total_seconds() * 1000
                kind = event["event_type"]
                if kind in {"m42_live", "m42_final"}:
                    self.observations.add(
                        "sse_live", received - event_ms / 1000, event_trace, elapsed_ms=event_ms,
                    )
                elif event_trace.command_id and event_at >= connected_at:
                    self.observations.add(
                        "sse_command_delivery", received - event_ms / 1000, event_trace,
                        elapsed_ms=event_ms,
                    )
                if until(event):
                    return event, received
            raise RuntimeError("sse_ended_before_expected_event")

        try:
            async with self.client.stream("GET", path) as response:
                async with aclosing(_session_frames(response, session_id)) as frames:
                    async with asyncio.timeout(SSE_DEADLINE_SECONDS):
                        await through(frames, lambda row: row["sequence"] == stream.setup_sequence)
                    ready()
                    await started.wait()
                    await asyncio.to_thread(self._write, session_id, "m42_live")
                    async with asyncio.timeout(SSE_DEADLINE_SECONDS):
                        last, _ = await through(frames, lambda row: row["event_type"] == "m42_live")
            # The response (and its TCP connection) has closed before writing the backlog.
            await asyncio.to_thread(self._write, session_id, "m42_backlog", "m42_backlog_end")
            reconnect = perf_counter()
            async with asyncio.timeout(SSE_DEADLINE_SECONDS) as frame_deadline:
                async with self.client.stream(
                    "GET", path, headers={"Last-Event-ID": last["cursor"]},
                ) as response:
                    async with aclosing(_session_frames(response, session_id)) as frames:
                        end, received = await through(
                            frames, lambda row: row["event_type"] == "m42_backlog_end",
                        )
                        stream.reconnects += 1
                        self.observations.add(
                            "sse_reconnect", reconnect, replace(trace, event_id=end["event_id"]),
                            elapsed_ms=(received - reconnect) * 1000,
                        )
                        frame_deadline.reschedule(None)

                        async def finish_after_commands():
                            await commands_done.wait()
                            await asyncio.to_thread(self._write, session_id, "m42_final")
                            frame_deadline.reschedule(
                                asyncio.get_running_loop().time() + SSE_DEADLINE_SECONDS,
                            )

                        # Keep consuming real command events while the other writers finish.
                        async with asyncio.TaskGroup() as tasks:
                            tasks.create_task(finish_after_commands())
                            end, _ = await through(frames, lambda row: row["event_type"] == "m42_final")
                        stream.end_sequence = end["sequence"]
            self.observations.add("sse_stream", opened, trace)
        except Exception as error:
            self.observations.failed("sse_stream", opened, trace, error)
