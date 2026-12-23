## Coglet seats: a WebAssembly policy built with the Coglet guest SDK, run in the engine's process
## by Coglet's `coglet-seat` library (coworld/paintbot/guide.md, "Coglet policies").
##
## A Coglet perceives the same SeatView as a BASIC seat, sent as events, and acts through one
## `paintbot.command` action that holds the same commands. This module therefore imports no
## simulation module (tests/test_paintbot_seat_view_boundary.nim).
##
## The library is opened when the first Coglet is seated, so games without one do not need it.
import std/[dynlib, json, os, strutils, tables]
import cbor, oracle, seat_view

const
  CogletCodeSuffix* = ".step.wasm"
  CogletManifestSuffix* = ".coglet.json"
  Library = when defined(windows): "coglet_seat.dll"
            elif defined(macosx): "libcoglet_seat.dylib"
            else: "libcoglet_seat.so"
  CommandCapability = "paintbot.command"
  MapEvent = "paintbot.map"
  ViewEvent = "paintbot.view"
  ReplyEvent = "llm.reply"
  Compute = 12_000_000
    ## Wasmtime fuel for one step, about a unit per WebAssembly instruction. Ordinary code
    ## takes 1 to 4 ms for it, but loads that miss the cache take over 100 ms.
  WallTimeUs = 50_000
  TimePerTickUs* = 2_000
    ## Processor time a seat earns each tick. Even if 16 seats use all of it and never step on
    ## the same tick, that is 32 ms of a tick's 41.7. An ordinary Coglet uses about 0.5 ms.
  MaxSavedTimeUs* = 100_000
    ## The most a seat can save, and what it starts with: the first step reads the map.
  ## What every Coglet may use in one step. Compute is the limit that decides, the same on
  ## every machine. `wall_time_us` only stops a step that hangs in some other way. What a
  ## seat uses over many ticks is limited by its processor time (`TimePerTickUs`).
  Config = $(%*{
    "grants": [CommandCapability, "llm.complete"],
    "events": [MapEvent, ViewEvent, ReplyEvent],
    "compute": Compute, "wall_time_us": WallTimeUs,
    "memory_pages": 256, "stack_bytes": 262144, "host_bytes": 8 * 1024 * 1024,
    "outputs": 8, "data_bytes": 2 * 1024 * 1024, "log_bytes": 4096})
  TerrainStep* = 100 ## distance between the terrain heights in the map event
  MaxShouts = 4
  MaxShoutBytes = 256
  MaxLoggedErrors = 8
  Surface = "surface:" & repeat('0', 63) & "1"

type
  Handle = distinct pointer
  Turn = object
    ## `CogletSeatTurn` in Coglet's coglet_seat.h.
    seat: Handle
    events: cstring
    eventsLen: csize_t
    stopped: int32
  Api = object
    open: proc(wasm: cstring, wasmLen: csize_t, manifest: cstring, manifestLen: csize_t,
      config: cstring, configLen: csize_t, seed: uint64, error: cstring,
      errorCap: csize_t): Handle {.cdecl, gcsafe, raises: [].}
    subscribes: proc(seat: Handle, kind: cstring, len: csize_t): int32 {.cdecl, gcsafe, raises: [].}
    stepAll: proc(turns: ptr Turn, count: csize_t, time: uint64) {.cdecl, gcsafe, raises: [].}
    output: proc(seat: Handle, kind: int32, index: csize_t, len: ptr csize_t): ptr UncheckedArray[char] {.cdecl, gcsafe, raises: [].}
    compute, timeUs: proc(seat: Handle): uint64 {.cdecl, gcsafe, raises: [].}
  Output = enum
    actionOutput = 0, llmOutput = 1, logOutput = 2, errorOutput = 3
  Ask = object
    ## A model request the Coglet has made and not yet been answered.
    request, correlation: string
    oracleId: int32      ## 0 when the advisor refused it
    refusal: string
  CogletCommand* = object
    ## What the Coglet asked for this tick; unset fields leave the engine's defaults.
    walk*, look*, shoot*, charge*, sneak*, destruct*: bool
    goal*, aim*: Point
    shouts*: seq[string]
  CogletSeat* = ref object
    slot: int
    handle: Handle
    wantsMap, wantsView, wantsReplies: bool
    mapSent: bool
    batch: string        ## this tick's events, until its step has run
    waiting: seq[Ask]    ## the asks left once that step commits
    seq: uint64
    asks: seq[Ask]
    steps*, stopped*: int       ## steps run, and those that were stopped without effect
    compute*, peakCompute*: uint64
    timeUs*, peakTimeUs*: int64 ## processor time
    savedTimeUs: int64   ## what it may still use; below 0 the seat sits out until it is paid back
    satOut*: int         ## ticks it sat out
    log*: proc(text: string) {.closure.}

var api: Api
var apiLoaded: bool

proc loadApi() =
  if apiLoaded: return
  let path = getEnv("PW_COGLET_LIBRARY", Library)
  let lib = loadLib(path)
  if lib.isNil: raise newException(IOError, "cannot load the Coglet library " & path)
  template bindProc(field, name: untyped) =
    api.field = cast[typeof(api.field)](lib.symAddr(name))
    if api.field.isNil: raise newException(IOError, path & " has no " & name)
  bindProc(open, "coglet_seat_open")
  bindProc(subscribes, "coglet_seat_subscribes")
  bindProc(stepAll, "coglet_seat_step_all")
  bindProc(output, "coglet_seat_output")
  bindProc(compute, "coglet_seat_compute")
  bindProc(timeUs, "coglet_seat_time_us")
  apiLoaded = true

proc loadCogletSeat*(sourcePath: string, slot: int, seed: uint64): CogletSeat =
  ## The Coglet staged beside a seat's source file, or nil when the seat has none. Raises
  ## IOError or ValueError with a player-facing reason when it cannot be seated. The library
  ## keeps no global state per seat, and seats with the same package share compiled code.
  let codePath = sourcePath & CogletCodeSuffix
  if not fileExists(codePath): return nil
  loadApi()
  let code = readFile(codePath)
  let manifest = readFile(sourcePath & CogletManifestSuffix)
  var reason = newString(512)
  let handle = api.open(code.cstring, code.len.csize_t, manifest.cstring, manifest.len.csize_t,
    Config.cstring, Config.len.csize_t, seed, reason.cstring, reason.len.csize_t)
  if pointer(handle).isNil: raise newException(ValueError, $reason.cstring)
  proc wants(kind: string): bool = api.subscribes(handle, kind.cstring, kind.len.csize_t) != 0
  CogletSeat(slot: slot, handle: handle, savedTimeUs: MaxSavedTimeUs, wantsMap: wants(MapEvent), wantsView: wants(ViewEvent),
    wantsReplies: wants(ReplyEvent))

proc checkCogletSeat*(sourcePath: string) {.noreturn.} =
  ## Ends the process: 0 when the Coglet beside `sourcePath` can be seated, else 1 after
  ## printing the reason.
  try:
    if not loadCogletSeat(sourcePath, 0, 0).isNil: quit 0
    echo "no Coglet at ", sourcePath
  except IOError, ValueError: echo getCurrentExceptionMsg()
  quit 1

iterator outputs(seat: CogletSeat, kind: Output): string =
  ## What the latest step left of one kind. Logs and the error are single texts.
  var index = 0
  while true:
    var size: csize_t
    let data = api.output(seat.handle, kind.int32, index.csize_t, addr size)
    if data.isNil: break
    var bytes = newString(size.int)
    if size > 0: copyMem(addr bytes[0], data, size.int)
    yield bytes
    if kind in {logOutput, errorOutput}: break
    inc index

# ---------------------------------------------------------------------------------------
# Events. Lists of numbers are flat: the guide gives the fields of each row.
proc putEvent(o: var string, seat: CogletSeat, kind, payload, correlation: string, time: uint64) =
  inc seat.seq
  o.putMap 6
  o.putText "seq"; o.putUint seat.seq
  o.putText "kind"; o.putText kind
  o.putText "source"; o.putText Surface
  o.putText "payload"; o.add payload
  o.putText "logical_time"; o.putUint time
  o.putText "correlation_id"
  o.putText(if correlation.len > 0: correlation else: toHex(seat.seq, 32).toLowerAscii)

const Sample = 16 ## fine enough that samples see every pond (tests/test_paintbot_coglet_seat.nim)

proc waterRows*(v: SeatView): seq[int32] =
  ## For each row from mapMinY to mapMaxY: how many wet stretches it has, then the first and
  ## the past-the-end x of each, from mapMinX. Asking about every point of the map takes half
  ## a minute, so this asks only between samples that differ and next to them. It can
  ## miss single points at the tip of a shore.
  let x0 = v.mapMinX.int
  let width = v.mapMaxX.int-x0+1
  let columns = (width+Sample-2) div Sample + 1
  proc wetAt(dx, y: int): bool = v.waterAt(x0+min(dx, width-1), y) != 0
  proc sampled(y: int): seq[bool] =
    for k in 0..<columns: result.add wetAt(k*Sample, y)
  var above, below = sampled(v.mapMinY.int)
  var belowY = v.mapMinY.int
  for y in v.mapMinY.int..v.mapMaxY.int:
    if y > belowY:
      above = below
      belowY = min(belowY+Sample, v.mapMaxY.int)
      below = sampled(belowY)
    let row = result.len
    result.add 0
    var wet = false
    for k in 1..<columns:
      var shore = false
      for near in max(k-2, 0)..min(k+1, columns-1):
        if above[near] != wet or below[near] != wet: shore = true
      if not shore: continue
      for x in (if k == 1: 0 else: (k-1)*Sample+1)..min(k*Sample, width-1):
        if wetAt(x, y) != wet:
          wet = not wet
          result.add x.int32
          if wet: inc result[row]
    if wet: result.add width.int32

var mapPayload: string ## the same for every seat of the match

proc mapEvent(v: SeatView): string =
  ## Public geometry and the match's fixed rules, which no seat's fog hides.
  if mapPayload.len == 0:
    var heights, trenches: seq[int32]
    for y in countup(v.mapMinY.int, v.mapMaxY.int, TerrainStep):
      for x in countup(v.mapMinX.int, v.mapMaxX.int, TerrainStep): heights.add v.terrainHeight(x, y)
    for i in 0..<v.trenchCount.int:
      trenches.add [v.trenchX(i), v.trenchY(i), v.trenchW(i), v.trenchH(i)]
    mapPayload.putMap 7
    mapPayload.putInts "water", v.waterRows()
    mapPayload.putInts "awards", [v.awardBehind, v.awardBehindSeconds, v.awardBehindCogs, v.awardBehindCogsSeconds]
    mapPayload.putInts "bounds", [v.mapMinX, v.mapMinY, v.mapMaxX, v.mapMaxY]
    mapPayload.putText "heartland"; mapPayload.putBool ffa()
    mapPayload.putInts "trenches", trenches
    mapPayload.putInts "terrain_step", [TerrainStep.int32]
    mapPayload.putInts "terrain_heights", heights
  mapPayload

proc viewEvent(v: SeatView): string =
  ## Everything the seat may perceive this tick.
  var rows: seq[int32]
  template list(key: string, body: untyped) =
    rows.setLen 0
    body
    result.putInts key, rows
  result.putMap(if ffa(): 12 else: 10)
  result.putInts "gear", [v.gunRange, v.hasSniper, v.radarTicks, v.radarBoost, v.mistingTicks, v.hasUniform]
  result.putInts "self", v.dataValues
  list "heard":
    for i in 0..<v.heardCount.int: rows.add [v.heardSlot(i), v.heardX(i), v.heardY(i)]
  if ffa():
    list "seats":
      for i in 0..<Seats:
        var genes = 0'i32
        for locus in 0..<Loci:
          let gene = v.gene(i, locus)
          if gene < 0: (genes = -1; break)
          genes = genes or gene shl locus
        rows.add [v.kin(i), genes, v.seatScore(i), v.seatAlive(i)]
  list "agents":
    for i in 0..<Seats:
      let a = v.identityRow(i)
      rows.add [a.visible.int32, a.x, a.z, a.hp, a.team, a.carrying,
        (if a.visible: v.playerMisting(i) else: 0), (if a.visible: v.playerRadar(i) else: 0)]
  list "hearts":
    for i in 0..<v.heartCount.int:
      rows.add [v.controlX(i), v.controlY(i), v.controlOwner(i), v.controlCaptureTeam(i),
        v.controlCaptureTicks(i), v.controlContested(i), v.controlPoints(i)]
  list "sounds":
    for s in v.liveSounds: rows.add [s.kind, s.direction, s.distance, s.age]
  list "pickups":
    for i in 0..<v.pickupCount.int:
      let p = v.pickupRow(i)
      rows.add [p.visible.int32, p.x, p.z, p.kind]
  result.putText "speech"
  result.putArray v.heardCount.int
  for i in 0..<v.heardCount.int: result.putText v.heardText(i)
  result.putInts "scores", [v.glory(0), v.glory(1), v.teamLives(0), v.teamLives(1),
    v.teamCogsOut(0), v.teamCogsOut(1), v.territoryBoost]
  if ffa():
    list "great_hearts":
      for i in 0..<v.greatHeartCount.int:
        rows.add [v.greatHeartX(i), v.greatHeartY(i), v.greatHeartPresent(i),
          v.greatHeartProgress(i), v.greatHeartDormant(i)]
  list "glory_hearts":
    for i in 0..<v.gloryHeartCount.int:
      rows.add [v.gloryHeartX(i), v.gloryHeartY(i), v.gloryHeartTicksLeft(i)]

proc failure(ask: Ask, code, message: string): JsonNode =
  %*{"request_id": ask.request, "status": "failed",
    "error": {"code": code, "message": message, "retryable": true}}

proc reply(seat: CogletSeat, ask: Ask): JsonNode =
  ## The settled answer to a model request, or nil while it is pending.
  if ask.oracleId == 0: return ask.failure("resource_exhausted", ask.refusal)
  let (settled, answer) = settledAnswer(seat.slot, ask.oracleId)
  if not settled: return nil
  if answer.len == 0: return ask.failure("unavailable", "the advisor gave no usable answer")
  let answers = newJObject()
  for key, a in answer:
    let probabilities = newJObject()
    for label, p in a.probabilities: probabilities[label] = %p
    answers[key] = %*{"value": a.value, "confidence": a.confidence, "probabilities": probabilities}
  %*{"request_id": ask.request, "status": "succeeded", "output": {"answers": answers}}

# ---------------------------------------------------------------------------------------
# Actions.
proc toPoint(node: JsonNode, name: string): Point =
  if node.kind != JArray or node.len != 2 or node[0].kind != JInt or node[1].kind != JInt:
    raise newException(ValueError, name & " must be [x, y]")
  template whole(n: JsonNode): int32 = clamp(n.getBiggestInt, low(int32).BiggestInt, high(int32).BiggestInt).int32
  Point(x: whole(node[0]), z: whole(node[1]))

proc onMap(p: Point): Point =
  Point(x: clamp(p.x, minX().int32, maxX().int32), z: clamp(p.z, minZ().int32, maxZ().int32))

proc apply(command: var CogletCommand, args: JsonNode) =
  ## Adds one `paintbot.command` to the tick's command, or raises without changing it.
  var next = command
  for name, value in args:
    template flag(): bool =
      if value.kind != JBool: raise newException(ValueError, name & " must be true or false")
      value.getBool
    case name
    of "walk": (next.goal = value.toPoint(name); next.walk = true)
    of "look": (next.aim = value.toPoint(name).onMap; next.look = true)
    of "shoot": (next.aim = value.toPoint(name).onMap; next.look = true; next.shoot = true)
    of "charge": next.charge = flag()
    of "sneak": next.sneak = flag()
    of "destruct": next.destruct = flag()
    of "say":
      if value.kind != JArray: raise newException(ValueError, "say must be a list of texts")
      for line in value:
        if line.kind != JString: raise newException(ValueError, "say must be a list of texts")
        if next.shouts.len < MaxShouts:
          next.shouts.add line.getStr[0..<min(MaxShoutBytes, line.getStr.len)]
    else: raise newException(ValueError, "unknown argument " & name)
  command = next

proc complain(seat: CogletSeat, tick: int32, message: string) =
  ## Player-facing problems, the first few of a match.
  inc seat.stopped
  if seat.stopped <= MaxLoggedErrors and seat.log != nil:
    seat.log("\n[tick " & $tick & ": " & message & "]\n")
    if seat.stopped == MaxLoggedErrors: seat.log("[further errors are counted but not logged]\n")

proc sitsOut(seat: CogletSeat, tick: int32): bool =
  ## Whether the seat has used too much processor time to run this tick. This keeps a slow
  ## Coglet from holding up the match for the other seats.
  seat.savedTimeUs = min(seat.savedTimeUs + TimePerTickUs, MaxSavedTimeUs)
  result = seat.savedTimeUs < 0
  if result:
    inc seat.satOut
    if seat.satOut == 1 and seat.log != nil:
      seat.log("\n[tick " & $tick & ": sitting out. Your steps take more than " & $(TimePerTickUs div 1000) &
        " ms of processor time a tick on average, so some ticks are skipped]\n")

proc prepare(seat: CogletSeat, v: SeatView, time: uint64) =
  ## Writes the tick's events to `batch`.
  var events: string
  var count = 0
  if seat.wantsMap and not seat.mapSent:
    events.putEvent(seat, MapEvent, v.mapEvent(), "", time)
    inc count
  seat.waiting.setLen 0
  for ask in seat.asks:
    let answer = seat.reply(ask)
    if answer.isNil: seat.waiting.add ask
    elif seat.wantsReplies:
      var payload: string
      payload.putJson answer
      events.putEvent(seat, ReplyEvent, payload, ask.correlation, time)
      inc count
  if seat.wantsView:
    events.putEvent(seat, ViewEvent, v.viewEvent(), "", time)
    inc count
  seat.batch.setLen 0
  if count > 0:
    seat.batch.putArray count
    seat.batch.add events

proc finish(seat: CogletSeat, tick: int32, stopped: bool): CogletCommand =
  ## The step's effects.
  inc seat.steps
  let compute = api.compute(seat.handle)
  seat.compute += compute
  seat.peakCompute = max(seat.peakCompute, compute)
  let time = api.timeUs(seat.handle).int64
  seat.timeUs += time
  seat.peakTimeUs = max(seat.peakTimeUs, time)
  seat.savedTimeUs -= time
  if seat.log != nil:
    for text in seat.outputs(logOutput):
      if text.len > 0: seat.log(text)
  if stopped:
    for reason in seat.outputs(errorOutput): seat.complain(tick, "step stopped: " & reason)
    return
  # Only now has the Coglet kept the map and the answers it was sent.
  seat.mapSent = true
  seat.asks = seat.waiting
  for action in seat.outputs(actionOutput):
    # The library checked the action itself; its arguments are this game's.
    try: result.apply(readCbor(action)["args"])
    except ValueError as e: seat.complain(tick, CommandCapability & " ignored: " & e.msg)
  for bytes in seat.outputs(llmOutput):
    try:
      let request = readCbor(bytes)
      let input = request["input"]
      var ask = Ask(request: request["id"].getStr, correlation: request["correlation_id"].getStr)
      (ask.oracleId, ask.refusal) = submitAsk(seat.slot, input{"state"}, input{"questions"})
      seat.asks.add ask
    except ValueError as e: seat.complain(tick, "model request ignored: " & e.msg)

proc decideAll*(seats: openArray[(CogletSeat, SeatView)]): seq[CogletCommand] =
  ## One step of every seat on its view of this tick, in parallel. A step that traps, exceeds
  ## a limit or sends a malformed command leaves its seat idle for the tick; the next tick
  ## runs as usual. The library's threads touch only Coglets: views are read before they
  ## start and effects applied after they end, in seat order.
  result.setLen seats.len
  if seats.len == 0: return
  let tick = seats[0][1].worldTick
  let time = tick.uint64 * 1_000_000 div TickRate.uint64
  var turns: seq[Turn]
  var owners: seq[int]
  for i, (seat, view) in seats:
    if seat.sitsOut(tick): continue
    seat.prepare(view, time)
    if seat.batch.len == 0: continue
    turns.add Turn(seat: seat.handle, events: seat.batch.cstring, eventsLen: seat.batch.len.csize_t)
    owners.add i
  if turns.len == 0: return
  api.stepAll(addr turns[0], turns.len.csize_t, time)
  for k, i in owners: result[i] = seats[i][0].finish(tick, turns[k].stopped != 0)

proc telemetry*(seat: CogletSeat): string =
  ## The seat log's closing line: what the Coglet used of its budget, and how often it failed.
  "coglet steps=" & $seat.steps & " errors=" & $seat.stopped &
    " mean_compute=" & $(seat.compute div max(seat.steps, 1).uint64) &
    " peak_compute=" & $seat.peakCompute & " compute_limit=" & $Compute &
    " mean_time_us=" & $(seat.timeUs div max(seat.steps, 1)) & " peak_time_us=" & $seat.peakTimeUs &
    " sat_out=" & $seat.satOut
