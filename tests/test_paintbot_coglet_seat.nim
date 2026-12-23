## Coglet seats against a stand-in for Coglet's library (coglet_seat_stub.nim): what a seat is
## sent, how its commands reach the world, and that its failures stay its own.
import std/[unittest, json, os, osproc, strutils, tables]
import polyworld/cli
import ../examples/paintbot/[bots, cbor, coglet_seat, sim, seat_view]

const Root = currentSourcePath().parentDir.parentDir
let dir = getTempDir() / "paintbot_coglet_seat_" & $getCurrentProcessId()
createDir dir
putEnv("PW_COGLET_LIBRARY", dir / "stub.so")
putEnv("COGLET_STUB_EVENTS", dir / "events.jsonl")
block:
  let (output, code) = execCmdEx(quoteShellCommand([getCurrentCompilerExe(), "c", "--app:lib", "--hints:off",
    "--warnings:off", "--nimcache:" & dir / "cache", "-o:" & dir / "stub.so", Root / "tests/coglet_seat_stub.nim"]))
  doAssert code == 0, output

let allKinds = %*{"subscriptions": ["paintbot.map", "paintbot.view", "llm.reply"]}

proc seat(steps: JsonNode, manifest = allKinds, slot = 0): seq[Bot] =
  ## A match's bots with one Coglet that runs `steps`; the other seats are idle.
  let idle = dir / "idle.bas"
  let source = dir / "player.bas"
  writeFile(idle, "idle = 1\n")
  writeFile(source, "idle = 1\n")
  writeFile(source & CogletCodeSuffix, $steps)
  writeFile(source & CogletManifestSuffix, $manifest)
  writeFile(dir / "events.jsonl", "")
  var groups: seq[BotGroup]
  for i in 0..<Seats: groups.add BotGroup(path: (if i == slot: source else: idle), count: 1)
  loadBots(groups, 0, 5)

proc command(args: JsonNode): JsonNode = %*{"args": args}
proc sent(): seq[JsonNode] =
  for line in lines(dir / "events.jsonl"): result.add parseJson(line)
proc match(): World =
  visionRulesVersion = 49
  gameMode = gmTeams
  heard = @[]
  resetOracle()
  oracleEnabled = false
  newWorld(5)

suite "CBOR":
  test "values survive, in the encoding Coglets require":
    let value = %*{"bb": [0, 23, 24, 255, 256, 65536, 4294967296, -1, -500], "a": {"c": true, "": nil}, "ab": "é"}
    var bytes: string
    bytes.putJson value
    check readCbor(bytes) == value
    # Shortest key first, then alphabetical; shortest integers.
    check bytes.startsWith("\xa3\x61a")
    check bytes.find("\x62ab") < bytes.find("\x62bb")
    check bytes.endsWith("\x89\x00\x17\x18\x18\x18\xff\x19\x01\x00\x1a\x00\x01\x00\x00\x1b\x00\x00\x00\x01\x00\x00\x00\x00\x20\x39\x01\xf3")

  test "text that is not UTF-8 is made so":
    var bytes: string
    bytes.putText "a\xffb"
    check readCbor(bytes).getStr == "a?b"

  test "malformed input raises ValueError":
    for bad in ["", "\x18", "\x62a", "\x82\x00", "\x00\x00", "\xfb\x00\x00\x00\x00\x00\x00\x00\x00", "\xa1\x00\x00",
        "\x9f\xff", "\x1b\xff\xff\xff\xff\xff\xff\xff\xff", "\x9b\x7f\xff\xff\xff\xff\xff\xff\xff", repeat('\x81', 100)]:
      expect ValueError: discard readCbor(bad)

suite "Coglet seats":
  test "commands become the seat's own":
    let bots = seat(%*[{"actions": [command(%*{"walk": [100, -200], "shoot": [999999, 5], "sneak": true}),
      command(%*{"charge": true, "say": ["one", "two"]})]}, {"actions": [command(%*{"look": [7, 8], "destruct": true})]}],
      slot = 2)
    let w = match()
    var c = bots.decide(w)
    check c[2].walk and c[2].goal == Point(x: 100, z: -200)
    check c[2].shoot and c[2].aim == Point(x: maxX().int32, z: 5)
    check c[2].sneak and c[2].chargeGrenade and not c[2].selfDestruct
    check shouts[2] == @["one", "two"]
    c[2] = Command()
    for other in c: check other == Command()
    c = bots.decide(w)
    check c[2].selfDestruct and not c[2].walk and not c[2].shoot and c[2].aim == Point(x: 7, z: 8)
    check shouts[2].len == 0

  test "the map comes once and the view every tick":
    let bots = seat(%*[{"error": "trap"}])
    let w = match()
    for _ in 0..2: discard bots.decide(w)
    let steps = sent()
    var kinds: seq[string]
    for step in steps:
      for event in step["events"]: kinds.add event["kind"].getStr
    # The first step was stopped, so the map is sent again.
    check kinds == @["paintbot.map", "paintbot.view", "paintbot.map", "paintbot.view", "paintbot.view"]
    let v = seatView(0)
    let map = steps[0]["events"][0]["payload"]
    check map["bounds"] == %[v.mapMinX, v.mapMinY, v.mapMaxX, v.mapMaxY]
    check map["trenches"].len == v.trenchCount * 4
    check map["terrain_heights"][0].getInt == v.terrainHeight(v.mapMinX, v.mapMinY)
    let view = steps[0]["events"][1]
    check view["payload"]["self"] == %v.dataValues
    check view["payload"]["agents"].len == Seats * 8
    check "kin" notin view["payload"] and "seats" notin view["payload"]
    check view["correlation_id"].getStr.len == 32

  test "the view shows what BASIC may see and no more":
    let bots = seat(%*[])
    let w = match()
    discard bots.decide(w)
    let agents = sent()[0]["events"][1]["payload"]["agents"]
    let v = seatView(0)
    var hidden = 0
    for i in 0..<Seats:
      let a = v.identityRow(i)
      check agents[i*8].getInt == a.visible.int
      check agents[i*8+1].getInt == a.x.int
      if not a.visible:
        inc hidden
        check agents[i*8+6].getInt == 0 and agents[i*8+7].getInt == 0
    check hidden > 0

  test "map water agrees with waterAt":
    discard match()
    let w = match()
    beginViews(w)
    let v = seatView(0)
    let rows = v.waterRows()
    var at, wet, wrong = 0
    for y in v.mapMinY.int..v.mapMaxY.int:
      let stretches = rows[at].int
      if y mod 41 == 0:
        var k = 0
        for x in 0..(v.mapMaxX-v.mapMinX).int:
          while k < stretches and x >= rows[at+2+2*k]: inc k
          let inside = k < stretches and x >= rows[at+1+2*k]
          let truth = v.waterAt(x+v.mapMinX.int, y) != 0
          wet += truth.int
          wrong += int(truth != inside)
      at += 1 + 2*stretches
    check at == rows.len
    check wet > 10_000 and wrong * 10_000 < wet

  test "a stopped step or a bad command costs the seat that tick only":
    let bots = seat(%*[{"error": "ComputeExhausted", "actions": [command(%*{"charge": true})], "log": "why"},
      {"actions": [command(%*{"walk": [1]}), command(%*{"sneak": true, "fly": true}), command(%*{"look": [1, 2]})],
       "llm": [{"id": "x"}]}])
    var log: string
    bots[0].coglet.log = proc(text: string) = log.add text
    let w = match()
    check bots.decide(w)[0] == Command()
    check "why" in log and "step stopped: ComputeExhausted" in log
    let c = bots.decide(w)[0]
    check c.aim == Point(x: 1, z: 2) and not c.walk and not c.sneak
    check "walk must be [x, y]" in log and "unknown argument fly" in log and "model request ignored" in log
    check not bots[0].failed and bots[0].coglet.steps == 2 and bots[0].coglet.stopped == 4
    check "errors=4" in bots[0].coglet.telemetry

  test "a seat that uses too much processor time sits out until it is paid back":
    let bots = seat(%*[{"time_us": MaxSavedTimeUs + 2 * TimePerTickUs}, {"actions": [command(%*{"sneak": true})]}])
    var log: string
    bots[0].coglet.log = proc(text: string) = log.add text
    let w = match()
    var steps: seq[int]
    for i in 0..3:
      discard bots.decide(w)
      steps.add bots[0].coglet.steps
    check steps == [1, 1, 2, 3]
    check bots[0].coglet.satOut == 1 and "sitting out" in log
    check "sat_out=1" in bots[0].coglet.telemetry

  test "a model request goes to the advisor and its answer comes back":
    let ask = %*{"id": repeat('1', 32), "correlation_id": repeat('2', 32), "input": {"state": {"hp": 3},
      "questions": {"q": {"type": "noul", "instructions": "?"}}}}
    let bots = seat(%*[{"llm": [ask, ask]}])
    let w = match()
    oracleEnabled = true
    discard bots.decide(w)
    let asks = drainOracleAsks()
    check asks.len == 1 and asks[0].slot == 0
    check parseJson(asks[0].body) == ask["input"]
    discard bots.decide(w)
    # The second request was refused at once: only one may be in flight.
    var reply = sent()[1]["events"][0]
    check reply["kind"].getStr == "llm.reply" and reply["correlation_id"].getStr == repeat('2', 32)
    check reply["payload"]["request_id"].getStr == repeat('1', 32)
    check reply["payload"]["status"].getStr == "failed"
    check reply["payload"]["error"]["code"].getStr == "resource_exhausted"
    var answers: Table[string, OracleAnswer]
    answers["q"] = OracleAnswer(value: 700, confidence: 800)
    deliverOracleReply(OracleReply(slot: 0, id: asks[0].id, status: 1, answers: answers))
    discard bots.decide(w)
    reply = sent()[2]["events"][0]
    check reply["payload"]["status"].getStr == "succeeded"
    check reply["payload"]["output"]["answers"]["q"]["value"].getInt == 700
    discard bots.decide(w)
    check sent()[3]["events"].len == 1

  test "a Coglet that cannot be loaded leaves its seat idle, with the reason":
    let bots = seat(%*[], %*{"refuse": "the Coglet requires `game.win`"})
    check bots[0].failed and "requires `game.win`" in bots[0].error
    check bots.decide(match())[0] == Command()
    for i in 1..<Seats: check not bots[i].failed and bots[i].coglet.isNil

removeDir dir
