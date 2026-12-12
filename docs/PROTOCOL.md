# Lyrics / playback protocol (robot <-> server)

All messages are JSON over the existing xiaozhi websocket; text-message types are dispatched in
`upstream-server/core/connection.py` (`_route_message`) and `handle/textMessageType.py`.

## Server -> robot

```json
{"type":"song_start"}
```
Sent immediately before the first audio frame of a song. The firmware stores the current audio frame
counter as the song anchor.

```json
{"type":"lyrics","dur":223.0,"lines":[{"t":15.2,"rows":["첫 줄","둘째 줄"]},{"t":19.4,"rows":["..."]}]}
```
`dur` = song duration in seconds, `t` = absolute song position of that line, `rows` = up to 4 display
lines already wrapped for the 320 px panel. An empty `lines` array clears the overlay.

```json
{"type":"lyrics","lines":[]}
```

## Robot -> server

```json
{"type":"playpos","rx":1048576,"played":983040}
```
Emitted at 5 Hz while a song plays: bytes received / frames actually played. The firmware derives
song position from `played`, **not** from what was sent — that is what removes the old 2–5 s drift
(the buffer used to be attributed to elapsed time).

## Why the schedule is pushed at once
Calling an MCP tool per lyric line queues messages and stalls the websocket; one `lyrics` message with
the full schedule plus a robot-side clock keeps the connection idle during playback.

## Legacy
Older builds used `{"type":"lyrics","lines":[3 lines],"cur":1,"prog":0.42}` pushed at 5 Hz from the
server. Kept only as a reference; it drifts whenever the stream buffer grows.
