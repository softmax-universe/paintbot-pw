## A stand-in for Coglet's `libcoglet_seat`, built by test_paintbot_coglet_seat.nim. The seat's
## "module" is a JSON list with what each step does: {"actions", "llm", "log", "error", "time_us"}. The
## events of every step are appended to the file $COGLET_STUB_EVENTS as JSON lines.
import std/[json, os]
import ../examples/paintbot/cbor

type Seat = ref object
  steps, manifest: JsonNode
  step: int
  timeUs: uint64
  outputs: array[4, seq[string]]

proc text(data: ptr UncheckedArray[char], len: csize_t): string =
  for i in 0..<len.int: result.add data[i]

type Turn = object
  seat: pointer
  events: ptr UncheckedArray[char]
  eventsLen: csize_t
  stopped: int32

proc step(seat: Seat, events: string, time: uint64): bool =
  let log = open(getEnv("COGLET_STUB_EVENTS"), fmAppend)
  log.writeLine $(%*{"time": time, "events": readCbor(events)})
  log.close()
  let step = if seat.step < seat.steps.len: seat.steps[seat.step] else: newJObject()
  inc seat.step
  seat.timeUs = step{"time_us"}.getInt.uint64
  seat.outputs = [newSeq[string](), @[], @[step{"log"}.getStr], @[step{"error"}.getStr]]
  for kind, name in ["actions", "llm"]:
    for item in step{name}.getElems:
      var bytes: string
      bytes.putJson item
      seat.outputs[kind].add bytes
  "error" in step

{.push cdecl, exportc, dynlib.}
proc coglet_seat_open(wasm: ptr UncheckedArray[char], wasmLen: csize_t, manifest: ptr UncheckedArray[char],
    manifestLen: csize_t, config: ptr UncheckedArray[char], configLen: csize_t, seed: uint64,
    error: ptr UncheckedArray[char], errorCap: csize_t): pointer =
  let seat = Seat(manifest: parseJson(manifest.text(manifestLen)))
  doAssert parseJson(config.text(configLen))["compute"].getInt > 0
  if "refuse" in seat.manifest:
    let reason = seat.manifest["refuse"].getStr
    doAssert reason.len < errorCap.int
    copyMem(error, reason.cstring, reason.len+1)
    return nil
  seat.steps = parseJson(wasm.text(wasmLen))
  GC_ref(seat)
  cast[pointer](seat)
proc coglet_seat_subscribes(seat: pointer, kind: ptr UncheckedArray[char], len: csize_t): int32 =
  int32(%kind.text(len) in cast[Seat](seat).manifest["subscriptions"].getElems)
proc coglet_seat_step_all(turns: ptr UncheckedArray[Turn], count: csize_t, time: uint64) =
  for turn in turns.toOpenArray(0, count.int-1).mitems:
    turn.stopped = int32(cast[Seat](turn.seat).step(turn.events.text(turn.eventsLen), time))
proc coglet_seat_output(seat: pointer, kind: int32, index: csize_t, len: ptr csize_t): pointer =
  let items = addr cast[Seat](seat).outputs[kind]
  if index.int >= items[].len: return nil
  len[] = items[][index.int].len.csize_t
  if len[] == 0: cast[pointer](items) else: addr items[][index.int][0]
proc coglet_seat_compute(seat: pointer): uint64 = 7
proc coglet_seat_time_us(seat: pointer): uint64 = cast[Seat](seat).timeUs
{.pop.}
