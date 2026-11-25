# Live stream validation

## Hardware observations — November 25, 2026

Environment: Qubo Video Doorbell Pro HCD04C, Home Assistant OS 18.5,
Home Assistant Core 2026.11.3, integration 0.4.0 plus the camera prototype,
and qubopy 0.2.0.

| Check | Observed result |
|---|---|
| Authenticated cloud RTSPS URL | Created successfully using qubopy |
| FFmpeg over TCP, five-second video decode | 40 video frames; exit code 0; no decoder errors |
| Home Assistant configuration check | Passed before loading the camera prototype |
| Device registration | Live camera appeared on the existing HCD04C device; six entities total |
| Home Assistant browser player | Live video displayed; on-camera timestamp advanced between observations |
| Cloud stop acknowledgement | `stop_stream(quality="high")` returned `False` in the standalone probe; server-side teardown was not confirmed |

The first prototype mistakenly used `async_stream_source`; browser playback was
verified only after correcting it to Home Assistant's `stream_source` method.
No private account identifiers, signed URLs, or images are included in this report.

## Candidate regression tests

Run `python -m unittest discover -s tests -v`.

The tests use small Home Assistant boundary doubles and exercise source method
dispatch, device association, TCP options, thumbnail behavior, concurrent requests,
idle URL renewal, off/on cleanup, cancellation, safe errors, and motion coordination.
They do not validate Home Assistant's HLS implementation or the Qubo cloud service.

The PR candidate refines the working prototype with a startup grace period,
bidirectional motion coordination, and ownership-aware teardown. These refinements
are covered by regression tests; the exact candidate has not been redeployed to
the physical device.

## Still requiring hardware coverage

- Reopening after Home Assistant's idle timeout or signed URL expiry.
- Long-duration viewing, offline/recovery behavior, and integration unload while viewing.
- Concurrent Home Assistant viewers and competition with the Qubo mobile app.
- Physical motion/person events during live viewing and live requests during clip capture.
- Confirmed server-side teardown, audio playback, and other device models.
- Full Home Assistant integration tests and compatibility with the documented minimum
  Home Assistant release. Existing hassfest/HACS CI remains required.
