## The CBOR subset Coglets exchange (deterministic encoding, no floats, bytes or tags): enough to
## write events and to read actions back as JSON.
import std/[algorithm, json, unicode]

const MaxDepth = 64

proc head(o: var string, major: int, value: uint64) =
  ## One item head in its shortest form.
  let m = major shl 5
  var bytes = 0
  if value < 24: o.add char(m or value.int)
  elif value <= 0xff: (o.add char(m or 24); bytes = 1)
  elif value <= 0xffff: (o.add char(m or 25); bytes = 2)
  elif value <= 0xffffffff'u64: (o.add char(m or 26); bytes = 4)
  else: (o.add char(m or 27); bytes = 8)
  for k in countdown(bytes-1, 0): o.add char((value shr (8*k)) and 0xff)

proc putMap*(o: var string, keys: int) =
  ## Starts a map. Its keys must follow shortest first, then alphabetically.
  o.head(5, keys.uint64)
proc putArray*(o: var string, items: int) = o.head(4, items.uint64)
proc putUint*(o: var string, value: uint64) = o.head(0, value)
proc putInt*(o: var string, value: int64) =
  if value < 0: o.head(1, uint64(not value)) else: o.head(0, value.uint64)
proc putBool*(o: var string, value: bool) = o.add(if value: '\xf5' else: '\xf4')

proc putText*(o: var string, text: string) =
  ## Text must be UTF-8: any other byte is replaced, since seats may shout anything.
  let valid = validateUtf8(text) < 0
  if valid:
    o.head(3, text.len.uint64); o.add text
  else:
    var clean = text
    for c in clean.mitems:
      if c >= '\x80': c = '?'
    o.head(3, clean.len.uint64); o.add clean

proc putInts*(o: var string, key: string, values: openArray[int32]) =
  ## A map entry holding a list of integers.
  o.putText key
  o.putArray values.len
  for v in values: o.putInt v

proc read(data: openArray[char], at: var int, depth: int): JsonNode =
  template need(n: uint64) =
    if n > uint64(data.len - at): raise newException(ValueError, "truncated CBOR")
  if depth > MaxDepth: raise newException(ValueError, "CBOR nested too deeply")
  need 1
  let first = data[at].int
  inc at
  var value = uint64(first and 31)
  if value in 24'u64..27'u64:
    let bytes = 1 shl (value.int - 24)
    need bytes.uint64
    value = 0
    for _ in 0..<bytes:
      value = value shl 8 or data[at].uint64
      inc at
  elif value > 27: raise newException(ValueError, "unsupported CBOR length")
  case first shr 5
  of 0, 1:
    if value > high(int64).uint64: raise newException(ValueError, "integer out of range")
    newJInt(if first shr 5 == 0: value.int64 else: not value.int64)
  of 3:
    need value
    var text = newString(value.int)
    for c in text.mitems:
      c = data[at]
      inc at
    newJString(text)
  of 4:
    need value
    let list = newJArray()
    for _ in 0..<value.int: list.add data.read(at, depth+1)
    list
  of 5:
    need value
    let map = newJObject()
    for _ in 0..<value.int:
      let key = data.read(at, depth+1)
      if key.kind != JString: raise newException(ValueError, "map key is not text")
      map[key.str] = data.read(at, depth+1)
    map
  of 7:
    case value
    of 20, 21: newJBool(value == 21)
    of 22: newJNull()
    else: raise newException(ValueError, "unsupported CBOR value")
  else: raise newException(ValueError, "unsupported CBOR type")

proc readCbor*(data: openArray[char]): JsonNode =
  ## One item as JSON. Raises ValueError for anything outside the subset.
  var at = 0
  result = data.read(at, 0)
  if at != data.len: raise newException(ValueError, "data after the CBOR item")

proc putJson*(o: var string, node: JsonNode) =
  ## A JSON value without floats, map keys in encoded order.
  case node.kind
  of JNull: o.add '\xf6'
  of JBool: o.putBool node.getBool
  of JInt: o.putInt node.getBiggestInt
  of JString: o.putText node.getStr
  of JArray:
    o.putArray node.len
    for item in node: o.putJson item
  of JObject:
    var entries: seq[(string, string)]
    for key, value in node:
      var k, v: string
      k.putText key
      v.putJson value
      entries.add (k, v)
    entries.sort()
    o.putMap entries.len
    for (k, v) in entries: (o.add k; o.add v)
  of JFloat: raise newException(ValueError, "CBOR events carry no floats")
